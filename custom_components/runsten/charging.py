"""Local session accounting for a single dedicated charger."""

from __future__ import annotations

from asyncio import Lock, sleep
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import logging
from uuid import UUID, uuid4

from homeassistant.const import CONF_URL, STATE_UNAVAILABLE
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    RunstenAuthError,
    RunstenError,
    RunstenInvalidSessionError,
    RunstenNotFoundError,
    RunstenPeriodsUnsupportedError,
    RunstenRateLimitedError,
)
from .const import CONF_TRACK_LOCATION, DEFAULT_TRACK_LOCATION, DOMAIN
from .delivery import MAX_GAP, Delivery, PowerDelivery
from .solar import MAX_SKEW, Solar

_LOGGER = logging.getLogger(__name__)
SENSOR_GRACE = timedelta(seconds=5)
POWER_INTERVAL = timedelta(minutes=1)
RESET_SKEW = timedelta(seconds=5)
CLOSING_WINDOW = timedelta(minutes=1)
FINALIZE_AFTER = CLOSING_WINDOW + timedelta(minutes=1)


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


class _CableGap:
    """Wait for both an on signal and a fresh session counter, in either order."""

    def __init__(self, at, meter_deadline):
        self.started = at
        self.deadline = min(at + SENSOR_GRACE, meter_deadline)
        self.confirmed = False

    def accepts(self, at, cable, state, last):
        if (
            at > self.deadline
            or not state
            or state.attributes.get("restored")
            or not self.started <= state.last_reported <= at
        ):
            return False
        if state.state == STATE_UNAVAILABLE:
            self.confirmed = False
            return True
        if cable:
            return state.state == "on"
        reading = sample(state)
        self.confirmed = bool(reading and reading[0] >= Decimal(last))
        return self.confirmed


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
    accepted = _advance(active, reading, at)
    if plugged == "off":
        _finalize(data, at)
    return accepted


def _advance(active, reading, at):
    """Keep the previous high point until a lower report can be explained."""
    if reading is None:
        active["partial"] = True
        return False
    value, resolution = reading
    last = Decimal(active.get("last", str(value)))
    if not value and last:
        # Keep the first zero. A repeated zero much later at unplug
        # must not turn a mid-session reset into a confirmed end.
        active.setdefault("zero_at", at)
        return False
    if active.pop("zero_at", None) is not None:
        active["partial"] = True
        if value < last:
            last = Decimal(0)
    if value < last:
        # Keep a provisional baseline below the high point. Only an
        # unresolved drop at unplug can contribute this partial energy.
        active.setdefault("dip_at", at)
        active["dip_low"] = min(active.get("dip_low", value), value)
        active["dip_last"] = value
        active["dip_resolution"] = max(
            active.get("dip_resolution", resolution), resolution
        )
        return False
    # Only a short correction back to the same value is unambiguous.
    dip = active.pop("dip_at", None)
    if dip is not None:
        for key in ("dip_low", "dip_last", "dip_resolution"):
            del active[key]
        if value != last or not _near(dip, at, MAX_GAP):
            active["partial"] = True
    active["energy"] = str(Decimal(active["energy"]) + value - last)
    active["last"] = str(value)
    active["resolution"] = str(max(Decimal(active["resolution"]), resolution))
    return True


def _near(first, second, limit):
    a = dt_util.parse_datetime(first)
    b = dt_util.parse_datetime(second)
    return a is not None and b is not None and abs(a - b) <= limit


def _finalize(data, at):
    active = data.pop("active")
    data["ready"] = True
    if "dip_at" in active or (
        "zero_at" in active and not _near(active["zero_at"], at, RESET_SKEW)
    ):
        active["partial"] = True
    if "dip_at" in active:
        active["energy"] = str(
            Decimal(active["energy"]) + (active["dip_last"] - active["dip_low"])
        )
        active["resolution"] = str(
            max(Decimal(active["resolution"]), active["dip_resolution"])
        )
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


