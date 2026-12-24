"""Local estimation and delivery through the regular charging queue."""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.util import dt as dt_util
import pytest

from custom_components.runsten.api import RunstenClient, RunstenConnectionError
from custom_components.runsten.charging import storage
from custom_components.runsten.solar import Solar

from .conftest import hosted_entry, mock_hosted, setup
from .test_charging import OPTS

SOLAR = dict(
    **OPTS, estimate_solar=True, grid_import="sensor.bought", grid_export="sensor.sold"
)


def point(tracker, at, *values):
    tracker.update(at, [(at, Decimal(v) if v is not None else None) for v in values])


@pytest.mark.parametrize(
    "values", [(10, 4, 3), (10, 1, 2), (10, 3, 1), (10, None, 2), (7, 2, 2)]
)
def test_ambiguous(values):
    tracker = Solar()
    at = dt_util.utcnow()
    point(tracker, at, 8, 2, 2)
    point(tracker, at + timedelta(seconds=60), *values)
    assert not tracker.intervals


def test_gaps_and_skew():
    tracker = Solar()
    at = dt_util.utcnow()
    point(tracker, at, 0, 0, 0)
    tracker.update(
        at + timedelta(seconds=30), [(at + timedelta(seconds=30), 1), (at, 0), (at, 0)]
    )
    assert not tracker.intervals
    point(tracker, at + timedelta(seconds=100), 2, 1, 0)
    point(tracker, at + timedelta(seconds=160), 3, 3, 0)
    point(tracker, at + timedelta(seconds=220), 4, None, 0)
    point(tracker, at + timedelta(seconds=240), 5, 3, 0)
    point(tracker, at + timedelta(seconds=260), 6, 3, 1)
    report = {"coverage": "complete", "kwh": 6}
    tracker.attach(report)
    assert [(i["grid_kwh"], i["solar_kwh"]) for i in report["supply"]["intervals"]] == [
        (1, 0),
        (0, 1),
    ]
    for invalid in [
        {"coverage": "partial", "kwh": 6},
        {"coverage": "complete", "kwh": 1},
    ]:
        tracker.attach(invalid)
        assert "supply" not in invalid


