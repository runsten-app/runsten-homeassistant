"""One cable cycle, a separate session meter and delivery through either API."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
import pytest

from custom_components.runsten.api import (
    RunstenClient,
    RunstenConnectionError,
    RunstenRateLimitedError,
)
from custom_components.runsten.charging import observe, sample, storage
from custom_components.runsten.oauth import RunstenImplementation

from .conftest import HOSTED, URL, hosted_entry, mock_hosted, setup

OPTS = dict(
    share_sessions=True,
    meter="sensor.meter",
    plug="binary_sensor.plug",
    place="d0648696-47c1-44db-a6f9-e5eeb1612873",
    instance="garage",
)


def meter(value, unit="kWh"):
    return sample(
        SimpleNamespace(state=value, attributes={"unit_of_measurement": unit})
    )


@pytest.mark.parametrize(
    ("start", "end", "samples", "total", "coverage"),
    [
        ("10:00", "12:00", ["12.30", "13.00", "16.30"], 4, "complete"),
        (
            "2026-01-01T23:00:00Z",
            "2026-01-02T01:00:00Z",
            ["15.10", "16.10", "16.10", "18.50"],
            3.4,
            "complete",
        ),
        ("11:00", "13:00", ["10.00", "11.00", "0.00", "0.70"], 1.7, "partial"),
        ("11:00", "13:00", ["10.00", "unavailable", "12.00"], 2, "partial"),
    ],
)
def test_session(start, end, samples, total, coverage):
    data = {"ready": True}
    for v in samples:
        observe(data, "on", meter(v), start)
        assert not data.get("pending")
    observe(data, "off", meter(samples[-1]), end)
    (item,) = data["pending"]
    assert item["kwh"] == total
    assert item["coverage"] == coverage
    assert item["resolution_kwh"] == 0.01
    assert item["started_at"] == start and item["ended_at"] == end


def test_unknown():
    assert meter("1000", "Wh")[0] == 1
    assert meter("1", "W") is None
    data = {"ready": True}
    for plug, val in [("on", "1"), ("unknown", "2"), ("on", "3"), ("off", "4")]:
        observe(data, plug, meter(val), val)
    assert not data.get("pending")


@pytest.mark.parametrize("hosted", [True, False])
async def test_routes(hass, aioclient_mock, hosted):
    prefix = (
        HOSTED + "charging-measurements/"
        if hosted
        else URL + "/api/v1/charging-measurements/ha/"
    )
    aioclient_mock.put(prefix + "garage/key", status=204)
    client = RunstenClient(
        async_get_clientsession(hass), URL, "rst_test", hosted=hosted
    )
    await client.put_session("garage", "key", {"kwh": 2})
    assert "scope" not in RunstenImplementation(hass).extra_authorize_data
    assert (
        RunstenImplementation(hass, measurements=True).extra_authorize_data["scope"]
        == "measurements:write"
    )


async def test_retry(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)

    def energy(value):
        hass.states.async_set(
            "sensor.meter",
            value,
            {"unit_of_measurement": "Wh", "device_class": "energy"},
        )

    energy("1000")
    hass.states.async_set("binary_sensor.plug", "off")
    callbacks = []
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            side_effect=lambda _, cb, period: callbacks.append(cb) or (lambda: None),
        ),
        patch.object(
            RunstenClient,
            "put_session",
            new_callable=AsyncMock,
            side_effect=[RunstenConnectionError(), None],
        ) as put,
    ):
        await setup(hass, entry)
        hass.states.async_set("binary_sensor.plug", "on")
        await hass.async_block_till_done()
        energy("3300")
        await hass.async_block_till_done()
        now = dt_util.utcnow()
        await callbacks[-1](now)
        put.assert_not_called()
        hass.states.async_set("binary_sensor.plug", "off")
        await hass.async_block_till_done()
        await callbacks[-1](now)
        put.assert_not_called()
        energy("3400")
        await hass.async_block_till_done()
        await callbacks[-1](now + timedelta(seconds=121))
        assert put.call_args.args[2]["kwh"] == 2.4
        assert put.call_args.args[2]["coverage"] == "complete"
        assert put.call_args.args[2]["vehicle"] is None
        assert "sensor.meter" not in str(put.call_args)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await callbacks[-1](now + timedelta(minutes=6))
        assert put.call_count == 2 and put.call_args_list[0] == put.call_args_list[1]
        assert not (await storage(hass, entry).async_load())["pending"]


async def test_opt_in_and_disable(hass, aioclient_mock):
    from yarl import URL as YURL

    from .conftest import oauth_entry

    mock_hosted(aioclient_mock)
    entry = oauth_entry()
    await setup(hass, entry)
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    values = {k: v for k, v in OPTS.items() if k != "instance"}
    values["track_location"] = False
    invalid = await options.async_configure(flow["flow_id"], {**values, "place": "bad"})
    assert invalid["errors"]["place"] == "destination"
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert entry.options["instance"]
    (flow,) = hass.config_entries.flow.async_progress_by_handler("runsten")
    assert flow["step_id"] == "reauth_charging"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert YURL(result["url"]).query["scope"] == "measurements:write"
    hass.config_entries.flow.async_abort(flow["flow_id"])
    await storage(hass, entry).async_save({"pending": [{"key": "old"}]})
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(
        flow["flow_id"], {"track_location": False, "share_sessions": False}
    )
    await hass.async_block_till_done()
    assert not entry.options.get("share_sessions")
    assert await storage(hass, entry).async_load() is None


@pytest.mark.parametrize("shared", ["meter", "plug"])
async def test_two_chargers(hass, aioclient_mock, shared):
    mock_hosted(aioclient_mock)
    first = hosted_entry(**OPTS)
    await setup(hass, first)
    second = hosted_entry()
    await setup(hass, second)
    options = hass.config_entries.options
    flow = await options.async_init(second.entry_id)
    values = {
        "track_location": True,
        "share_sessions": True,
        "place": OPTS["place"],
        "meter": "sensor.second",
        "plug": "binary_sensor.second",
    }
    result = await options.async_configure(
        flow["flow_id"], {**values, shared: OPTS[shared]}
    )
    assert result["errors"]["base"] == "duplicate"
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert second.options["instance"] != first.options["instance"]


@pytest.mark.parametrize(
    "final,coverage,kwh",
    [(None, "partial", 1), ("101", "complete", 1), ("102", "complete", 2)],
)
async def test_closing_meter(hass, aioclient_mock, final, coverage, kwh):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)

    def energy(value):
        hass.states.async_set(OPTS["meter"], value, {"unit_of_measurement": "kWh"})

    energy("100")
    hass.states.async_set(OPTS["plug"], "off")
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(RunstenClient, "put_session", new_callable=AsyncMock) as put,
    ):
        await setup(hass, entry)
        send = timer.call_args.args[1]
        hass.states.async_set(OPTS["plug"], "on")
        energy("101")
        await hass.async_block_till_done()
        hass.states.async_set(OPTS["plug"], "off")
        await hass.async_block_till_done()
        now = dt_util.utcnow()
        queued = (await storage(hass, entry).async_load())["pending"][0]
        assert queued["coverage"] == "partial"
        if final:
            energy(final)
            await hass.async_block_till_done()
        await send(now)
        put.assert_not_called()
        await send(now + timedelta(seconds=121))
        report = put.call_args.args[2]
        assert report["ended_at"] == queued["ended_at"]
        assert report["coverage"] == coverage and report["kwh"] == kwh


async def test_lost_cable_during_closing_discards_checkpoint(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    hass.states.async_set(OPTS["plug"], "off")
    hass.states.async_set(OPTS["meter"], "100", {"unit_of_measurement": "kWh"})
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    hass.states.async_set(OPTS["meter"], "101", {"unit_of_measurement": "kWh"})
    hass.states.async_set(OPTS["plug"], "off")
    await hass.async_block_till_done()
    assert (await storage(hass, entry).async_load())["pending"]
    hass.states.async_set(OPTS["plug"], "unavailable")
    hass.states.async_set(OPTS["meter"], "102", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    assert not (await storage(hass, entry).async_load())["pending"]


async def test_retry_after_response(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await storage(hass, entry).async_save(
        {"instance": "garage", "pending": [{"key": "old"}]}
    )
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(
            RunstenClient,
            "put_session",
            new_callable=AsyncMock,
            side_effect=[RunstenRateLimitedError(60), None],
        ) as put,
    ):
        await setup(hass, entry)
        send = timer.call_args.args[1]
        now = dt_util.utcnow()
        with patch(
            "custom_components.runsten.charging.dt_util.utcnow",
            return_value=now + timedelta(seconds=30),
        ):
            await send(now)
        await send(now + timedelta(seconds=60))
        assert put.call_count == 1
        await send(now + timedelta(seconds=90))
        assert put.call_count == 2


@pytest.mark.parametrize("status", [401, 503])
async def test_opt_out_before_failed_setup(hass, aioclient_mock, status):
    aioclient_mock.get(HOSTED + "states", status=status)
    entry = hosted_entry(share_sessions=False)
    entry.add_to_hass(hass)
    await storage(hass, entry).async_save({"pending": [{"key": "old"}]})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await storage(hass, entry).async_load() is None


@pytest.mark.parametrize(
    "entity,value,coverage",
    [
        ("meter", "102", "partial"),
        ("meter", "101", "complete"),
        ("meter", "101.0", "complete"),
        ("meter", "unavailable", "partial"),
        ("plug", "on", "complete"),
    ],
)
@pytest.mark.parametrize("timer_first", [False, True])
async def test_event_at_closing_deadline(
    hass, aioclient_mock, entity, value, coverage, timer_first
):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    hass.states.async_set(OPTS["plug"], "off")
    hass.states.async_set(OPTS["meter"], "100", {"unit_of_measurement": "kWh"})
    with (
        patch(
            "custom_components.runsten.charging.async_track_state_change_event",
            return_value=lambda: None,
        ) as listener,
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
    ):
        await setup(hass, entry)
    send = timer.call_args.args[1]
    changed = listener.call_args.args[2]
    ended = dt_util.utcnow()

    async def report(key, state, seconds):
        reading = SimpleNamespace(
            state=state, attributes={"unit_of_measurement": "kWh"}
        )
        await changed(
            SimpleNamespace(
                time_fired=ended + timedelta(seconds=seconds),
                data={"entity_id": OPTS[key], "new_state": reading},
            )
        )

    await report("plug", "on", -120)
    await report("plug", "off", 0)
    await report("meter", "101", 10)
    with patch.object(RunstenClient, "put_session", new_callable=AsyncMock) as put:
        if timer_first:
            await send(ended + timedelta(seconds=60))
        await report(entity, value, 70 if timer_first else 60)
        await send(ended + timedelta(seconds=120))
        put.assert_awaited_once()
        queued = put.call_args.args[2]
    assert queued["coverage"] == coverage
    assert queued["ended_at"] == ended.isoformat()
    assert queued["kwh"] == 1


async def test_unload_drains_session_save(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    hass.states.async_set(OPTS["plug"], "off")
    hass.states.async_set(OPTS["meter"], "100", {"unit_of_measurement": "kWh"})
    store = storage(hass, entry)
    with patch("custom_components.runsten.charging.storage", return_value=store):
        await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    hass.states.async_set(OPTS["meter"], "101", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    saving = asyncio.Event()
    release = asyncio.Event()
    save = store.async_save

    async def blocked_save(data):
        saving.set()
        await release.wait()
        await save(data)

    platforms_unloaded = asyncio.Event()
    callbacks_started = asyncio.Event()
    unload_platforms = hass.config_entries.async_unload_platforms

    async def unload_and_signal(*args):
        result = await unload_platforms(*args)
        platforms_unloaded.set()
        return result

    # HA gives callbacks a bounded wait. Even if that wait were zero, the
    # integration must finish its save before HA reaches the callbacks.
    entry.async_on_unload(callbacks_started.set)
    with (
        patch.object(store, "async_save", side_effect=blocked_save),
        patch.object(
            hass.config_entries, "async_unload_platforms", side_effect=unload_and_signal
        ),
    ):
        hass.states.async_set(OPTS["plug"], "off")
        async with asyncio.timeout(5):
            await saving.wait()
            unload = hass.async_create_task(
                hass.config_entries.async_unload(entry.entry_id)
            )
            try:
                await platforms_unloaded.wait()
                assert not callbacks_started.is_set()
                assert not unload.done()
            finally:
                release.set()
                assert await unload
            assert callbacks_started.is_set()
    hass.config_entries.async_update_entry(entry, options={"share_sessions": False})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await storage(hass, entry).async_load() is None
