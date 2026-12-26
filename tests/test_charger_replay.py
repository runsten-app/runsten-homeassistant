"""Regression traces for offset polls, repeated readings and charger outages."""

from datetime import datetime
from itertools import pairwise
import json
from pathlib import Path

import pytest

from .charger import simulate


@pytest.fixture(scope="module")
def replays(pytestconfig):
    traces = []
    yield traces
    if pytestconfig.getoption("--charger-replay") and traces:
        template = (
            Path(__file__).with_name("charger-replay.html").read_text(encoding="utf-8")
        )
        payload = json.dumps(traces, allow_nan=False, separators=(",", ":")).replace(
            "<", r"\u003c"
        )
        path = pytestconfig.rootpath / "charger-replay.html"
        path.write_text(template.replace("__TRACES__", payload), encoding="utf-8")


@pytest.fixture
async def charger(hass, aioclient_mock, freezer, request):
    async with simulate(
        hass, aioclient_mock, freezer, **getattr(request, "param", {})
    ) as device:
        yield device


@pytest.mark.parametrize("offset", [7, 12, 17, 29, 30, 31, 53])
async def test_offset_minute_reports(charger, offset, replays):
    # A startup reading and a separately scheduled poll can stay out of phase
    # for the entire charge. Check every interval, including steady reports.
    await charger.at(0, power=144)
    for minute in range(18):
        await charger.at(minute * 60 + offset, power=10094)
        await charger.at((minute + 1) * 60)
    replays.append(charger.trace("offset", f"{offset} s", 60))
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
async def test_repeated_ramp_with_pending_energy(charger, watts, replays):
    await charger.at(0, power=4080)
    await charger.at(60, power=0, meter=0)
    for second in (115, 115.4, 116, 117.3):
        await charger.at(second, power=watts)
    await charger.at(120, power=3600, meter=0)
    for second in range(180, 420, 60):
        await charger.at(second, power=0, meter=0)
    await charger.at(420, meter=128)
    report = await charger.finish(430, 128)
    replays.append(charger.trace("ramp", f"{watts} W", 115))
    assert report["kwh"] == 0.128
    assert report["periods"] == [
        {
            "started_at": charger.timestamp(0),
            "ended_at": charger.timestamp(180),
            "kwh": 0.128,
        }
    ]


# Published power windows relative to 16:51:05 UTC and metered Wh. Intermediate
# minute readings are synthetic. The final 74 Wh arrived 163 s after power fell.
WINDOWS = [
    (0, 214, 605),
    (366, 581, 602),
    (671, 1035, 1035),
    (1235, 1448, 606),
    (1572, 1636, 252),
]


# Shift the synthetic meter baseline to reproduce the reported 9.69 kWh
# at the third pause without changing the energy of any window.
BASELINE_WH = 9690 - sum(wh for _, _, wh in WINDOWS[:3])


SESSION_METER = {"initial_wh": BASELINE_WH, "session_meter": True}