async def discard_unshared_details(hass, entry):
    """Apply opt-outs to queued reports even if pairing or sign-in fails."""
    remove = [
        field
        for field, option in (
            ("supply", "estimate_solar"),
            ("periods", "share_periods"),
        )
        if not entry.options.get(option)
    ]
    if not remove:
        return
    store = storage(hass, entry)
    saved = await store.async_load() or {}
    changed = False
    for queue in [saved.get("pending", []), *saved.get("retained", {}).values()]:
        for report in queue:
            for field in remove:
                if field in report:
                    del report[field]
                    changed = True
    if changed:
        await store.async_save(saved)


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

    if not entry.data[CONF_URL].startswith("https://"):
        needs_pairing()
        return

    async def pair():
        # This task belongs to the entry, so unloading cancels both a pending
        # request and a retry. Options can change before the reload starts.
        while entry.options is opts:
            try:
                await client.pair_installation(
                    opts["instance"], opts["place"], opts["pending_secret"]
                )
            except RunstenAuthError:
                if entry.options is opts:
                    entry.async_start_reauth(hass)
                return
            except RunstenNotFoundError:
                paired = False
            except RunstenError as err:
                delay = (
                    err.retry_after
                    if isinstance(err, RunstenRateLimitedError)
                    else None
                )
                if entry.options is not opts:
                    return
                await sleep(max(60, delay or 60))
                continue
            else:
                paired = True
            if entry.options is not opts:
                return
            updated = dict(opts)
            del updated["pending_secret"]
            updated["paired"] = paired
            hass.config_entries.async_update_entry(entry, options=updated)
            if not paired:
                needs_pairing()
                return
            await _track(hass, entry, client, store, needs_pairing)
            return

    if opts.get("pending_secret"):
        entry.async_create_background_task(hass, pair(), "Pair Runsten charger")
    elif opts.get("paired"):
        await _track(hass, entry, client, store, needs_pairing)
    else:
        needs_pairing()


def _queue(data, instance):
    """Keep unsent reports with their installation across a change of destination."""
    previous = data.get("instance")
    retained = data.get("retained", {})
    if previous and data.get("pending"):
        retained[previous] = data["pending"]
    # Older entries wrote UUIDs without hyphens. Only the same UUID may
    # reclaim a queue. A matching place or sensor alone proves nothing.
    pending = retained.pop(instance, [])
    try:
        legacy = UUID(instance).hex
    except ValueError:
        pass
    else:
        pending.extend(retained.pop(legacy, []))
    return {"instance": instance, "pending": pending, "retained": retained}


def session_options(opts):
    """Options that require replacing the session tracker when changed."""
    return (
        opts.get(CONF_TRACK_LOCATION, DEFAULT_TRACK_LOCATION),
        bool(opts.get("share_sessions")),
        bool(opts.get("share_periods")),
        bool(opts.get("session_meter")),
        opts.get("period_power") if opts.get("share_periods") else None,
        bool(opts.get("estimate_solar")),
        *(
            opts.get(k)
            for k in (
                "meter",
                "plug",
                "grid_import",
                "grid_export",
                "instance",
                "place",
                "paired",
                "pending_secret",
            )
        ),
    )


