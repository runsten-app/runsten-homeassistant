"""Local estimation and delivery through the regular charging queue."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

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
async def test_delivery(hass, aioclient_mock, disable):
    mock_hosted(aioclient_mock)
    entry = hosted_entry(**SOLAR)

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
        hass.states.async_set("binary_sensor.plug", "off")
        await hass.async_block_till_done()
        readings(1200, 42060, 7000)
        await hass.async_block_till_done()
        now = dt_util.utcnow()
        await callbacks[-1](now + timedelta(seconds=121))
        report = put.call_args.args[2]
        assert report["kwh"] == 0.2
        supply = report["supply"]
        assert supply["method"] == "estimated"
        (interval,) = supply["intervals"]
        assert (interval["grid_kwh"], interval["solar_kwh"]) == (0.06, 0.14)
        assert (
            report["started_at"]
            <= interval["started_at"]
            < interval["ended_at"]
            <= report["ended_at"]
        )
        saved = str(await storage(hass, entry).async_load())
        assert "grid_import" not in saved and "sensor.bought" not in saved
        if disable:
            hass.config_entries.async_update_entry(entry, options=OPTS)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await callbacks[-1](now + timedelta(minutes=6))
        assert put.call_count == 2
        assert ("supply" in put.call_args.args[2]) != disable
        assert put.call_args.args[2]["kwh"] == 0.2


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