@pytest.mark.parametrize(
    "charger,outage,duration",
    [
        (SESSION_METER, ("plug", "power", "meter"), 2),
        ({"initial_wh": BASELINE_WH}, ("plug", "power", "meter"), 2),
        (SESSION_METER, ("power", "meter"), 2),
        (SESSION_METER, ("power", "meter", "plug"), 2),
        (SESSION_METER, (), 0),
        (SESSION_METER, ("meter",), 2),
        (SESSION_METER, ("power",), 2),
        (SESSION_METER, ("meter", "power"), 2),
        (SESSION_METER, ("power", "meter"), 6),
    ],
    indirect=["charger"],
)
async def test_four_pauses(charger, outage, duration, replays):
    session_meter = charger.entry.options.get("session_meter", False)
    total = BASELINE_WH
    last = 0
    for start, end, wh in WINDOWS:
        for second in range(last + 60, start, 60):
            await charger.at(second, power=0, meter=total)
        if start == 1235:
            for offset in (0, 0.7, 1.6, 2.3):
                await charger.at(start + offset, power=144)
            await charger.at(start + 5, power=10094, meter=total)
        else:
            await charger.at(start, power=10094, meter=total)
        delayed = 74 if end == WINDOWS[-1][1] else 0
        for second in range(start + 60, end, 60):
            # The first poll after the short second pause is flat.
            step = 0 if second == 731 else (second - start) * wh // (end - start)
            await charger.at(second, power=10094, meter=total + min(step, wh - delayed))
        total += wh
        last = end
        await charger.at(end, power=10094, meter=total - delayed)
        if (
            end == 1035
            and duration == 2
            and ("plug" in outage or outage == ("power", "meter"))
        ):
            # Replay the published UTC timestamps, plus controls with a
            # continuous cable or a cable returning after the counter.
            assert total == 9690
            if "plug" in outage:
                await charger.at(1036.988, plug="unavailable")
            await charger.at(1036.990, power="unavailable")
            await charger.at(1036.991, meter="unavailable")
            if outage[0] == "plug":
                await charger.at(1038.993, plug="on")
            await charger.at(1038.995, power=0, meter=total)
            if outage[-1] == "plug":
                await charger.at(1038.997, plug="on")
        elif end == 1035 and outage:
            await charger.at(end + 1, **dict.fromkeys(outage, "unavailable"))
            await charger.at(
                end + 1 + duration,
                **{key: 0 if key == "power" else total for key in outage},
            )
        if end != 1035 or "power" not in outage:
            await charger.at(end + 4, power=0)
    for second in (60, 120):
        await charger.at(last + second, power=0, meter=total - 74)
    await charger.at(last + 163, meter=total)
    await charger.unplug(last + 170, total)
    focus = 1036.991 if outage else 1036
    trace = charger.trace("pauses", [duration, *outage], focus)
    # End both timelines at unplug, excluding the mock upload wait.
    trace["duration"] = last + 170
    trace["session_meter"] = session_meter
    replays.append(trace)
    if not session_meter:
        assert not charger.sessions
        return
    (report,) = charger.sessions
    assert report["kwh"] == 3.100
    if duration > 5:
        assert report["coverage"] == "partial"
        assert "periods" not in report
        return
    assert report["coverage"] == "complete"
    assert report["periods"] == [
        {
            "started_at": charger.timestamp(start),
            "ended_at": charger.timestamp(end),
            "kwh": wh / 1000,
        }
        for start, end, wh in WINDOWS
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


@pytest.mark.parametrize("sensor", ["power", "meter"])
@pytest.mark.parametrize("duration", [2, 5, 5.001, 60, None])
async def test_sensor_returns_or_unplug_occurs_first(charger, sensor, duration):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, **{sensor: "unavailable"})
    await charger.at(62, **{sensor: "unavailable"})
    if duration is not None:
        await charger.at(61 + duration, **{sensor: 0 if sensor == "power" else 60})
    report = await charger.finish(63 if duration is None else 62 + duration, 60)
    recovered = duration is not None and duration <= 5
    assert report["kwh"] == 0.06
    assert report["coverage"] == (
        "partial" if sensor == "meter" and not recovered else "complete"
    )
    assert ("periods" in report) == recovered


@pytest.mark.parametrize("sensor", ["power", "meter"])
@pytest.mark.parametrize("age", [90, 91])
async def test_interruption_cannot_refresh_a_stale_baseline(charger, sensor, age):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    if sensor == "meter":
        await charger.at(61, power=0)
    await charger.at(60 + age - 2, **{sensor: "unavailable"})
    await charger.at(60 + age, **{sensor: 0 if sensor == "power" else 60})
    report = await charger.finish(60 + age + 1, 60)
    assert report["kwh"] == 0.06
    assert report["coverage"] == (
        "partial" if sensor == "meter" and age > 90 else "complete"
    )
    assert ("periods" in report) == (age <= 90)


@pytest.mark.parametrize("recovery", ["unknown", "broken", 0, 12])
async def test_meter_invalid_or_reset_during_interruption(charger, recovery):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, meter="unavailable")
    await charger.at(63, meter=recovery, power=0)
    await charger.at(70, meter=72)
    report = await charger.finish(75, 72)
    assert report["coverage"] == "partial"
    assert "periods" not in report


