"""Replay counter updates on both sides of the cable edge."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.util import dt as dt_util
import pytest

from custom_components.runsten.api import RunstenClient
from custom_components.runsten.charging import storage

from .conftest import hosted_entry, mock_hosted, setup
from .test_charging import OPTS


@pytest.fixture
async def cycle(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS, share_periods=True)
    hass.states.async_set(OPTS["plug"], "off")
    hass.states.async_set(OPTS["meter"], "0.000", {"unit_of_measurement": "kWh"})
    with (
        patch(
            "custom_components.runsten.charging.async_track_state_change_event",
            return_value=lambda: None,
        ) as listener,
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(RunstenClient, "put_session", new_callable=AsyncMock) as put,
    ):
        await setup(hass, entry)
        start = dt_util.utcnow()

        async def event(seconds, value):
            at = start + timedelta(seconds=seconds)
            key = "plug" if value in ("on", "off") else "meter"
            state = SimpleNamespace(
                state=value, attributes={"unit_of_measurement": "kWh"}, last_reported=at
            )
            await listener.call_args.args[2](
                SimpleNamespace(
                    time_fired=at, data={"entity_id": OPTS[key], "new_state": state}
                )
            )

        async def send(seconds):
            await timer.call_args.args[1](start + timedelta(seconds=seconds))
            return put.call_args.args[2]

        await event(0, "on")
        await event(30, "1.200")
        yield SimpleNamespace(event=event, send=send, start=start, entry=entry)


@pytest.mark.parametrize("offset", [-5, -1, 0, 2, 3, 5])
async def test_unplug_zero(cycle, offset):
    events = [(60, "off"), (60 + offset, "0")]
    for seconds, value in sorted(events):
        await cycle.event(seconds, value)
    await cycle.event(90, "0")
    report = await cycle.send(181)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 1.2
    assert report["resolution_kwh"] == 0.001
    assert report["ended_at"] == (cycle.start + timedelta(seconds=60)).isoformat()
    assert report["periods"] == [
        {
            "started_at": cycle.start.isoformat(),
            "ended_at": (cycle.start + timedelta(seconds=30)).isoformat(),
            "kwh": 1.2,
        }
    ]


async def test_late_delta_before_reset_and_replug(cycle):
    await cycle.event(60, "off")
    await cycle.event(61, "1.250")
    await cycle.event(63, "0")
    await cycle.event(64, "on")
    await cycle.event(94, "0.300")
    await cycle.event(95, "off")
    await cycle.event(96, "0")
    first = await cycle.send(216)
    second = await cycle.send(276)
    assert first["kwh"] == 1.25
    assert first["periods"][0]["ended_at"] == first["ended_at"]
    assert second["kwh"] == 0.3
    assert first["coverage"] == second["coverage"] == "complete"


@pytest.mark.parametrize(
    "events",
    [
        [(50, "0"), (59, "0"), (60, "off")],
        [(60, "off"), (66, "0")],
        [(60, "off"), (63, "0"), (65, "0.2")],
        [(50, "unavailable"), (60, "off"), (62, "0")],
        [(50, "1.100"), (60, "off"), (62, "0")],
        [(50, "1.100"), (141, "1.200"), (150, "off"), (152, "0")],
    ],
)
async def test_uncertain_counter(cycle, events):
    for seconds, value in events:
        await cycle.event(seconds, value)
    report = await cycle.send(300)
    assert report["coverage"] == "partial"
    assert report["kwh"] == 1.2
    assert "periods" not in report


async def test_transient_dip(cycle):
    await cycle.event(60, "14.965")
    await cycle.event(90, "14.464")
    await cycle.event(120, "14.965")
    await cycle.event(130, "off")
    await cycle.event(133, "0")
    report = await cycle.send(251)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 14.965
    assert report["periods"][0]["kwh"] == 14.965


async def test_restart_after_zero(hass, cycle):
    await cycle.event(60, "off")
    await cycle.event(63, "0")
    await hass.config_entries.async_reload(cycle.entry.entry_id)
    queued = (await storage(hass, cycle.entry).async_load())["pending"]
    assert len(queued) == 1
    assert queued[0]["coverage"] == "partial"
    assert queued[0]["kwh"] == 1.2
    assert "periods" not in queued[0]


@pytest.mark.parametrize("scenario", ["reset", "restart", "rebound", "grid_reset"])
async def test_nonzero_baseline(hass, aioclient_mock, freezer, scenario):
    mock_hosted(aioclient_mock)
    solar = scenario == "grid_reset"
    entry = hosted_entry(
        **OPTS,
        share_periods=not solar,
        estimate_solar=solar,
        grid_import="sensor.bought",
        grid_export="sensor.sold",
    )

    def energy(entity, value):
        hass.states.async_set(
            entity,
            str(value),
            {
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
            },
        )

    energy(OPTS["meter"], "100.000")
    energy("sensor.bought", 10)
    energy("sensor.sold", 2)
    hass.states.async_set(OPTS["plug"], "off")
    with (
        patch(
            "custom_components.runsten.charging.async_track_time_interval",
            return_value=lambda: None,
        ) as timer,
        patch.object(RunstenClient, "put_session") as put,
    ):
        await setup(hass, entry)
        if scenario == "rebound":
            freezer.tick(timedelta(seconds=100))
        hass.states.async_set(OPTS["plug"], "on")
        await hass.async_block_till_done()

        async def sample(value):
            freezer.tick(timedelta(seconds=10))
            energy(OPTS["meter"], value)
            await hass.async_block_till_done()

        if solar:
            # The charger advances while both grid reports are stale.
            freezer.tick(timedelta(seconds=10))
            await sample("100.500")
        await sample("100.200" if solar else "1.000")
        if solar:
            energy("sensor.bought", 0)
            await hass.async_block_till_done()
            energy("sensor.bought", "10.1")
            energy("sensor.sold", 2)
            await hass.async_block_till_done()
        if scenario == "rebound":
            await sample("100.000")
        await sample("100.500" if scenario in ("rebound", "grid_reset") else "1.500")
        freezer.tick(timedelta(seconds=1))
        hass.states.async_set(OPTS["plug"], "off")
        await hass.async_block_till_done()
        if scenario == "restart":
            await hass.config_entries.async_reload(entry.entry_id)
            report = (await storage(hass, entry).async_load())["pending"][0]
        else:
            await sample(
                "100.500" if scenario in ("rebound", "grid_reset") else "1.500"
            )
            await timer.call_args.args[1](dt_util.utcnow() + timedelta(seconds=121))
            report = put.call_args.args[2]
        assert report["kwh"] == 0.5
        assert "supply" not in report
        if solar:
            assert report["coverage"] == "complete"
        elif scenario == "rebound":
            assert report["coverage"] == "complete"
            assert report["periods"][0]["kwh"] == 0.5
        else:
            assert report["coverage"] == "partial"
            assert "periods" not in report
