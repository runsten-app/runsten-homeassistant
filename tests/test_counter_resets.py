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
