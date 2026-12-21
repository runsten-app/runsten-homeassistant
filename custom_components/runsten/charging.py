"""Local session accounting for a single dedicated charger."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import logging
from uuid import uuid4

from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    RunstenAuthError,
    RunstenError,
    RunstenNotFoundError,
    RunstenRateLimitedError,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
CLOSING_WINDOW = timedelta(minutes=1)


def sample(state):
    """Return kWh and the least significant digit of the counter, or no reading."""
    if state is None:
        return None
    scale = {"Wh": Decimal("0.001"), "kWh": Decimal(1), "MWh": Decimal(1000)}.get(
        state.attributes.get("unit_of_measurement")
    )
    try:
        value = Decimal(state.state)
    except InvalidOperation:
        return None
    if scale is None or not value.is_finite() or value < 0:
        return None
    return value * scale, Decimal(1).scaleb(value.as_tuple().exponent) * scale


def observe(data, plugged, reading, at):
    """Keep only an aggregate, never a sequence of household readings."""
    active = data.get("active")
    if plugged not in ("on", "off"):
        # A lost cable signal can hide a disconnect and a second vehicle.
        data.pop("active", None)
        data["ready"] = False
        return
    if active is None and plugged == "on" and data.get("ready"):
        active = data["active"] = {
            "started": at,
            "energy": "0",
            "resolution": "0",
            "partial": False,
        }
    data["ready"] = plugged == "off"
    if active is None:
        return
    if reading is None:
        active["partial"] = True
    else:
        value, resolution = reading
        last = Decimal(active.get("last", str(value)))
        if value < last:
            active["partial"] = True
        else:
            active["energy"] = str(Decimal(active["energy"]) + value - last)
        active["last"] = str(value)
        active["resolution"] = str(max(Decimal(active["resolution"]), resolution))
    if plugged == "off":
        del data["active"]
        if Decimal(active["energy"]) > 0 and at > active["started"]:
            data.setdefault("pending", []).append(
                {
                    "key": uuid4().hex,
                    "started_at": active["started"],
                    "ended_at": at,
                    "kwh": float(active["energy"]),
                    "resolution_kwh": float(active["resolution"]),
                    "coverage": "partial" if active["partial"] else "complete",
                }
            )


def storage(hass, entry):
    """Keep pending observations separate for each entry."""
    return Store(hass, 1, f"runsten.charging.{entry.entry_id}")


async def async_start(hass, entry, client):
    """Track cable edges locally and retry completed sessions once a minute."""
    opts = entry.options
    store = storage(hass, entry)
    if (
        "auth_implementation" in entry.data
        and "measurements:write" not in entry.data["token"].get("scope", "").split()
    ):
        entry.async_start_reauth(hass)
        return

    def needs_pairing():
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"pairing_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pairing",
        )

    if secret := opts.get("pending_secret"):
        try:
            await client.pair_installation(opts["instance"], opts["place"], secret)
        except RunstenAuthError:
            entry.async_start_reauth(hass)
            return
        except RunstenNotFoundError:
            hass.config_entries.async_update_entry(
                entry, options={k: v for k, v in opts.items() if k != "pending_secret"}
            )
            needs_pairing()
            return
        except RunstenError as err:
            raise ConfigEntryNotReady("Could not pair charger") from err
        hass.config_entries.async_update_entry(
            entry,
            options={
                **{k: v for k, v in opts.items() if k != "pending_secret"},
                "paired": True,
            },
        )
        opts = entry.options
    elif not opts.get("paired"):
        needs_pairing()
        return
    ir.async_delete_issue(hass, DOMAIN, f"pairing_{entry.entry_id}")
    data = await store.async_load() or {}
    if data.get("instance") != opts["instance"]:
        data = {"instance": opts["instance"]}
    # A restart may span several connections. Never join them by guesswork.
    plug = hass.states.get(opts["plug"])
    meter = hass.states.get(opts["meter"])
    data["ready"] = bool(plug and plug.state == "off")

    closing = None

    async def persist():
        snapshot = {
            "instance": opts["instance"],
            "pending": list(data.get("pending", [])),
        }
        if closing:
            # If HA restarts before the counter settles, retain the known
            # delta as partial. Never resume a cable cycle across a restart.
            snapshot["active"] = {**data["active"], "partial": True}
            observe(snapshot, "off", sample(meter), closing[0].isoformat())
            snapshot.pop("ready")
        await store.async_save(snapshot)

    lock = asyncio.Lock()
    retry_at = None
    sending = False
    stopped = False

    async def stop():
        nonlocal stopped
        stopped = True
        # Drain writes started before unload so opt-out cannot race a stale save.
        async with lock:
            pass

    def finish():
        nonlocal closing
        ended, confirmed = closing
        closing = None
        if not confirmed:
            data["active"]["partial"] = True
        observe(data, "off", sample(meter), ended.isoformat())

    async def changed(event):
        nonlocal plug, meter, closing
        async with lock:
            if stopped:
                return
            at = event.time_fired
            cable = event.data["entity_id"] == opts["plug"]
            was_closing = closing
            before = len(data.get("pending", []))
            if closing:
                ended, confirmed = closing
                if at >= ended + CLOSING_WINDOW:
                    finish()
                elif cable:
                    state = event.data["new_state"]
                    if state is None or state.state not in ("on", "off"):
                        closing = None  # observe discards the ambiguous session below
                    elif state.state == "on":
                        finish()
                    else:
                        return
                else:
                    meter = event.data["new_state"]
                    previous = data["active"].copy()
                    reading = sample(meter)
                    observe(data, "on", reading, at.isoformat())
                    closing = (
                        ended,
                        confirmed or (reading is not None and at >= ended),
                    )
                    if previous != data["active"]:
                        await persist()
                    return
            if cable:
                plug = event.data["new_state"]
            else:
                meter = event.data["new_state"]
            if plug and plug.state == "off" and data.get("active"):
                # The cable and the counter can report in either order. Keep
                # the cable timestamp even when several final samples follow.
                closing = (at, False)
            else:
                observe(
                    data, plug.state if plug else None, sample(meter), at.isoformat()
                )
            if closing != was_closing or len(data.get("pending", [])) != before:
                await persist()

    async def send(now):
        nonlocal sending, retry_at
        async with lock:
            if stopped:
                return
            if closing and now >= closing[0] + CLOSING_WINDOW:
                finish()
                await persist()
        if (
            stopped
            or sending
            or not data.get("pending")
            or (retry_at and now < retry_at)
        ):
            return
        sending = True
        item = data["pending"][0].copy()
        key = item.pop("key")
        try:
            await client.put_session(
                opts["instance"],
                key,
                {
                    **item,
                    "place": opts["place"],
                    "vehicle": None,
                    "charger": opts["instance"],
                    "method": "counter_delta",
                },
            )
        except RunstenAuthError:
            if not stopped:
                entry.async_start_reauth(hass)
        except RunstenNotFoundError:
            if not stopped:
                await stop()
                hass.config_entries.async_update_entry(
                    entry, options={**opts, "paired": False}
                )
                needs_pairing()
        except RunstenRateLimitedError as err:
            retry_at = dt_util.utcnow() + timedelta(seconds=err.retry_after or 60)
        except RunstenError:
            _LOGGER.warning("Charging session not accepted, retrying in five minutes")
            retry_at = dt_util.utcnow() + timedelta(minutes=5)
        else:
            async with lock:
                if not stopped:
                    data["pending"].pop(0)
                    await persist()
        finally:
            sending = False

    entry.async_on_unload(stop)
    entry.async_on_unload(
        async_track_state_change_event(hass, [opts["meter"], opts["plug"]], changed)
    )
    entry.async_on_unload(async_track_state_report_event(hass, opts["meter"], changed))
    entry.async_on_unload(async_track_time_interval(hass, send, timedelta(minutes=1)))
    async with lock:
        await persist()
