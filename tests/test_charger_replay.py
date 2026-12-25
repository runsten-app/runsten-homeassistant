"""Regression traces for offset polls, repeated readings and charger outages."""

import pytest

from .charger import simulate


@pytest.fixture
async def charger(hass, aioclient_mock, freezer, request):
    async with simulate(
        hass, aioclient_mock, freezer, **getattr(request, "param", {})
    ) as device:
        yield device


async def test_replay_records_upload_between_reports(charger):
    await charger.at(0, power=7200)
    await charger.at(48, power=6900)
    await charger.at(85, power=0)
    trace = charger.trace("offset", "48 s", 60)
    assert trace["uploads"] == [(0, 0, 7200), (60, 48, 6900)]
    assert trace["duration"] == 85
    assert trace["events"][-1] == (85, "power", 0)
    assert trace["kwh"] is None
