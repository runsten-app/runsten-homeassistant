"""Local session accounting for a single dedicated charger."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import logging
from uuid import uuid4

from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store

from .api import RunstenAuthError, RunstenError, RunstenRateLimitedError

_LOGGER = logging.getLogger(__name__)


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
    if not opts.get("share_sessions"):
        await store.async_remove()
        return
    if (
        "auth_implementation" in entry.data
        and "measurements:write" not in entry.data["token"].get("scope", "").split()
    ):
        entry.async_start_reauth(hass)
        return
    data = await store.async_load() or {}
    if data.get("instance") != opts["instance"]:
        data = {"instance": opts["instance"]}
    # A restart may span several connections. Never join them by guesswork.
    plug = hass.states.get(opts["plug"])
    meter = hass.states.get(opts["meter"])
    data["ready"] = bool(plug and plug.state == "off")

    async def persist():
        await store.async_save(
            {"instance": opts["instance"], "pending": list(data.get("pending", []))}
        )

    lock = asyncio.Lock()
    retry_at = None
    sending = False
    stopped = False

    def stop():
        nonlocal stopped
        stopped = True

    async def changed(event):
        nonlocal plug, meter
        async with lock:
            if event.data["entity_id"] == opts["plug"]:
                plug = event.data["new_state"]
            else:
                meter = event.data["new_state"]
            if stopped:
                return
            before = len(data.get("pending", []))
            observe(
                data,
                plug.state if plug else None,
                sample(meter),
                event.time_fired.isoformat(),
            )
            if len(data.get("pending", [])) != before:
                await persist()

    async def send(now):
        nonlocal sending, retry_at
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
        except RunstenRateLimitedError as err:
            retry_at = now + timedelta(seconds=err.retry_after or 60)
        except RunstenError:
            _LOGGER.warning("Charging session not accepted, retrying in five minutes")
            retry_at = now + timedelta(minutes=5)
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
    entry.async_on_unload(async_track_time_interval(hass, send, timedelta(minutes=1)))
    async with lock:
        await persist()