@pytest.mark.parametrize("charger", [{"session_meter": True}], indirect=True)
@pytest.mark.parametrize(
    "failure",
    [
        "reset",
        "drop",
        "late_meter",
        "late_plug",
        "missing",
        "restored",
        "off",
        "unknown",
        "stale",
        "repeated",
        "zero_baseline",
    ],
)
async def test_ambiguous_cable_gap_discards_session(charger, failure):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=0 if failure == "zero_baseline" else 60)
    start = 151 if failure == "stale" else 61
    await charger.at(start, plug="unavailable")
    if failure == "repeated":
        await charger.at(start + 1, plug="on")
        await charger.at(start + 3, plug="unavailable")
    if failure == "restored":
        charger.hass.states.async_set(
            charger.entry.options["meter"],
            "60",
            {"restored": True, "unit_of_measurement": "Wh"},
        )
        await charger.hass.async_block_till_done()
    if failure in ("off", "unknown"):
        await charger.at(start + 1, plug=failure)
    if failure == "late_plug":
        await charger.at(start + 2, meter=60)
        await charger.at(start + 5.001, plug="on")
    elif failure != "off":
        await charger.at(start + 4, plug="on")
        if failure != "missing":
            delay = 5.001 if failure in ("late_meter", "repeated") else 5
            await charger.at(
                start + delay, meter={"reset": 0, "drop": 59}.get(failure, 60)
            )
    await charger.unplug(start + 10, 70)
    assert not charger.sessions


@pytest.mark.parametrize("charger", [{"session_meter": True}], indirect=True)
async def test_cable_gap_keeps_increasing_meter_at_deadline(charger):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, meter="unavailable", plug="unavailable")
    await charger.at(64, meter=64)
    await charger.at(66, plug="on")
    await charger.at(70, meter=70, power=0)
    report = await charger.finish(75, 70)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 0.070


async def test_cable_loss_discards_cycle_even_during_brief_outage(charger):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, power="unavailable", meter="unavailable", plug="unavailable")
    await charger.at(63, plug="on", meter=60, power=0)
    await charger.at(70, plug="off")
    await charger.at(71, meter=60)
    await charger.at(260)
    assert not charger.sessions
    await charger.at(270, meter=60, plug="on", power=7200)
    await charger.at(300, power=7200, meter=120)
    report = await charger.finish(301, 120)
    assert report["started_at"] == charger.timestamp(270)
    assert report["coverage"] == "complete"
    assert report["periods"][0]["kwh"] == 0.06


@pytest.mark.parametrize(
    "charger",
    [
        {
            "estimate_solar": True,
            "grid_import": "sensor.bought",
            "grid_export": "sensor.sold",
            "period_power": None,
            "share_power": False,
        }
    ],
    indirect=True,
)
async def test_meter_recovery_preserves_delta_without_inventing_solar(charger):
    await charger.at(1, grid_import=0, grid_export=0, meter=0)
    await charger.at(30, grid_import=10, grid_export=0, meter=30)
    await charger.at(60, meter="unavailable", grid_import=20, grid_export=0)
    await charger.at(62, meter=62)
    report = await charger.finish(70, 62)
    assert report["coverage"] == "complete"
    assert report["kwh"] == report["periods"][0]["kwh"] == 0.062
    (interval,) = report["supply"]["intervals"]
    assert interval["ended_at"] == charger.timestamp(30)
    assert interval["solar_kwh"] == 0.020
    assert not charger.live


@pytest.mark.parametrize(
    "charger",
    [dict(estimate_solar=True, grid_import="sensor.bought", grid_export="sensor.sold")],
    indirect=True,
)
@pytest.mark.parametrize("duration", [2, 6])
async def test_power_outage_preserves_counter_based_solar(charger, duration):
    await charger.at(0, power=3600)
    await charger.at(1, grid_import=0, grid_export=0, meter=0)
    await charger.at(29, power="unavailable")
    # All three energy counters report while the power sensor is still down.
    await charger.at(30, grid_import=10, grid_export=0, meter=30)
    await charger.at(29 + duration, power=3600)
    report = await charger.finish(40, 30)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 0.030
    assert ("periods" in report) == (duration == 2)
    (interval,) = report["supply"]["intervals"]
    assert interval["ended_at"] == charger.timestamp(30)
    assert interval["grid_kwh"] == 0.010
    assert interval["solar_kwh"] == 0.020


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