async def _track(hass, entry, client, store, needs_pairing):
    """Start reporting only after this configuration has been approved."""
    opts = entry.options
    saved = await store.async_load() or {}
    if entry.options is not opts:
        return
    ir.async_delete_issue(hass, DOMAIN, f"pairing_{entry.entry_id}")
    baseline = session_options(opts)

    def current():
        return entry.options is opts or session_options(entry.options) == baseline

    track_power(hass, entry, client, current, needs_pairing)
    if not opts.get("share_sessions"):
        return
    data = _queue(saved, opts["instance"])
    period_power = opts.get("period_power") if opts.get("share_periods") else None
    solar = None
    delivery = None
    grid = (
        (opts["grid_import"], opts["grid_export"]) if opts.get("estimate_solar") else ()
    )

    def estimate(at, event=None):
        # Neither charger nor grid updates can establish a solar baseline
        # until both the cable and the session counter confirm continuity.
        if cable_gap is not None:
            return
        # A low outlier must never become the baseline for solar energy
        # when the counter returns to its previous value.
        if "dip_at" in data["active"] or "zero_at" in data["active"]:
            # A grid reset may occur before the charger recovers. Never
            # estimate across the unobserved interval.
            solar.previous = None
            return
        samples = []
        for entity in (opts["meter"], *grid):
            state = meter if entity == opts["meter"] else hass.states.get(entity)
            if event and entity == event.data["entity_id"]:
                # A newer state may already have overwritten a short-lived reset.
                state = event.data["new_state"]
            reading = sample(state)
            if (
                state is None
                or state.attributes.get("device_class") != "energy"
                or state.attributes.get("state_class")
                not in (
                    "total",
                    "total_increasing",
                )
            ):
                reading = None
            samples.append(
                (state.last_reported if state else at, reading[0] if reading else None)
            )
        solar.update(at, samples)

    # Keep the original payloads in the installation queue on disk. A reload
    # retries rejected reports once, after any reports not yet tried.
    rejected_keys = set(saved.get("rejected_keys", []))
    # Resolve ownership from the queues after normalizing legacy UUIDs.
    rejected = {
        item["key"]: instance
        for instance, reports in {
            **data["retained"],
            data["instance"]: data["pending"],
        }.items()
        for item in reports
        if item["key"] in rejected_keys
    }
    deferred = []
    data["pending"].sort(key=lambda item: item["key"] in rejected)

    def update_warning():
        issue_id = f"rejected_{entry.entry_id}"
        if rejected:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="rejected",
                translation_placeholders={
                    "installations": ", ".join(sorted(set(rejected.values())))
                },
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    update_warning()
    # A restart may span several connections. Never join them by guesswork.
    plug = hass.states.get(opts["plug"])
    meter = hass.states.get(opts["meter"])
    data["ready"] = bool(plug and plug.state == "off")

    closing = None
    outages = {}
    cable_gap = None

    def interrupted(entity, state, at, previous):
        # Wait only for explicit unavailability between two valid reports.
        # Repeated outages cannot extend either deadline.
        unavailable = state is not None and state.state == STATE_UNAVAILABLE
        if unavailable and previous is not None:
            outages.setdefault(entity, min(at + SENSOR_GRACE, previous + MAX_GAP))
        if entity not in outages:
            return False
        if at > outages[entity] or not state or state.attributes.get("restored"):
            if entity == period_power:
                delivery.valid = False
            else:
                data["active"]["partial"] = True
        elif unavailable:
            return True
        del outages[entity]
        return False

    async def persist():
        snapshot = {
            "instance": opts["instance"],
            "pending": [*data["pending"], *deferred],
            "rejected_keys": sorted(rejected),
            "retained": data["retained"],
        }
        if closing:
            # If HA restarts before the counter settles, retain the known
            # delta as partial. Never resume a cable cycle across a restart.
            snapshot["active"] = {**data["active"], "partial": True}
            _finalize(snapshot, closing[0].isoformat())
            snapshot.pop("ready")
        await store.async_save(snapshot)

    lock = Lock()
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
        nonlocal closing, solar, delivery
        ended, confirmed = closing
        closing = None
        if not confirmed:
            data["active"]["partial"] = True
        count = len(data["pending"])
        _finalize(data, ended.isoformat())
        if len(data["pending"]) > count:
            report = data["pending"][-1]
            if delivery:
                delivery.attach(report)
            if solar:
                solar.attach(report, delivery.periods if "periods" in report else None)
        solar = delivery = None

    async def changed(event):
        nonlocal plug, meter, closing, solar, delivery
        nonlocal cable_gap
        async with lock:
            if stopped or not current():
                return
            at = event.time_fired
            entity = event.data["entity_id"]
            state = event.data["new_state"]
            if entity == period_power:
                if (
                    isinstance(delivery, PowerDelivery)
                    and not closing
                    and not interrupted(entity, state, at, delivery.last_power)
                ):
                    delivery.power(at, _power_watts(state, at))
                return
            if entity in grid:
                if solar and not closing:
                    estimate(at, event)
                return
            cable = entity == opts["plug"]
            was_closing = closing
            before = len(data.get("pending", []))
            if closing:
                ended, confirmed = closing
                if at >= ended + FINALIZE_AFTER:
                    finish()
                elif cable:
                    if state is None or state.state not in ("on", "off"):
                        closing = None  # observe discards the ambiguous session below
                    elif state.state == "on":
                        finish()
                    else:
                        return
                elif at >= ended + CLOSING_WINDOW:
                    # Freeze energy after the first minute. A late change in
                    # the next minute invalidates coverage before any upload.
                    last = sample(meter)
                    late = sample(state)
                    if last is not None and late is not None and late[0] == last[0]:
                        return
                    data["active"]["partial"] = True
                    finish()
                else:
                    meter = state
                    previous = data["active"].copy()
                    reading = sample(meter)
                    if "zero_at" in previous:
                        # Once the charger cleared the session, a new value
                        # cannot safely be added to this cable cycle.
                        if reading is None or reading[0]:
                            data["active"]["partial"] = True
                    elif _advance(data["active"], reading, at.isoformat()) and delivery:
                        delivery.update(at, reading[0], ended)
                    closing = (
                        ended,
                        confirmed or (reading is not None and at >= ended),
                    )
                    if previous != data["active"]:
                        await persist()
                    return
            active = data.get("active")
            if cable:
                plug = state
            else:
                previous = meter
                meter = state

            # Only a counter that resets at every plug-in can corroborate
            # continuity. Keep meter events in order while the cable is
            # missing, but never finalize a provisional cycle.
            if (
                cable
                and active
                and not was_closing
                and opts.get("session_meter")
                and state
                and state.state == STATE_UNAVAILABLE
                and cable_gap is None
                and Decimal(active.get("last", "0")) > 0
                and "zero_at" not in active
                and "dip_at" not in active
                and meter
                and not meter.attributes.get("restored")
            ):
                cable_gap = _CableGap(
                    at, outages.get(opts["meter"], meter.last_reported + MAX_GAP)
                )
                if solar:
                    solar.previous = None

            if cable_gap is not None:
                if not cable_gap.accepts(at, cable, state, active["last"]):
                    cable_gap = None
                    outages.clear()
                    solar = delivery = None
                    data.pop("active")
                    data["ready"] = bool(
                        plug
                        and plug.state == "off"
                        and not plug.attributes.get("restored")
                    )
                    return
                if plug.state == "on" and cable_gap.confirmed:
                    cable_gap = None
                if cable:
                    return

            if cable:
                # A cable attribute change cannot confirm a missing counter.
                if plug and plug.state == "on" and opts["meter"] in outages:
                    return
            elif active and "last" in active:
                prior = (
                    previous.last_reported
                    if previous and not previous.attributes.get("restored")
                    else None
                )
                if interrupted(entity, meter, at, prior):
                    if solar:
                        solar.previous = None
                    return
            if plug and plug.state == "off" and active:
                if opts["meter"] in outages:
                    active["partial"] = True
                if period_power in outages:
                    delivery.valid = False
                outages.clear()
                # The cable and the counter can report in either order. Keep
                # the cable timestamp even when several final samples follow.
                if isinstance(delivery, PowerDelivery):
                    delivery.stop(at)
                closing = (at, "zero_at" in active)
            else:
                starting = not active
                reading = sample(meter)
                accepted = observe(
                    data,
                    "on" if cable_gap else getattr(plug, "state", None),
                    reading,
                    at.isoformat(),
                )
                if not data.get("active"):
                    outages.clear()
                    delivery = None
                elif delivery and not cable and accepted:
                    delivery.update(at, reading[0])
                elif (
                    opts.get("share_periods")
                    and delivery is None
                    and accepted
                    and reading
                    and not meter.attributes.get("restored")
                    and timedelta(0) <= at - meter.last_reported <= MAX_GAP
                    and not Decimal(data["active"]["energy"])
                ):
                    # A sleeping meter may first confirm its plug-in value
                    # during a scheduled pause, before any energy flowed.
                    tracker = PowerDelivery if period_power else Delivery
                    delivery = tracker(at, reading[0], meter.last_reported)
                if grid and data.get("active"):
                    if starting:
                        solar = Solar()
                    estimate(at)
                else:
                    solar = None
            if closing != was_closing or len(data.get("pending", [])) != before:
                await persist()

    async def send(now):
        nonlocal sending, retry_at
        async with lock:
            if stopped or not current():
                return
            if closing and now >= closing[0] + FINALIZE_AFTER:
                finish()
                await persist()
        if (
            stopped
            or not current()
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
                can_send=lambda: not stopped and current(),
            )
        except RunstenAuthError:
            if not stopped and current():
                entry.async_start_reauth(hass)
        except RunstenNotFoundError:
            if not stopped and current():
                await stop()
                if not current():
                    return
                hass.config_entries.async_update_entry(
                    entry, options={**entry.options, "paired": False}
                )
                needs_pairing()
        except RunstenPeriodsUnsupportedError:
            # Retry at the normal cadence, even across a restart. Keep the
            # installation, key, total and any independent solar estimate.
            async with lock:
                if not stopped and current():
                    data["pending"][0].pop("periods")
                    await persist()
        except RunstenInvalidSessionError:
            async with lock:
                if not stopped and current():
                    deferred.append(data["pending"].pop(0))
                    rejected[key] = data["instance"]
                    await persist()
                    if not stopped and current():
                        update_warning()
        except RunstenRateLimitedError as err:
            retry_at = dt_util.utcnow() + timedelta(seconds=err.retry_after or 60)
        except RunstenError:
            _LOGGER.warning("Charging session not accepted, retrying in five minutes")
            retry_at = dt_util.utcnow() + timedelta(minutes=5)
        else:
            async with lock:
                if not stopped and current():
                    data["pending"].pop(0)
                    rejected.pop(key, None)
                    await persist()
                    if not stopped and current():
                        update_warning()
        finally:
            sending = False

    entry.runtime_data.stop_charging = stop
    # Also stop on failed setup, when async_unload_entry is not called.
    entry.async_on_unload(stop)
    sensors = [opts["meter"], *grid]
    if period_power:
        sensors.append(period_power)
    entry.async_on_unload(
        async_track_state_change_event(hass, [*sensors, opts["plug"]], changed)
    )
    for entity in sensors:
        entry.async_on_unload(async_track_state_report_event(hass, entity, changed))
    entry.async_on_unload(async_track_time_interval(hass, send, timedelta(minutes=1)))
    async with lock:
        await persist()


