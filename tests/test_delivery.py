"""Metered periods and compatibility with earlier receivers."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from homeassistant.util import dt as dt_util
import pytest

from custom_components.runsten.charging import storage
from custom_components.runsten.delivery import Delivery, PowerDelivery
from custom_components.runsten.solar import Solar

from .conftest import HOSTED, hosted_entry, mock_hosted, setup
from .test_charging import OPTS

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("spans", "grouped", "total"),
    [
        (
            [
                ("01:13:24", "01:39:42", 1618),
                ("02:11:07", "02:55:48", 3702),
                ("02:57:21", "04:17:18", 7047),
                ("04:18:47", "05:19:39", 3961),
            ],
            [
                ("01:13:24", "01:39:42", 1618),
                ("02:11:07", "05:19:39", 14710),
            ],
            16.328,
        ),
        (
            [
                ("00:00:12", "00:02:16", 214),
                ("01:20:46", "01:34:23", 1353),
                ("01:46:12", "02:49:40", 3428),
                ("04:17:22", "04:25:37", 441),
            ],
            [
                ("00:00:12", "00:02:16", 214),
                ("01:20:46", "01:34:23", 1353),
                ("01:44:44", "02:49:40", 3428),
                ("04:17:22", "04:25:37", 441),
            ],
            5.436,
        ),
    ],
)
@pytest.mark.parametrize("use_power", [False, True])
def test_paused_delivery(spans, grouped, total, use_power):
    def timestamp(clock):
        h, m, s = map(int, clock.split(":"))
        return START + timedelta(hours=h, minutes=m, seconds=s)

    # Simulate minute reports for each observed period. Keep the final
    # burst even when no car recorded a charge for it.
    counter = Decimal("10.000")
    tracker = (PowerDelivery if use_power else Delivery)(START, counter)
    for a, b, wh in spans:
        if use_power and a == "01:46:12":
            # A brief restart drew power without advancing the meter.
            tracker.power(timestamp("01:44:44"), 7000)
            tracker.power(timestamp("01:45:10"), 0)
        start, end = timestamp(a), timestamp(b)
        tracker.update(start, counter)
        steps = int((end - start).total_seconds() // 60) + 1
        if use_power:
            tracker.power(start, 7000)
        # Repeated reports between sparse increases, including a final
        # counter step after power has stopped.
        late = 361 if wh == 3961 else 11 if wh == 214 else 0
        for i in range(1, steps + 1):
            at = start + (end - start) * i / steps
            if use_power:
                tracker.power(at, 7000)
                tick = i if i == steps else max(1, i // 5 * 5)
                increment = (wh - late) * tick // steps
            else:
                increment = wh * i // steps
            tracker.update(at, counter + Decimal(increment) / 1000)
        counter += Decimal(wh) / 1000
        if use_power:
            tracker.power(end + timedelta(seconds=1), 0)
            if late:
                tracker.update(end + timedelta(seconds=60), counter)
    report = {"coverage": "complete", "kwh": total}
    tracker.attach(report)
    assert report["periods"] == [
        {
            "started_at": timestamp(a).isoformat(),
            "ended_at": timestamp(b).isoformat(),
            "kwh": wh / 1000,
        }
        for a, b, wh in (grouped if use_power else spans)
    ]


@pytest.mark.parametrize(
    ("seconds", "value"), [(91, 12), (30, None), (30, 9), (0, 12), (-1, 12)]
)
def test_uncertain_timing(seconds, value):
    tracker = Delivery(START, 10)
    tracker.update(START + timedelta(seconds=seconds), value)
    tracker.update(START + timedelta(seconds=120), 12)
    report = {"coverage": "complete", "kwh": 2}
    tracker.attach(report)
    assert "periods" not in report


def test_closing_reports():
    tracker = Delivery(START, 0)
    end = START + timedelta(seconds=30)
    tracker.update(end + timedelta(seconds=2), 1, end)
    tracker.update(end + timedelta(seconds=8), 2, end)
    for report in [
        {"coverage": "partial", "kwh": 2},
        {"coverage": "complete", "kwh": 3},
    ]:
        tracker.attach(report)
        assert "periods" not in report
    report = {"coverage": "complete", "kwh": 2}
    tracker.attach(report)
    assert report["periods"] == [
        {"started_at": START.isoformat(), "ended_at": end.isoformat(), "kwh": 2}
    ]


@pytest.mark.parametrize("legacy", [True, False])
async def test_schema_rejection(hass, aioclient_mock, legacy):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(
        **OPTS,
        estimate_solar=True,
        share_periods=True,
        grid_import="sensor.bought",
        grid_export="sensor.sold",
    )
    store = storage(hass, entry)
    original = {
        "key": "same",
        "kwh": 2,
        "supply": {"method": "estimated"},
        "periods": [{"kwh": 2}],
    }
    await store.async_save({"instance": "garage", "pending": [original.copy()]})
    url = HOSTED + "charging-measurements/garage/same"
    problem = (
        "unexpected property"
        if legacy
        else "invalid delivery period bounds or energy total"
    )
    aioclient_mock.put(
        url,
        status=400,
        json={
            "error": {
                "code": "invalid_body",
                "message": f"validation failed: body.periods: {problem}",
            }
        },
    )
    with patch(
        "custom_components.runsten.charging.async_track_time_interval",
        return_value=lambda: None,
    ) as timer:
        await setup(hass, entry)
        send = timer.call_args.args[1]
        now = dt_util.utcnow()
        await send(now)
        saved = await store.async_load()
        if not legacy:
            assert saved["pending"] == [original]
            assert saved["rejected_keys"] == ["same"]
            return
        original.pop("periods")
        assert saved["pending"] == [original]
        assert not saved["rejected_keys"]
        aioclient_mock.clear_requests()
        mock_hosted(aioclient_mock)
        aioclient_mock.put(url, status=204)
        await hass.config_entries.async_reload(entry.entry_id)
        await timer.call_args.args[1](now + timedelta(minutes=1))
        assert not (await storage(hass, entry).async_load())["pending"]


def test_period_limit_never_truncates_energy():
    tracker = Delivery(START, 0)
    for i in range(513):
        tracker.update(START + timedelta(seconds=2 * i), i)
        tracker.update(START + timedelta(seconds=2 * i + 1), i + 1)
        if i == 511:
            report = {"coverage": "complete", "kwh": 512}
            tracker.attach(report)
            assert len(report["periods"]) == 512
    report = {"coverage": "complete", "kwh": 513}
    tracker.attach(report)
    assert "periods" not in report


@pytest.mark.parametrize("age", [30, 60])
def test_cached_baseline(age):
    tracker = Delivery(START, 1, START - timedelta(seconds=age))
    tracker.update(START + timedelta(seconds=60), 2)
    report = {"coverage": "complete", "kwh": 1}
    tracker.attach(report)
    if age == 30:
        assert report["periods"][0]["started_at"] == START.isoformat()
    else:
        assert "periods" not in report


async def test_periods_opt_out(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await storage(hass, entry).async_save(
        {
            "instance": "garage",
            "pending": [{"key": "a", "kwh": 2, "periods": [{"kwh": 2}]}],
            "retained": {"other": [{"key": "b", "kwh": 3, "periods": [{"kwh": 3}]}]},
        }
    )
    await setup(hass, entry)
    saved = await storage(hass, entry).async_load()
    assert saved["pending"] == [{"key": "a", "kwh": 2}]
    assert saved["retained"]["other"] == [{"key": "b", "kwh": 3}]


def test_power_only_times_metered_energy():
    tracker = PowerDelivery(START, 0)

    def at(seconds):
        return START + timedelta(seconds=seconds)

    tracker.power(START, 7000)
    for i in range(1, 12):
        tracker.power(at(i * 60), 7000)
        tracker.update(at(i * 60), 0 if i < 11 else Decimal("1.234"))
    tracker.power(at(670), 0)
    tracker.update(at(680), Decimal("1.234"))
    # A separate 200 W draw must not enlarge the first period.
    for t in (740, 800, 860):
        tracker.update(at(t), Decimal("1.234"))
    tracker.power(at(860), 200)
    tracker.power(at(890), 200)
    tracker.update(at(890), Decimal("1.244"))
    tracker.stop(at(895))
    report = {"kwh": 1.244, "coverage": "complete"}
    tracker.attach(report)
    assert [p["kwh"] for p in report["periods"]] == [1.234, 0.01]
    assert report["periods"][0]["ended_at"] == at(660).isoformat()
    solar = Solar()
    solar.update(at(600), [(at(600), Decimal(0))] * 3)
    for t, value in [(660, "1.234"), (730, "1.244")]:
        solar.update(at(t), [(at(t), Decimal(v)) for v in (value, 0, 0)])
    # Both samples fall in one five-minute estimate spanning the pause.
    assert len(solar.intervals) == 1
    solar.attach(report, tracker.periods)
    assert report["supply"]["intervals"] == []


def test_continuous_tail_and_unmetered_burst():
    tracker = PowerDelivery(START, 0)
    for second, watts, wh in [
        (0, 7000, 0),
        (60, 7000, 120),
        (120, 200, 124),
        (150, 0, 124),
        (180, 500, 124),
        (206, 0, 124),
    ]:
        at = START + timedelta(seconds=second)
        tracker.power(at, watts)
        tracker.update(at, Decimal(wh) / 1000)
    report = {"coverage": "complete", "kwh": 0.124}
    tracker.attach(report)
    assert report["periods"] == [
        {
            "started_at": START.isoformat(),
            "ended_at": (START + timedelta(seconds=120)).isoformat(),
            "kwh": 0.124,
        }
    ]


@pytest.mark.parametrize("problem", ["missing", "gap", "late", "partial", "no power"])
def test_uncertain_power(problem):
    tracker = PowerDelivery(START, 0)

    def at(seconds):
        return START + timedelta(seconds=seconds)

    if problem != "no power":
        tracker.power(START, 7000)
        tracker.power(at(30), None if problem == "missing" else 7000)
    if problem == "gap":
        tracker.power(at(121), 7000)
    elif problem == "late":
        tracker.power(at(40), 0)
        for t in (60, 120, 180):
            tracker.update(at(t), 0)
    end = at(240 if problem == "late" else 60)
    tracker.update(end, 1)
    tracker.stop(end)
    report = {"kwh": 1, "coverage": "partial" if problem == "partial" else "complete"}
    tracker.attach(report)
    assert "periods" not in report


@pytest.mark.parametrize("step", ["before", "after", "after_flat"])
def test_meter_step_around_restart(step):
    tracker = PowerDelivery(START, 0)

    def at(seconds):
        return START + timedelta(seconds=seconds)

    tracker.power(START, 7000)
    tracker.power(at(30), 7000)
    tracker.update(at(30), Decimal("0.05"))
    tracker.power(at(40), 0)
    if step == "before":
        tracker.update(at(60), Decimal("0.08"))
    tracker.power(at(61), 7000)
    if step == "after_flat":
        tracker.update(at(65), Decimal("0.05"))
    tracker.update(at(70), Decimal("0.08"))
    tracker.stop(at(80))
    report = {"coverage": "complete", "kwh": 0.08}
    tracker.attach(report)
    assert report["periods"] == [
        {"started_at": START.isoformat(), "ended_at": at(80).isoformat(), "kwh": 0.08}
    ]


@pytest.mark.parametrize(
    ("delay", "idle_watts", "step_wh", "accepted"),
    [
        (1132, 0, 60, True),
        (1201, 0, 60, False),
        (1132, 50, 60, False),
        (1132, None, 60, False),
        (1132, 0, 10, False),
        (1132, 0, 100, False),
    ],
)
def test_delayed_meter_step(delay, idle_watts, step_wh, accepted):
    tracker = PowerDelivery(START, 0)
    stopped = START + timedelta(hours=2, minutes=49, seconds=39)
    last = stopped - timedelta(minutes=1)
    tracker.power(last - timedelta(minutes=1), 3700)
    tracker.update(last - timedelta(minutes=1), 0)
    tracker.power(last, 3720)
    tracker.update(last, Decimal("3.368"))
    # The last minute at 3720 W accounts for 62 Wh. The meter confirms
    # 60 Wh at 3:08:31, after reporting the same value throughout the pause.
    for second in range(0, delay, 60):
        at = stopped + timedelta(seconds=second)
        if second == 0 or idle_watts is not None:
            tracker.power(at, idle_watts or 0)
        tracker.update(at, Decimal("3.368"))
    total = Decimal(3368 + step_wh) / 1000
    tracker.update(stopped + timedelta(seconds=delay), total)
    report = {"coverage": "complete", "kwh": float(total)}
    tracker.attach(report)
    if not accepted:
        assert "periods" not in report
        return
    assert report["periods"] == [
        {
            "started_at": (last - timedelta(minutes=1)).isoformat(),
            "ended_at": last.isoformat(),
            "kwh": 3.428,
        }
    ]
    # A second step cannot spend the same minute of power twice.
    tracker.update(stopped + timedelta(seconds=delay + 60), total + Decimal("0.06"))
    report = {"coverage": "complete", "kwh": 3.488}
    tracker.attach(report)
    assert "periods" not in report


@pytest.mark.parametrize(
    ("restart", "idle_watts", "step_wh", "accepted"),
    [
        (90, 0, 120, True),
        (90, 0, 60, False),
        (90, 50, 60, False),
        (90, 50, 120, False),
        (180, None, 60, False),
        (180, None, 120, False),
        (990, 0, 120, False),  # A restart cannot renew the 20-minute allowance.
    ],
)
def test_delayed_step_after_restart(restart, idle_watts, step_wh, accepted):
    tracker = PowerDelivery(START, 0)

    def at(seconds):
        return START + timedelta(seconds=seconds)

    # Each burst delivers 60 Wh. The meter stays flat until four minutes
    # after the second stop, including throughout the pause.
    for second in range(0, restart + 300, 30):
        if second < 60 or restart <= second < restart + 60:
            tracker.power(at(second), 3600)
        elif second == 60 or second >= restart or idle_watts is not None:
            tracker.power(at(second), (idle_watts or 0) if second < restart else 0)
        tracker.update(at(second), 0)
    tracker.update(at(restart + 300), Decimal(step_wh) / 1000)
    report = {"coverage": "complete", "kwh": step_wh / 1000}
    tracker.attach(report)
    if not accepted:
        assert "periods" not in report
        return
    assert report["periods"] == [
        {
            "started_at": START.isoformat(),
            "ended_at": at(restart + 30).isoformat(),
            "kwh": 0.12,
        }
    ]


def test_delayed_step_keeps_only_aligned_solar():
    tracker = PowerDelivery(START, 0)
    solar = Solar()
    for second in range(0, 421, 60):
        at = START + timedelta(seconds=second)
        tracker.power(at, 3600 if second < 120 else 0)
        value = Decimal(0 if not second else 60 if second < 420 else 120) / 1000
        tracker.update(at, value)
        solar.update(at, [(at, value), (at, Decimal(0)), (at, Decimal(0))])
    report = {"coverage": "complete", "kwh": 0.12}
    tracker.attach(report)
    assert len(solar.intervals) == 2
    solar.attach(report, tracker.periods)
    # Grid readings from the idle interval cannot price the earlier 60 Wh.
    (period,) = report["periods"]
    (interval,) = report["supply"]["intervals"]
    assert (
        interval["ended_at"]
        == period["ended_at"]
        == (START + timedelta(minutes=1)).isoformat()
    )
    assert interval["solar_kwh"] == 0.06
    assert period["kwh"] == 0.12
