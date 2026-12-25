"""Regression traces for offset polls, repeated readings and charger outages."""

import pytest

from .charger import simulate


@pytest.fixture
async def charger(hass, aioclient_mock, freezer, request):
    async with simulate(
        hass, aioclient_mock, freezer, **getattr(request, "param", {})
    ) as device:
        yield device


@pytest.mark.parametrize("watts", [23, 77, 100])
async def test_repeated_ramp_with_pending_energy(charger, watts):
    await charger.at(0, power=4080)
    await charger.at(60, power=0, meter=0)
    for second in (115, 115.4, 116, 117.3):
        await charger.at(second, power=watts)
    await charger.at(120, power=3600, meter=0)
    for second in range(180, 420, 60):
        await charger.at(second, power=0, meter=0)
    await charger.at(420, meter=128)
    report = await charger.finish(430, 128)
    assert report["kwh"] == 0.128
    assert report["periods"] == [
        {
            "started_at": charger.timestamp(0),
            "ended_at": charger.timestamp(180),
            "kwh": 0.128,
        }
    ]


async def test_replay_records_upload_between_reports(charger):
    await charger.at(0, power=7200)
    await charger.at(48, power=6900)
    await charger.at(85, power=0)
    trace = charger.trace("offset", "48 s", 60)
    assert trace["uploads"] == [(0, 0, 7200), (60, 48, 6900)]
    assert trace["duration"] == 85
    assert trace["events"][-1] == (85, "power", 0)
    assert trace["kwh"] is None