def _power_watts(state, now):
    """Use last_reported, never last_changed or the time we read the cache."""
    if (
        state is None
        or state.attributes.get("restored")
        or state.attributes.get("device_class") != "power"
    ):
        return None
    scale = {"W": 1, "kW": 1000}.get(state.attributes.get("unit_of_measurement"))
    if not scale or not timedelta(0) <= now - state.last_reported < MAX_GAP:
        return None
    try:
        value = Decimal(state.state)
    except InvalidOperation:
        return None
    if not value.is_finite() or not 0 <= value <= 1_000_000 // scale:
        return None
    return value * scale


def power_sample(state, now):
    """Convert to a JSON number only for live power reports."""
    watts = _power_watts(state, now)
    if watts is None:
        return None
    return {"sampled_at": state.last_reported.isoformat(), "power_w": float(watts)}


def live_sample(hass, opts, now):
    """Report only the charger allocation. Household demand has priority."""
    plug = hass.states.get(opts["plug"])
    charger = hass.states.get(opts["power"])
    reading = power_sample(charger, now)
    if (
        not reading
        or not plug
        or plug.state != "on"
        or charger.last_reported < plug.last_changed
    ):
        return None
    # A minute poll out of phase with uploads can expire before every
    # next send. Leave the slot open for the next report, including after
    # token renewal. A fresh zero should still clear the display promptly.
    if reading["power_w"] and now - charger.last_reported >= MAX_GAP - POWER_INTERVAL:
        return None
    if not opts.get("live_solar") or not reading["power_w"]:
        return reading
    incoming = hass.states.get(opts["import_power"])
    outgoing = hass.states.get(opts["export_power"])
    imp = power_sample(incoming, now)
    exp = power_sample(outgoing, now)
    if not imp or not exp or (imp["power_w"] and exp["power_w"]):
        return reading
    times = [state.last_reported for state in (charger, incoming, outgoing)]
    if min(times) < plug.last_changed or max(times) - min(times) > MAX_SKEW:
        return reading
    reading["supply"] = {
        "sampled_at": min(times).isoformat(),
        "solar_w": max(0, reading["power_w"] - imp["power_w"]),
    }
    return reading