@pytest.mark.parametrize("disable", [True, False])
@pytest.mark.parametrize("reset", [False, True])
async def test_delivery(hass, aioclient_mock, disable, reset):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**SOLAR, share_periods=True)

    def readings(charger, bought, sold):
        for name, value in zip(
            ("meter", "bought", "sold"), (charger, bought, sold), strict=True
        ):
            hass.states.async_set(
                "sensor." + name,
                str(value),
                {
                    "unit_of_measurement": "Wh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                },
            )

    readings(1000, 42000, 7000)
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
        readings(1200, 42060, 7000)
        await hass.async_block_till_done()
        if reset:
            readings(1100, 42060, 7000)
            await hass.async_block_till_done()
            readings(1200, 42060, 7000)
            await hass.async_block_till_done()
        hass.states.async_set("binary_sensor.plug", "off")
        await hass.async_block_till_done()
        readings(0 if reset else 1200, 42060, 7000)
        await hass.async_block_till_done()
        now = dt_util.utcnow()
        await callbacks[-1](now + timedelta(seconds=121))
        report = put.call_args.args[2]
        assert report["kwh"] == 0.2
        supply = report["supply"]
        assert supply["method"] == "estimated"
        (interval,) = supply["intervals"]
        (period,) = report["periods"]
        assert (
            period["started_at"]
            <= interval["started_at"]
            < interval["ended_at"]
            <= period["ended_at"]
        )
        assert (interval["grid_kwh"], interval["solar_kwh"]) == (0.06, 0.14)
        assert (
            report["started_at"]
            <= interval["started_at"]
            < interval["ended_at"]
            <= report["ended_at"]
        )
        saved = await storage(hass, entry).async_load()

        def leaves(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield from leaves(key)
                    yield from leaves(child)
            elif isinstance(value, list):
                for child in value:
                    yield from leaves(child)
            else:
                try:
                    yield Decimal(str(value))
                except InvalidOperation:
                    yield str(value)

        for payload in (saved, report):
            assert not set(leaves(payload)).intersection(
                {
                    "grid_import",
                    "grid_export",
                    "sensor.bought",
                    "sensor.sold",
                    "sensor.meter",
                    42000,
                    42060,
                    1000,
                    1200,
                    7000,
                    42,
                    Decimal("42.06"),
                    7,
                    1,
                    Decimal("1.2"),
                }
            )
        initial = put.call_args
        assert initial.kwargs["can_send"]()
        if disable:
            hass.config_entries.async_update_entry(entry, options=OPTS)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await callbacks[-1](now + timedelta(minutes=6))
        assert not initial.kwargs["can_send"]()
        assert put.call_count == 2
        assert put.call_args.args[:2] == initial.args[:2]
        assert ("supply" in put.call_args.args[2]) != disable
        assert put.call_args.args[2]["kwh"] == 0.2
        if not disable:
            assert put.call_args.args[2] == report


async def test_options(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**OPTS)
    await setup(hass, entry)
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    values = {
        k: v for k, v in SOLAR.items() if k not in ("place", "instance", "paired")
    }
    values["track_location"] = False
    for entity in ("sensor.meter", "sensor.bought", "sensor.sold"):
        hass.states.async_set(
            entity,
            "100",
            {
                "unit_of_measurement": "Wh",
                "device_class": "energy",
                "state_class": "total_increasing",
            },
        )
    for wrong in ("sensor.meter", "sensor.missing"):
        invalid = await options.async_configure(
            flow["flow_id"], {**values, "grid_import": wrong}
        )
        assert invalid["errors"]["estimate_solar"] == "solar_sensors"
    await options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done()
    assert entry.options["estimate_solar"] and entry.options["paired"]


def test_daily_limit():
    tracker = Solar()
    start = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    for minute in range(1450):
        point(tracker, start + timedelta(minutes=minute), minute, 0, 0)
    assert len(tracker.intervals) == 288
    assert sum(i[3] for i in tracker.intervals) == 1440


def test_unmatched_reset():
    tracker = Solar()
    at = dt_util.utcnow()
    point(tracker, at, 0, 10, 0)
    tracker.update(
        at + timedelta(seconds=20), [(at, 0), (at + timedelta(seconds=20), 0), (at, 0)]
    )
    point(tracker, at + timedelta(seconds=30), 20, 12, 0)
    assert not tracker.intervals
    point(tracker, at + timedelta(seconds=60), 30, 14, 0)
    assert tracker.intervals[0][2:] == (2, 8)


async def test_consent_withdrawn_during_token_renewal():
    allowed = True

    async def renew():
        nonlocal allowed
        allowed = False
        return "renewed"

    session = Mock()
    client = RunstenClient(session, "https://example.test", renew, hosted=True)
    await client.put_session("garage", "key", {"supply": {}}, can_send=lambda: allowed)
    session.request.assert_not_called()


async def test_pairing_survives_solar_retry(hass, aioclient_mock):
    mock_hosted(aioclient_mock)
    entry = hosted_entry()
    await setup(hass, entry)
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    values = {
        k: v for k, v in SOLAR.items() if k not in ("place", "instance", "paired")
    }
    values["track_location"] = False
    secret = "a" * 64
    code = OPTS["place"] + "." + OPTS["place"] + "." + secret
    invalid = await options.async_configure(
        flow["flow_id"], {**values, "pairing": code}
    )
    assert invalid["errors"] == {"estimate_solar": "solar_sensors"}
    assert secret not in str(invalid)
    with patch.object(
        RunstenClient, "pair_installation", new_callable=AsyncMock
    ) as pair:
        await options.async_configure(
            flow["flow_id"], {**values, "estimate_solar": False}
        )
        await hass.async_block_till_done()
        pair.assert_awaited_once_with(OPTS["place"], OPTS["place"], secret)


def test_solar_across_pause():
    tracker = Solar()
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    first, pause, end = (start + timedelta(seconds=s) for s in (30, 60, 90))
    point(tracker, start, 0, 0, 0)
    point(tracker, first, 1, 0, 0)
    tracker.update(pause, [(pause, 1), (first, 0), (first, 0)])
    point(tracker, end, 2, 0, 0)
    report = {"coverage": "complete", "kwh": 2}
    tracker.attach(report, [(start, first, 1), (pause, end, 1)])
    assert report["supply"]["intervals"] == []
