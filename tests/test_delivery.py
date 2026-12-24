"""Metered periods and compatibility with earlier receivers."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from homeassistant.util import dt as dt_util
import pytest

from custom_components.runsten.charging import storage
from custom_components.runsten.delivery import Delivery

from .conftest import HOSTED, hosted_entry, mock_hosted, setup
from .test_charging import OPTS

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("spans", "total"),
    [
        (
            [
                ("01:13:24", "01:39:42", 1618),
                ("02:11:07", "02:55:48", 3702),
                ("02:57:21", "04:17:18", 7047),
                ("04:18:47", "05:19:39", 3961),
            ],
            16.328,
        ),
        (
            [
                ("00:00:12", "00:02:16", 214),
                ("01:20:46", "01:34:23", 1353),
                ("01:46:12", "02:49:40", 3368),
                ("04:17:22", "04:25:37", 441),
            ],
            5.376,
        ),
    ],
)
def test_paused_delivery(spans, total):
    def at(clock):
        h, m, s = map(int, clock.split(":"))
        return START + timedelta(hours=h, minutes=m, seconds=s)

    # Simulate minute reports for each observed period. Keep the final
    # burst even when no car recorded a charge for it.
    counter = Decimal("10.000")
    tracker = Delivery(START, counter)
    expected = []
    for a, b, wh in spans:
        start, end = at(a), at(b)
        tracker.update(start, counter)
        steps = int((end - start).total_seconds() // 60) + 1
        for i in range(1, steps + 1):
            tracker.update(
                start + (end - start) * i / steps,
                counter + Decimal(wh * i // steps) / 1000,
            )
        counter += Decimal(wh) / 1000
        expected.append(
            {
                "started_at": start.isoformat(),
                "ended_at": end.isoformat(),
                "kwh": wh / 1000,
            }
        )
    report = {"coverage": "complete", "kwh": total}
    tracker.attach(report)
    assert report["periods"] == expected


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