def track_power(hass, entry, client, current, needs_pairing):
    """Keep live updates separate from session storage, retries and solar data."""
    stopped = sending = pending = False
    next_send = last_sample = cancel = None
    listeners = []

    def detach():
        nonlocal cancel, pending
        while listeners:
            listeners.pop()()
        if cancel:
            cancel()
            cancel = None
        pending = False

    def stop():
        nonlocal stopped
        stopped = True
        detach()

    def enabled(opts):
        return (
            not stopped
            and current()
            and entry.options is opts
            and opts.get("share_power")
            and hass.states.is_state(opts["plug"], "on")
        )

    async def reported(event):
        nonlocal pending
        if sending:
            pending = True
        elif cancel is None:
            await send()

    async def wake(now):
        nonlocal cancel
        cancel = None
        await send(wait_for_grid=False)

    async def send(*, wait_for_grid=True):
        nonlocal sending, pending, last_sample, next_send, cancel
        opts = entry.options
        if not enabled(opts):
            return
        now = dt_util.utcnow()
        reading = live_sample(hass, opts, now)
        if not reading or reading["sampled_at"] == last_sample:
            return

        # A fast sensor needs only one wake-up. Re-read the latest state at
        # that point, so unplugging or losing the sensor cancels the upload.
        due = next_send or now
        if (
            wait_for_grid
            and opts.get("live_solar")
            and reading["power_w"]
            and "supply" not in reading
        ):
            # Re-aligning to the charger can leave less than ten seconds
            # before the previous reading expires. Never extend that gap
            # just to wait for the optional grid split.
            grid_due = now + MAX_SKEW
            if last_sample:
                expires = dt_util.parse_datetime(last_sample) + MAX_GAP
                if now <= expires:
                    grid_due = min(grid_due, expires)
            due = max(due, grid_due)
        if due > now:
            cancel = async_track_point_in_utc_time(hass, wake, due)
            return

        # Token renewal can outlast the reading. Only an attempted upload
        # consumes the minute, starting when the request actually goes out.
        attempted_at = now

        def can_send():
            nonlocal attempted_at
            at = dt_util.utcnow()
            if not enabled(opts) or live_sample(hass, opts, at) != reading:
                attempted_at = None
                return False
            attempted_at = at
            return True

        sending = True
        try:
            await client.put_power(
                opts["instance"],
                {**reading, "vehicle": opts["power_vehicle"]},
                can_send=can_send,
            )
        except RunstenRateLimitedError as err:
            next_send = dt_util.utcnow() + timedelta(seconds=err.retry_after or 60)
        except RunstenAuthError:
            if enabled(opts):
                stop()
                entry.async_start_reauth(hass)
        except RunstenNotFoundError:
            # Only an explicit charger_rejected invalidates the pairing.
            if not stopped and entry.options is opts:
                stop()
                hass.config_entries.async_update_entry(
                    entry, options={**opts, "paired": False}
                )
                needs_pairing()
        except RunstenError:
            # No matching charge or temporary outage. Never replay a sample.
            pass
        finally:
            if attempted_at is not None:
                last_sample = reading["sampled_at"]
                next_send = max(next_send or now, attempted_at + POWER_INTERVAL)
            sending = False
            if pending:
                pending = False
                await send()

    def subscribe(sensor):
        detach()
        if stopped or not sensor:
            return
        for track in (async_track_state_change_event, async_track_state_report_event):
            listeners.append(track(hass, sensor, reported))

    entry.async_on_unload(stop)
    entry.runtime_data.subscribe_power = subscribe
    subscribe(entry.options.get("power") if entry.options.get("share_power") else None)
