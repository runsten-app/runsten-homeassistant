"""Regression traces for offset polls, repeated readings and charger outages."""

from datetime import datetime
from itertools import pairwise

import pytest

from .charger import simulate


@pytest.fixture
async def charger(hass, aioclient_mock, freezer, request):
    async with simulate(
        hass, aioclient_mock, freezer, **getattr(request, "param", {})
    ) as device:
        yield device


@pytest.mark.parametrize("offset", [7, 12, 17, 29, 30, 31, 53])
async def test_offset_minute_reports(charger, offset):
    # A startup reading and a separately scheduled poll can stay out of phase
    # for the entire charge. Check every interval, including steady reports.
    await charger.at(0, power=144)
    for minute in range(18):
        await charger.at(minute * 60 + offset, power=10094)
        await charger.at((minute + 1) * 60)
    assert len(charger.live) == (18 if offset <= 30 else 19)
    for (sent, reading), (following, _) in pairwise(charger.live):
        sampled = (
            datetime.fromisoformat(reading["sampled_at"]) - charger.start
        ).total_seconds()
        assert following - sent >= 60
        assert sampled <= sent < sampled + 90
        assert following <= sampled + 90
    assert charger.live[-1][1]["sampled_at"] == charger.timestamp(17 * 60 + offset)
    assert all(reading["power_w"] == 10094 for _, reading in charger.live[1:])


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


@pytest.mark.parametrize("next_report", [0, 10094, "unavailable"])
async def test_live_waits_for_next_report(charger, next_report):
    await charger.at(0, power=7200)
    await charger.at(7, power=10094)
    await charger.at(60)
    assert len(charger.live) == 1
    await charger.at(67, power=next_report)
    await charger.at(160)
    if next_report == "unavailable":
        assert len(charger.live) == 1
    else:
        assert len(charger.live) == 2
        assert charger.live[-1] == (
            67,
            {
                "sampled_at": charger.timestamp(67),
                "power_w": next_report,
                "vehicle": "car",
            },
        )


async def test_zero_is_not_held_for_the_next_poll(charger):
    await charger.at(0, power=10094)
    await charger.at(7, power=0)
    await charger.at(60)
    await charger.at(120)
    assert len(charger.live) == 2
    assert charger.live[-1] == (
        60,
        {"sampled_at": charger.timestamp(7), "power_w": 0, "vehicle": "car"},
    )


async def test_live_offset_with_early_and_late_polls(charger):
    # After realignment the poll cadence varies between 59 and 61 s.
    await charger.at(0, power=144)
    await charger.at(12, power=10094)
    await charger.at(60)
    await charger.at(72, power=10094)
    await charger.at(131, power=10010)
    await charger.at(132)
    await charger.at(192, power=10020)
    await charger.at(253, power=10030)
    await charger.at(312, power=10040)
    await charger.at(313)
    assert [(sent, reading["sampled_at"]) for sent, reading in charger.live] == [
        (sent, charger.timestamp(sampled))
        for sent, sampled in [
            (0, 0),
            (72, 72),
            (132, 131),
            (192, 192),
            (253, 253),
            (313, 312),
        ]
    ]


async def test_no_replay_after_unplug_while_waiting(charger):
    await charger.at(0, power=10094)
    await charger.at(10, power=10000)
    await charger.at(60)
    await charger.at(61, plug="off")
    await charger.at(70, power=10000)
    await charger.at(130)
    assert len(charger.live) == 1


@pytest.mark.parametrize(
    "charger",
    [
        {
            "live_solar": True,
            "import_power": "sensor.import",
            "export_power": "sensor.export",
        }
    ],
    indirect=True,
)
async def test_grid_wait_cannot_reintroduce_a_live_gap(charger):
    # The grid sensors are late. Waiting another ten seconds at t=87
    # would take the previous reading beyond its lifetime.
    await charger.at(0, power=144)
    await charger.at(10)
    await charger.at(27, power=10094)
    await charger.at(70)
    await charger.at(87, power=10094)
    await charger.at(90)
    await charger.at(97)
    assert len(charger.live) == 2
    sent, reading = charger.live[-1]
    assert 87 <= sent <= 90
    assert reading["sampled_at"] == charger.timestamp(87)
    assert "supply" not in reading
    await charger.at(147, power=10094, import_power=4000, export_power=0)
    await charger.at(157)
    assert charger.live[-1][1]["supply"]["solar_w"] == 6094

    # After real silence the previous reading has already expired.
    # A new sample can again wait for a fresh grid pair.
    await charger.at(270, power=7200)
    await charger.at(275, import_power=4000, export_power=0)
    await charger.at(280)
    sent, reading = charger.live[-1]
    assert sent == 280
    assert reading["supply"]["solar_w"] == 3200


async def test_replay_records_upload_between_reports(charger):
    await charger.at(0, power=7200)
    await charger.at(48, power=6900)
    await charger.at(85, power=0)
    trace = charger.trace("offset", "48 s", 60)
    assert trace["uploads"] == [(0, 0, 7200), (60, 48, 6900)]
    assert trace["duration"] == 85
    assert trace["events"][-1] == (85, "power", 0)
    assert trace["kwh"] is None