@pytest.mark.parametrize("before", ["power", "meter"])
async def test_final_increment_during_pause_recovery(charger, before):
    await charger.at(0, power=3600)
    await charger.at(50, meter=50)
    await charger.at(60, power=3600)
    await charger.at(61, meter="unavailable", power="unavailable")
    if before == "power":
        await charger.at(63, power=0, meter=60)
    else:
        await charger.at(63, meter=60, power=0)
    report = await charger.finish(70, 60)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 0.06
    assert report["periods"] == [
        {
            "started_at": charger.timestamp(0),
            "ended_at": charger.timestamp(60),
            "kwh": 0.06,
        }
    ]


async def test_cable_attribute_update_does_not_end_meter_outage(charger):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, meter="unavailable")
    charger.hass.states.async_set(
        charger.entry.options["plug"], "on", {"updated": True}
    )
    await charger.hass.async_block_till_done()
    await charger.at(63, meter=60, power=0)
    report = await charger.finish(70, 60)
    assert report["coverage"] == "complete"
    assert report["periods"][0]["kwh"] == 0.06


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


@pytest.mark.parametrize("sensor", ["power", "meter"])
async def test_restored_values_cannot_confirm_recovery(charger, sensor):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    entity = charger.entry.options[sensor]
    state = charger.hass.states.get(entity)
    await charger.at(61, **{sensor: "unavailable"})
    await charger.at(63)
    charger.hass.states.async_set(
        entity, state.state, {**state.attributes, "restored": True}
    )
    await charger.hass.async_block_till_done()
    await charger.at(64, power=0, meter=60)
    report = await charger.finish(70, 60)
    assert report["coverage"] == ("partial" if sensor == "meter" else "complete")
    assert report["kwh"] == 0.06
    assert "periods" not in report


@pytest.mark.parametrize("late", ["meter", "power"])
async def test_simultaneous_outages_have_independent_deadlines(charger, late):
    await charger.at(0, power=3600)
    await charger.at(60, power=3600, meter=60)
    await charger.at(61, meter="unavailable", power="unavailable")
    if late == "power":
        await charger.at(63, meter=60)
        await charger.at(67, power=0)
    else:
        await charger.at(63, power=0)
        await charger.at(67, meter=60)
    report = await charger.finish(70, 60)
    assert report["coverage"] == ("partial" if late == "meter" else "complete")
    assert report["kwh"] == 0.06
    assert "periods" not in report


async def test_replay_records_upload_between_reports(charger):
    await charger.at(0, power=7200)
    await charger.at(48, power=6900)
    await charger.at(85, power=0)
    trace = charger.trace("offset", "48 s", 60)
    assert trace["uploads"] == [(0, 0, 7200), (60, 48, 6900)]
    assert trace["duration"] == 85
    assert trace["events"][-1] == (85, "power", 0)
    assert trace["kwh"] is None


@pytest.mark.parametrize("charger", [{"session_meter": True}], indirect=True)
async def test_cable_gap_cannot_reopen_an_unplugged_cycle(charger):
    await charger.at(0, power=3600)
    await charger.at(60, meter=60, power=0)
    await charger.at(61, plug="off")
    await charger.at(62, plug="unavailable")
    await charger.at(63, meter=60)
    await charger.at(64, plug="on")
    await charger.at(65, meter=0, power=3600)
    await charger.at(75, meter=10, power=0)
    await charger.unplug(76, 10)
    assert not charger.sessions


@pytest.mark.parametrize(
    "charger",
    [
        dict(
            session_meter=True,
            estimate_solar=True,
            grid_import="sensor.bought",
            grid_export="sensor.sold",
            share_periods=False,
        )
    ],
    indirect=True,
)
async def test_cable_gap_does_not_bridge_missing_grid_reading(charger):
    await charger.at(1, grid_import=0, grid_export=0, meter=0)
    await charger.at(30, grid_import=10, grid_export=0, meter=30)
    await charger.at(31, plug="unavailable")
    await charger.at(32, meter=32)
    await charger.at(33, grid_import="unavailable")
    await charger.at(34, grid_import=11, grid_export=0, meter=34)
    await charger.at(35, plug="on")
    report = await charger.finish(40, 34)
    assert report["coverage"] == "complete"
    assert report["kwh"] == 0.034
    (interval,) = report["supply"]["intervals"]
    assert interval["ended_at"] == charger.timestamp(30)
