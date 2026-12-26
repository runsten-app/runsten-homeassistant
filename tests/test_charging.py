"""One cable cycle, a separate session meter and delivery through either API."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.runsten.api import (
    RunstenClient,
    RunstenConnectionError,
    RunstenRateLimitedError,
)
from custom_components.runsten.charging import observe, sample, storage
from custom_components.runsten.oauth import RunstenImplementation

from .charger import OPTS
from .conftest import HOSTED, URL, hosted_entry, mock_hosted, setup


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
    aioclient_mock.put(
        prefix.replace("charging-measurements", "charger-installations") + "garage",
        status=204,
    )
    await client.pair_installation("garage", OPTS["place"], "a" * 64)
    await client.put_session("garage", "key", {"kwh": 2})
    assert "scope" not in RunstenImplementation(hass).extra_authorize_data
    assert (
        RunstenImplementation(hass, measurements=True).extra_authorize_data["scope"]
        == "measurements:write"
    )


async def test_retry(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS, share_periods=True)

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
        report = put.call_args.args[2]
        assert report["periods"] == [
            {
                "started_at": report["started_at"],
                "ended_at": report["ended_at"],
                "kwh": 2.4,
            }
        ]
        assert put.call_args.args[2]["coverage"] == "complete"
        assert put.call_args.args[2]["vehicle"] is None
        assert "sensor.meter" not in str(put.call_args)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await callbacks[-1](now + timedelta(minutes=6))
        assert (
            put.call_count == 2
            and put.call_args_list[0].args == put.call_args_list[1].args
        )
        assert not (await storage(hass, entry).async_load())["pending"]


async def test_opt_in_and_disable(hass, aioclient_mock):
    from yarl import URL as YURL

    from .conftest import oauth_entry

    mock_hosted(aioclient_mock)
    entry = oauth_entry()
    await setup(hass, entry)
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    values = {k: v for k, v in OPTS.items() if k not in ("instance", "place", "paired")}
    values["pairing"] = OPTS["place"] + "." + OPTS["place"] + "." + "a" * 64
    values["session_meter"] = True
    values["track_location"] = False
    invalid = await options.async_configure(
        flow["flow_id"], {**values, "pairing": "bad"}
    )
    assert invalid["errors"]["pairing"] == "destination"
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert entry.options["session_meter"]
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
    aioclient_mock.put(HOSTED + "charger-installations/" + OPTS["place"], status=204)
    second = hosted_entry()
    await setup(hass, second)
    options = hass.config_entries.options
    flow = await options.async_init(second.entry_id)
    values = {
        "track_location": True,
        "share_sessions": True,
        "pairing": OPTS["place"] + "." + OPTS["place"] + "." + "a" * 64,
        "meter": "sensor.second",
        "plug": "binary_sensor.second",
    }
    result = await options.async_configure(
        flow["flow_id"], {**values, shared: OPTS[shared]}
    )
    assert result["errors"]["base"] == "duplicate"
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert "pending_secret" not in second.options and second.options["paired"]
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


@pytest.mark.parametrize("session_meter", [False, True])
async def test_lost_cable_during_closing_discards_checkpoint(
    hass, aioclient_mock, session_meter
):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS, session_meter=session_meter)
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
            state=state,
            attributes={"unit_of_measurement": "kWh"},
            last_reported=ended + timedelta(seconds=seconds),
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


@pytest.mark.parametrize("legacy", [True, False])
async def test_pairing_required(hass, aioclient_mock, legacy):
    from homeassistant.helpers import issue_registry as ir

    mock_hosted(aioclient_mock)
    opts = {k: v for k, v in OPTS.items() if k != "paired"}
    if not legacy:
        opts["pending_secret"] = "f" * 64
        aioclient_mock.put(
            HOSTED + "charger-installations/garage",
            status=404,
            json={"error": {"code": "charger_rejected", "message": "Unavailable"}},
        )
    entry = hosted_entry(**opts)
    await setup(hass, entry)
    assert "pending_secret" not in entry.options
    assert not entry.options.get("paired")
    assert ir.async_get(hass).async_get_issue("runsten", f"pairing_{entry.entry_id}")
    assert await storage(hass, entry).async_load() is None


async def test_revoked_installation_pauses_pending_sessions(hass, aioclient_mock):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.runsten.api import RunstenNotFoundError

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    queued = {"instance": "garage", "pending": [{"key": "old"}, {"key": "next"}]}
    await storage(hass, entry).async_save(queued)
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(
            RunstenClient,
            "put_session",
            new_callable=AsyncMock,
            side_effect=RunstenNotFoundError("unpaired"),
        ) as put,
    ):
        await setup(hass, entry)
        send = timer.call_args.args[1]
        await send(dt_util.utcnow())
        await send(dt_util.utcnow() + timedelta(hours=1))
        assert put.call_count == 1
        assert not entry.options.get("paired")
        assert ir.async_get(hass).async_get_issue(
            "runsten", f"pairing_{entry.entry_id}"
        )
        assert (await storage(hass, entry).async_load())["pending"] == queued["pending"]


@pytest.mark.parametrize("refused", [False, True])
async def test_opt_out_during_pairing(hass, aioclient_mock, refused):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.runsten.api import RunstenNotFoundError

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**{**OPTS, "paired": False, "pending_secret": "a" * 64})
    started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pair(*args):
        started.set()
        await release.wait()
        done.set()
        if refused:
            raise RunstenNotFoundError

    with patch.object(RunstenClient, "pair_installation", side_effect=pair):
        entry.add_to_hass(hass)
        task = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        async with asyncio.timeout(5):
            await started.wait()
            hass.config_entries.async_update_entry(
                entry, options={"share_sessions": False}
            )
            release.set()
            await done.wait()
            assert await task
            await hass.async_block_till_done()
    assert entry.options == {"share_sessions": False}
    assert not ir.async_get(hass).async_get_issue(
        "runsten", f"pairing_{entry.entry_id}"
    )
    assert await storage(hass, entry).async_load() is None


async def test_legacy_queue_stays_with_its_installation(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    old = "1" * 32
    entry = hosted_entry(**OPTS)
    queued = [{"key": "legacy"}]
    await storage(hass, entry).async_save({"instance": old, "pending": queued})
    await setup(hass, entry)
    snapshot = await storage(hass, entry).async_load()
    assert not snapshot["pending"]
    assert snapshot["retained"] == {old: queued}
    await hass.config_entries.async_reload(entry.entry_id)
    assert (await storage(hass, entry).async_load())["retained"] == {old: queued}
    hass.config_entries.async_update_entry(entry, options={"share_sessions": False})
    await hass.config_entries.async_reload(entry.entry_id)
    assert await storage(hass, entry).async_load() is None


async def test_same_installation_recovers_legacy_uuid(hass, aioclient_mock):
    from uuid import UUID

    mock_hosted(aioclient_mock)
    instance = OPTS["place"]
    entry = hosted_entry(**{**OPTS, "instance": instance})
    queued = [{"key": "original"}]
    await storage(hass, entry).async_save(
        {"instance": UUID(instance).hex, "pending": queued}
    )
    await setup(hass, entry)
    snapshot = await storage(hass, entry).async_load()
    assert snapshot["pending"] == queued and not snapshot["retained"]


@pytest.mark.parametrize(
    "failure,delay",
    [(RunstenRateLimitedError(125), 125), (RunstenConnectionError(), 60)],
)
async def test_pairing_retries_without_blocking_vehicles(
    hass, aioclient_mock, failure, delay
):
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import issue_registry as ir

    from custom_components.runsten.api import RunstenNotFoundError

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**{**OPTS, "paired": False, "pending_secret": "a" * 64})
    waiting, retry = asyncio.Event(), asyncio.Event()

    async def pause(seconds):
        assert seconds == delay
        waiting.set()
        await retry.wait()

    with (
        patch("custom_components.runsten.charging.sleep", side_effect=pause),
        patch.object(
            RunstenClient,
            "pair_installation",
            side_effect=[failure, RunstenNotFoundError()],
        ) as pair,
        patch.object(RunstenClient, "put_session") as put,
    ):
        async with asyncio.timeout(5):
            await setup(hass, entry)
            await waiting.wait()
            assert entry.state is ConfigEntryState.LOADED
            assert hass.states.async_entity_ids("sensor")
            assert "pending_secret" in entry.options
            retry.set()
            await asyncio.sleep(0)
            assert pair.await_count == 2
            assert "pending_secret" not in entry.options
            assert not entry.options["paired"]
            assert ir.async_get(hass).async_get_issue(
                "runsten", f"pairing_{entry.entry_id}"
            )
            put.assert_not_awaited()


async def test_http_cannot_redeem_or_send(hass, aioclient_mock):
    from homeassistant.const import CONF_URL

    mock_hosted(aioclient_mock)
    entry = hosted_entry()
    await setup(hass, entry)
    url = "http://example.test"
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_URL: url})
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    values = {k: v for k, v in OPTS.items() if k not in ("instance", "place", "paired")}
    values.update(
        track_location=False,
        pairing=OPTS["place"] + "." + OPTS["place"] + "." + "a" * 64,
    )
    result = await hass.config_entries.options.async_configure(flow["flow_id"], values)
    assert result["errors"] == {"base": "https_required"}
    assert "pending_secret" not in entry.options
    token = AsyncMock()
    client = RunstenClient(async_get_clientsession(hass), url, token, hosted=False)
    with pytest.raises(RunstenConnectionError, match="HTTPS"):
        await client.pair_installation("garage", OPTS["place"], "a" * 64)
    with pytest.raises(RunstenConnectionError, match="HTTPS"):
        await client.put_session("garage", "key", {})
    token.assert_not_awaited()


async def test_unload_cancels_pending_approval(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**{**OPTS, "paired": False, "pending_secret": "a" * 64})
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def pair(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with patch.object(RunstenClient, "pair_installation", side_effect=pair):
        async with asyncio.timeout(5):
            await setup(hass, entry)
            await started.wait()
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert cancelled.is_set()
            assert "pending_secret" in entry.options


async def test_pairing_survives_vehicle_outage(hass, aioclient_mock):

    from custom_components.runsten import async_remove_config_entry_device

    from .conftest import STATES

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**{**OPTS, "paired": False, "pending_secret": "a" * 64})
    retry = asyncio.Event()
    started = asyncio.Event()

    async def pause(seconds):
        started.set()
        await retry.wait()

    with (
        patch("custom_components.runsten.charging.sleep", side_effect=pause),
        patch.object(
            RunstenClient,
            "pair_installation",
            side_effect=[RunstenConnectionError(), None],
        ) as pair,
        patch.object(
            RunstenClient, "states", side_effect=[RunstenConnectionError(), STATES]
        ),
    ):
        async with asyncio.timeout(5):
            await setup(hass, entry)
            await started.wait()
            assert not entry.runtime_data.last_update_success
            current = SimpleNamespace(
                identifiers={("runsten", STATES[0]["vehicle_id"])}
            )
            gone = SimpleNamespace(identifiers={("runsten", "gone")})
            assert not await async_remove_config_entry_device(hass, entry, current)
            assert not await async_remove_config_entry_device(hass, entry, gone)
            assert not hass.states.async_entity_ids("sensor")
            retry.set()
            await asyncio.sleep(0)
            assert pair.await_count == 2
            assert entry.options["paired"]
            await entry.runtime_data.async_refresh()
            assert not await async_remove_config_entry_device(hass, entry, current)
            assert await async_remove_config_entry_device(hass, entry, gone)
            await hass.async_block_till_done()
            assert hass.states.async_entity_ids("sensor")


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("pair", [True, False])
@pytest.mark.parametrize(
    ("body", "rejected"),
    [
        (None, False),
        ({"error": "proxy failure"}, False),
        ({"error": {"code": "not_found", "message": "Route introuvable"}}, False),
        (
            {"error": {"code": "not_found", "message": "no such place or vehicle"}},
            False,
        ),
        ({"error": {"code": "charger_rejected", "message": "no such route"}}, True),
    ],
)
async def test_charger_404_depends_only_on_code(
    hass, aioclient_mock, hosted, pair, body, rejected
):
    from custom_components.runsten.api import RunstenNotFoundError

    prefix = HOSTED if hosted else URL + "/api/v1/"
    route = "charger-installations/" if pair else "charging-measurements/"
    source = "" if hosted else "ha/"
    target = "garage" if pair else "garage/key"
    aioclient_mock.put(prefix + route + source + target, status=404, json=body)
    client = RunstenClient(
        async_get_clientsession(hass), URL, "rst_test", hosted=hosted
    )
    with pytest.raises(RunstenNotFoundError if rejected else RunstenConnectionError):
        if pair:
            await client.pair_installation("garage", "place", "secret")
        else:
            await client.put_session("garage", "key", {"kwh": 2})


@pytest.mark.parametrize(
    ("status", "body"), [(400, {"error": {"code": "invalid_body"}}), (422, {})]
)
async def test_invalid_report_does_not_block_queue(hass, aioclient_mock, status, body):
    from homeassistant.helpers import issue_registry as ir

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    store = storage(hass, entry)
    bad = {"key": "bad", "kwh": 501}
    await store.async_save(
        {"instance": "garage", "pending": [bad, {"key": "good", "kwh": 7}]}
    )
    prefix = HOSTED + "charging-measurements/garage/"
    aioclient_mock.put(prefix + "bad", status=status, json=body)
    aioclient_mock.put(prefix + "good", status=204)

    def warning():
        return ir.async_get(hass).async_get_issue(
            "runsten", f"rejected_{entry.entry_id}"
        )

    with patch(
        "custom_components.runsten.charging.async_track_time_interval",
        return_value=lambda: None,
    ) as timer:
        await setup(hass, entry)
        send = timer.call_args.args[1]
        now = dt_util.utcnow()
        await send(now)
        await send(now + timedelta(minutes=1))
        assert (await storage(hass, entry).async_load())["pending"] == [bad]
        assert warning()
        await send(now + timedelta(hours=1))
        assert len([r for r in aioclient_mock.mock_calls if r[0] == "PUT"]) == 2
        aioclient_mock.clear_requests()
        mock_hosted(aioclient_mock)
        aioclient_mock.put(prefix + "bad", status=204)
        await hass.config_entries.async_reload(entry.entry_id)
        assert warning()
        await timer.call_args.args[1](now + timedelta(hours=2))
        assert not (await storage(hass, entry).async_load())["pending"]
        assert not warning()


async def test_rejected_report_stays_at_origin_until_opt_out(hass, aioclient_mock):
    from homeassistant.helpers import issue_registry as ir

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await storage(hass, entry).async_save(
        {"instance": "garage", "pending": [{"key": "bad"}]}
    )
    aioclient_mock.put(HOSTED + "charging-measurements/garage/bad", status=422)
    with patch(
        "custom_components.runsten.charging.async_track_time_interval",
        return_value=lambda: None,
    ) as timer:
        await setup(hass, entry)
        await timer.call_args.args[1](dt_util.utcnow())
        hass.config_entries.async_update_entry(
            entry, options={**OPTS, "instance": "other"}
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await timer.call_args.args[1](dt_util.utcnow())
        snapshot = await storage(hass, entry).async_load()
        assert snapshot["retained"] == {"garage": [{"key": "bad"}]}
        assert not snapshot["pending"]
        assert len([r for r in aioclient_mock.mock_calls if r[0] == "PUT"]) == 1
        hass.config_entries.async_update_entry(entry, options={"share_sessions": False})
        await hass.config_entries.async_reload(entry.entry_id)
        assert await storage(hass, entry).async_load() is None
        assert not ir.async_get(hass).async_get_issue(
            "runsten", f"rejected_{entry.entry_id}"
        )


@pytest.mark.parametrize("status", [400, 404, 429, 503])
async def test_non_validation_errors_keep_queue_order(hass, aioclient_mock, status):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    pending = [{"key": "first"}, {"key": "next"}]
    await storage(hass, entry).async_save({"instance": "garage", "pending": pending})
    aioclient_mock.put(
        HOSTED + "charging-measurements/garage/first",
        status=status,
        json={},
        headers={"Retry-After": "120"},
    )
    with patch(
        "custom_components.runsten.charging.async_track_time_interval",
        return_value=lambda: None,
    ) as timer:
        await setup(hass, entry)
        now = dt_util.utcnow()
        await timer.call_args.args[1](now)
        await timer.call_args.args[1](now + timedelta(minutes=1))
        assert len([r for r in aioclient_mock.mock_calls if r[0] == "PUT"]) == 1
        snapshot = await storage(hass, entry).async_load()
        assert snapshot["pending"] == pending and not snapshot["rejected_keys"]


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_failure_does_not_skip_first_report(hass, aioclient_mock, status):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    pending = [{"key": "first"}, {"key": "next"}]
    await storage(hass, entry).async_save({"instance": "garage", "pending": pending})
    aioclient_mock.put(HOSTED + "charging-measurements/garage/first", status=status)
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(type(entry), "async_start_reauth") as reauth,
    ):
        await setup(hass, entry)
        await timer.call_args.args[1](dt_util.utcnow())
        reauth.assert_called_once()
        snapshot = await storage(hass, entry).async_load()
        assert snapshot["pending"] == pending and not snapshot["rejected_keys"]


async def test_warning_tracks_each_rejected_installation(hass, aioclient_mock):
    from homeassistant.helpers import issue_registry as ir

    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await storage(hass, entry).async_save(
        {
            "instance": "garage",
            "pending": [{"key": "second"}],
            "retained": {"driveway": [{"key": "first"}], "shed": [{"key": "untried"}]},
            "rejected_keys": ["first"],
        }
    )

    def affected():
        issue = ir.async_get(hass).async_get_issue(
            "runsten", f"rejected_{entry.entry_id}"
        )
        return issue.translation_placeholders["installations"]

    with patch(
        "custom_components.runsten.charging.async_track_time_interval",
        return_value=lambda: None,
    ) as timer:
        await setup(hass, entry)
        assert affected() == "driveway"
        url = HOSTED + "charging-measurements/garage/second"
        aioclient_mock.put(url, status=422)
        await timer.call_args.args[1](dt_util.utcnow())
        assert affected() == "driveway, garage"
        aioclient_mock.clear_requests()
        mock_hosted(aioclient_mock)
        aioclient_mock.put(url, status=204)
        await hass.config_entries.async_reload(entry.entry_id)
        assert affected() == "driveway, garage"
        await timer.call_args.args[1](dt_util.utcnow())
        assert affected() == "driveway"


@pytest.mark.parametrize("hosted", [True, False])
async def test_live_routes(hass, aioclient_mock, hosted):
    prefix = (
        HOSTED + "charger-installations/"
        if hosted
        else URL + "/api/v1/charger-installations/ha/"
    )
    aioclient_mock.put(prefix + "garage/power", status=204)
    client = RunstenClient(
        async_get_clientsession(hass), URL, "rst_test", hosted=hosted
    )
    reading = {"vehicle": "car", "sampled_at": "2026-09-28T23:14:00Z", "power_w": 7300}
    await client.put_power("garage", reading, can_send=lambda: True)
    await client.put_power("garage", reading, can_send=lambda: False)
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        ("0", "W", 0),
        ("7.2", "kW", 7200),
        ("1.00005", "kW", 1000.05),
        ("nan", "W", None),
        ("-10", "W", None),
        ("unavailable", "W", None),
        ("5", "kWh", None),
    ],
)
def test_power_sample(value, unit, expected):
    from custom_components.runsten.charging import power_sample

    now = dt_util.utcnow()
    state = SimpleNamespace(
        state=value,
        attributes={"unit_of_measurement": unit, "device_class": "power"},
        last_reported=now,
        last_changed=now - timedelta(minutes=44),
    )
    reading = power_sample(state, now)
    assert (reading["power_w"] if reading else None) == expected
    assert power_sample(state, now + timedelta(seconds=90)) is None
    assert power_sample(state, now - timedelta(seconds=1)) is None


def live_entry(**extra):
    return hosted_entry(
        **OPTS, share_power=True, power="sensor.power", power_vehicle="car", **extra
    )


async def report_power(hass, watts, entity="sensor.power"):
    hass.states.async_set(
        entity, str(watts), {"device_class": "power", "unit_of_measurement": "W"}
    )
    await hass.async_block_till_done()


async def advance_live(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_live_steady_reports_between_ticks(hass, aioclient_mock, freezer):
    mock_hosted(aioclient_mock)
    entry = live_entry()
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    with patch.object(RunstenClient, "put_power") as put:
        # The charger reports 31 seconds after the old upload schedule.
        await advance_live(hass, freezer, 31)
        for i in range(26):
            await report_power(hass, 10000)
            assert put.await_count == i + 1
            assert put.call_args.args[1]["sampled_at"] == dt_util.utcnow().isoformat()
            await advance_live(hass, freezer, 60)
        await report_power(hass, 0)
        assert put.call_args.args[1]["power_w"] == 0
        await advance_live(hass, freezer, 91)
        assert put.await_count == 27
        assert not put.call_args.kwargs["can_send"]()


@pytest.mark.parametrize(
    "end", ["latest", "unplug", "opt_out", "unavailable", "unload"]
)
async def test_live_fast_reports(hass, aioclient_mock, freezer, end):
    mock_hosted(aioclient_mock)
    entry = live_entry()
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    with patch.object(RunstenClient, "put_power") as put:
        await report_power(hass, 7200)
        await advance_live(hass, freezer, 10)
        await report_power(hass, 7100)
        await advance_live(hass, freezer, 40)
        await report_power(hass, 6200)
        sampled = dt_util.utcnow().isoformat()
        assert put.await_count == 1
        if end == "unplug":
            hass.states.async_set(OPTS["plug"], "off")
        elif end == "opt_out":
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "share_power": False}
            )
        elif end == "unavailable":
            await report_power(hass, "unavailable")
        elif end == "unload":
            await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await advance_live(hass, freezer, 10)
        if end == "latest":
            assert put.await_count == 2
            assert put.call_args.args[1] == {
                "power_w": 6200,
                "sampled_at": sampled,
                "vehicle": "car",
            }
        else:
            assert put.await_count == 1


async def test_live_rate_limit_and_preheating(hass, aioclient_mock, freezer):
    mock_hosted(aioclient_mock)
    entry = live_entry()
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    with patch.object(
        RunstenClient,
        "put_power",
        side_effect=[
            RunstenRateLimitedError(125),
            RunstenConnectionError("no open charge"),
            None,
        ],
    ) as put:
        await report_power(hass, 6000)
        for _ in range(2):
            await advance_live(hass, freezer, 60)
            await report_power(hass, 6000)
        assert put.await_count == 1
        await advance_live(hass, freezer, 5)
        assert put.await_count == 2
        await advance_live(hass, freezer, 60)
        assert put.await_count == 2
        assert entry.options["paired"]
        await report_power(hass, 6200)
        assert put.await_count == 3


async def test_live_grid_follows_charger(hass, aioclient_mock, freezer):
    mock_hosted(aioclient_mock)
    entry = live_entry(
        live_solar=True, import_power="sensor.grid_in", export_power="sensor.grid_out"
    )
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    with patch.object(RunstenClient, "put_power") as put:
        await report_power(hass, 7000)
        await advance_live(hass, freezer, 5)
        await report_power(hass, 2000, "sensor.grid_in")
        await report_power(hass, 0, "sensor.grid_out")
        await advance_live(hass, freezer, 5)
        assert put.await_count == 1
        assert put.call_args.args[1]["supply"]["solar_w"] == 5000


async def test_live_without_sessions(hass, aioclient_mock, freezer):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(
        share_power=True,
        power="sensor.power",
        power_vehicle="car",
        plug=OPTS["plug"],
        instance="garage",
        place=OPTS["place"],
        paired=True,
    )
    with (
        patch.object(
            RunstenClient,
            "put_power",
            new_callable=AsyncMock,
            side_effect=[RunstenConnectionError(), None],
        ) as put,
    ):
        await setup(hass, entry)
        hass.states.async_set(OPTS["plug"], "on")

        def power(value):
            hass.states.async_set(
                "sensor.power",
                value,
                {"device_class": "power", "unit_of_measurement": "kW"},
            )

        power("7.2")
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=3))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert put.await_count == 1
        power("unavailable")
        await hass.async_block_till_done()
        assert put.await_count == 1
        power("3.3")
        await hass.async_block_till_done()
        assert put.await_count == 2
        assert put.call_args.args[1] == {
            "power_w": 3300,
            "vehicle": "car",
            "sampled_at": hass.states.get("sensor.power").last_reported.isoformat(),
        }
        allowed = put.call_args.kwargs["can_send"]
        assert allowed()
        hass.states.async_set(OPTS["plug"], "off")
        assert not allowed()
        await hass.async_block_till_done()
        assert put.await_count == 2
        assert await storage(hass, entry).async_load() is None
        await hass.config_entries.async_unload(entry.entry_id)
        assert not allowed()


async def test_live_consent_independent_of_completed_sessions(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await setup(hass, entry)
    options = hass.config_entries.options
    values = {
        "track_location": False,
        "share_sessions": True,
        "plug": OPTS["plug"],
        "meter": OPTS["meter"],
    }
    flow = await options.async_init(entry.entry_id)
    invalid = await options.async_configure(
        flow["flow_id"], {**values, "share_power": True}
    )
    assert invalid["errors"] == {"share_power": "power_sensors"}
    vehicle = next(iter(entry.runtime_data.data.labels))
    live = {"share_power": True, "power": "sensor.wallbox", "power_vehicle": vehicle}
    await options.async_configure(flow["flow_id"], {**values, **live})
    await hass.async_block_till_done()
    assert (
        entry.options["paired"]
        and entry.options["share_power"]
        and entry.options["share_sessions"]
    )
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(
        flow["flow_id"], {**values, **live, "share_power": False}
    )
    await hass.async_block_till_done()
    assert entry.options["paired"] and entry.options["share_sessions"]
    assert "power_vehicle" not in entry.options and "power" not in entry.options


@pytest.mark.parametrize(
    ("incoming", "outgoing", "solar"),
    [
        ("3200", "0", 4200),
        ("8200", "0", 0),
        ("0", "300", 7400),
        ("0", "0", 7400),
        ("150", "300", None),
        ("unavailable", "0", None),
        ("0", "-1", None),
    ],
)
def test_live_solar(hass, incoming, outgoing, solar):
    from custom_components.runsten.charging import live_sample

    opts = dict(
        plug=OPTS["plug"],
        power="sensor.charger",
        import_power="sensor.imp",
        export_power="sensor.exp",
        live_solar=True,
    )
    hass.states.async_set(opts["plug"], "on")
    for key, value, unit in [
        ("power", "7.4", "kW"),
        ("import_power", incoming, "W"),
        ("export_power", outgoing, "W"),
    ]:
        hass.states.async_set(
            opts[key], value, {"device_class": "power", "unit_of_measurement": unit}
        )
    now = dt_util.utcnow()
    result = live_sample(hass, opts, now)
    expected = {
        "power_w": 7400,
        "sampled_at": hass.states.get(opts["power"]).last_reported.isoformat(),
    }
    assert live_sample(hass, {**opts, "live_solar": False}, now) == expected
    if solar is not None:
        expected["supply"] = {"solar_w": solar, "sampled_at": expected["sampled_at"]}
    assert result == expected


def test_live_solar_skew(hass, freezer):
    from custom_components.runsten.charging import live_sample

    opts = dict(
        plug=OPTS["plug"],
        power="sensor.charger",
        import_power="sensor.imp",
        export_power="sensor.exp",
        live_solar=True,
    )
    hass.states.async_set(opts["plug"], "on")
    attrs = {"device_class": "power", "unit_of_measurement": "W"}
    hass.states.async_set(opts["export_power"], "0", attrs)
    freezer.tick(timedelta(seconds=11))
    hass.states.async_set(opts["import_power"], "2500", attrs)
    hass.states.async_set(opts["power"], "7400", attrs)
    assert "supply" not in live_sample(hass, opts, dt_util.utcnow())
    hass.states.async_set(opts["export_power"], "0", attrs)
    assert live_sample(hass, opts, dt_util.utcnow())["supply"]["solar_w"] == 4900


async def test_live_solar_options(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await setup(hass, entry)
    options = hass.config_entries.options
    values = {
        "track_location": False,
        "plug": OPTS["plug"],
        "meter": OPTS["meter"],
        "share_power": True,
        "power": "sensor.wallbox",
        "power_vehicle": next(iter(entry.runtime_data.data.labels)),
        "live_solar": True,
        "import_power": "sensor.grid_in",
        "export_power": "sensor.grid_out",
    }
    flow = await options.async_init(entry.entry_id)
    invalid = await options.async_configure(
        flow["flow_id"], {**values, "export_power": "sensor.grid_in"}
    )
    assert invalid["errors"] == {"live_solar": "live_sources"}
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert entry.options["paired"] and entry.options["live_solar"]
    assert not entry.options.get("estimate_solar")
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(flow["flow_id"], {**values, "live_solar": False})
    await hass.async_block_till_done()
    assert entry.options["paired"] and entry.options["share_power"]
    assert "import_power" not in entry.options and "export_power" not in entry.options


async def test_live_rejection_stops_until_repaired(hass, aioclient_mock):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.runsten.api import RunstenNotFoundError

    mock_hosted(aioclient_mock)
    entry = hosted_entry(
        **OPTS, share_power=True, power="sensor.power", power_vehicle="car"
    )
    with (
        patch.object(
            RunstenClient, "put_power", side_effect=RunstenNotFoundError("unpaired")
        ) as put,
    ):
        await setup(hass, entry)
        hass.states.async_set(OPTS["plug"], "on")
        hass.states.async_set(
            "sensor.power",
            "3200",
            {"device_class": "power", "unit_of_measurement": "W"},
        )
        await hass.async_block_till_done()
        assert put.await_count == 1
        assert not entry.options["paired"]
        assert ir.async_get(hass).async_get_issue(
            "runsten", f"pairing_{entry.entry_id}"
        )


async def test_live_only_edit_preserves_cable_cycle(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS, track_location=False)
    hass.states.async_set(OPTS["plug"], "off")
    hass.states.async_set(OPTS["meter"], "100", {"unit_of_measurement": "kWh"})
    await setup(hass, entry)
    coordinator = entry.runtime_data
    hass.states.async_set(OPTS["plug"], "on")
    await hass.async_block_till_done()
    values = dict(
        share_sessions=True,
        track_location=False,
        meter=OPTS["meter"],
        plug=OPTS["plug"],
        power="sensor.power",
        power_vehicle=next(iter(coordinator.data.labels)),
    )
    for enabled in (True, False):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {**values, "share_power": enabled}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()
        assert entry.runtime_data is coordinator
        with patch.object(RunstenClient, "put_power") as put:
            await report_power(hass, 3200)
            assert put.await_count == int(enabled)
    hass.states.async_set(OPTS["meter"], "102", {"unit_of_measurement": "kWh"})
    hass.states.async_set(OPTS["plug"], "off")
    await hass.async_block_till_done()
    assert (await storage(hass, entry).async_load())["pending"][0]["kwh"] == 2


async def test_live_only_without_inventory_or_meter(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(
        **OPTS, share_power=True, power="sensor.power", power_vehicle="saved"
    )
    await setup(hass, entry)
    entry.runtime_data.data.labels.clear()
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    values = dict(
        track_location=False,
        share_sessions=False,
        share_power=True,
        power="sensor.power",
        plug=OPTS["plug"],
        power_vehicle="saved",
    )
    result = await options.async_configure(flow["flow_id"], values)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["paired"] and "meter" not in entry.options
    other = hosted_entry(
        share_power=True,
        meter=OPTS["meter"],
        plug="binary_sensor.other",
        power="sensor.other",
    )
    other.add_to_hass(hass)
    flow = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        flow["flow_id"],
        {
            **values,
            "share_power": False,
            "share_sessions": True,
            "meter": OPTS["meter"],
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


async def test_period_power_without_live_sharing(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await setup(hass, entry)
    options = hass.config_entries.options
    values = {
        "track_location": False,
        "share_sessions": True,
        "share_periods": True,
        "period_power": "sensor.zaptec_power",
        "meter": OPTS["meter"],
        "plug": OPTS["plug"],
    }
    flow = await options.async_init(entry.entry_id)
    result = await options.async_configure(flow["flow_id"], values)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["period_power"] == values["period_power"]
    assert not entry.options.get("share_power") and not entry.options.get(
        "power_vehicle"
    )
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(flow["flow_id"], {**values, "share_periods": False})
    await hass.async_block_till_done()
    assert "period_power" not in entry.options


async def test_local_power_timing(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    power = "sensor.zaptec_power"
    entry = hosted_entry(**OPTS, share_periods=True, period_power=power)

    def energy(wh):
        hass.states.async_set(OPTS["meter"], str(wh), {"unit_of_measurement": "Wh"})

    def watts(value):
        hass.states.async_set(
            power, str(value), {"unit_of_measurement": "W", "device_class": "power"}
        )

    energy(0)
    hass.states.async_set(OPTS["plug"], "off")
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(RunstenClient, "put_session", new_callable=AsyncMock) as put,
        patch.object(RunstenClient, "put_power", new_callable=AsyncMock) as live,
    ):
        await setup(hass, entry)
        hass.states.async_set(OPTS["plug"], "on")
        watts(7000)
        energy(1000)
        await hass.async_block_till_done()
        watts(7000)
        energy(1000)
        await hass.async_block_till_done()
        watts(0)
        energy(1361)
        await hass.async_block_till_done()
        hass.states.async_set(OPTS["plug"], "off")
        energy(0)
        await hass.async_block_till_done()
        for call in timer.call_args_list:
            await call.args[1](dt_util.utcnow() + timedelta(seconds=121))
        live.assert_not_awaited()
        put.assert_awaited_once()
        report = put.call_args.args[2]
        (period,) = report["periods"]
        assert report["kwh"] == period["kwh"] == 1.361
        assert (
            report["started_at"]
            < period["started_at"]
            < period["ended_at"]
            < report["ended_at"]
        )
        assert "power_w" not in report and report["vehicle"] is None


async def test_live_replaced_during_token_renewal(hass, aioclient_mock, freezer):
    mock_hosted(aioclient_mock)
    entry = live_entry()
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    sent = []

    async def upload(instance, reading, *, can_send):
        if reading["power_w"] == 7200:
            freezer.tick(timedelta(seconds=2))
            hass.states.async_set(
                "sensor.power",
                "0",
                {"device_class": "power", "unit_of_measurement": "W"},
            )
            await asyncio.sleep(0)
        if can_send():
            sent.append(reading["power_w"])

    with patch.object(RunstenClient, "put_power", side_effect=upload):
        await report_power(hass, 7200)
        assert sent == [0]
        await advance_live(hass, freezer, 60)
        assert sent == [0]


@pytest.mark.parametrize("scenario", ["regular", "missing", "gap", "restart"])
async def test_zaptec_late_step(hass, aioclient_mock, freezer, scenario):
    """Replay the last 60 Wh of a charge through HA's real state listeners."""
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS, share_periods=True, period_power="sensor.power")

    def energy(wh):
        hass.states.async_set(OPTS["meter"], str(wh), {"unit_of_measurement": "Wh"})

    energy(0)
    hass.states.async_set(OPTS["plug"], "off")
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(RunstenClient, "put_session") as put,
    ):
        await setup(hass, entry)
        hass.states.async_set(OPTS["plug"], "on")
        await hass.async_block_till_done()
        freezer.tick(1)
        await report_power(hass, 3690)
        freezer.tick(60)
        await report_power(hass, 3690)
        last_active = dt_util.utcnow()
        energy(3368)
        await hass.async_block_till_done()

        # The last minute at 3690 W accounts for 61.5 Wh. After the stop
        # only repeated reports can establish that power stayed at zero.
        for minute in range(19):
            freezer.tick(60)
            if minute == 0 or (
                scenario != "missing" and not (scenario == "gap" and minute == 10)
            ):
                await report_power(hass, 0)
            energy(3368)
            await hass.async_block_till_done()
        freezer.tick(52)
        energy(3428)
        await hass.async_block_till_done()
        if scenario == "restart":
            freezer.tick(41)
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        freezer.tick(1)
        hass.states.async_set(OPTS["plug"], "off")
        await hass.async_block_till_done()
        freezer.tick(2)
        energy(0)
        await hass.async_block_till_done()
        await timer.call_args.args[1](dt_util.utcnow() + timedelta(seconds=121))
        if scenario == "restart":
            put.assert_not_awaited()
            return
        put.assert_awaited_once()
        report = put.call_args.args[2]
        assert report["coverage"] == "complete"
        assert report["kwh"] == 3.428
        if scenario == "regular":
            (period,) = report["periods"]
            assert period["ended_at"] == last_active.isoformat()
            assert period["kwh"] == 3.428
        else:
            assert "periods" not in report


async def test_token_delay_leaves_room_for_the_next_live_report(
    hass, aioclient_mock, freezer
):
    mock_hosted(aioclient_mock)
    entry = live_entry()
    await setup(hass, entry)
    hass.states.async_set(OPTS["plug"], "on")
    sent = []

    async def upload(instance, reading, *, can_send):
        if reading["power_w"] == 7200:
            freezer.tick(timedelta(seconds=35))
        if can_send():
            sent.append(reading)

    with patch.object(RunstenClient, "put_power", side_effect=upload):
        await report_power(hass, 7200)
        assert not sent
        await advance_live(hass, freezer, 25)
        await report_power(hass, 7300)
        assert [reading["power_w"] for reading in sent] == [7300]
