"""Replay a dedicated charger through Home Assistant's state machine and clock."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.runsten.api import RunstenClient

from .conftest import hosted_entry, mock_hosted, setup

OPTS = dict(
    share_sessions=True,
    meter="sensor.meter",
    plug="binary_sensor.plug",
    place="d0648696-47c1-44db-a6f9-e5eeb1612873",
    instance="garage",
    paired=True,
)


class Charger:
    """Times are seconds from plug-in. Keep repeated reports and their order."""

    def __init__(self, hass, freezer, **options):
        self.hass = hass
        self.freezer = freezer
        self.start = dt_util.utcnow()
        self.events = []
        self.wake = None
        self.live = []
        self.sessions = []
        self.entry = hosted_entry(
            **{
                **OPTS,
                "share_power": True,
                "power": "sensor.power",
                "power_vehicle": "car",
                "share_periods": True,
                "period_power": "sensor.power",
                **options,
            }
        )

    def timestamp(self, second):
        return (self.start + timedelta(seconds=second)).isoformat()

    async def put_power(self, instance, payload, *, can_send):
        assert can_send()
        self.live.append(((dt_util.utcnow() - self.start).total_seconds(), payload))

    async def put_session(self, instance, key, payload, *, can_send):
        assert can_send()
        self.sessions.append(payload)

    def track_wake(self, hass, action, when):
        # Let HA run the actual callback, even between two distant reports.
        self.wake = when
        return async_track_point_in_utc_time(hass, action, when)

    async def advance(self, target):
        delta = target - dt_util.utcnow()
        assert delta >= timedelta(0)
        if delta:
            self.freezer.tick(delta)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()

    async def at(self, second, **reports):
        """Fire pending uploads before applying the next set of reports."""
        target = self.start + timedelta(seconds=second)
        while self.wake and dt_util.utcnow() < self.wake < target:
            await self.advance(self.wake)
        await self.advance(target)
        for sensor, value in reports.items():
            self.events.append((second, sensor, value))
            attrs = {}
            if sensor in ("power", "import_power", "export_power"):
                attrs = {"device_class": "power", "unit_of_measurement": "W"}
            elif sensor != "plug":
                attrs = {
                    "device_class": "energy",
                    "state_class": "total_increasing",
                    "unit_of_measurement": "Wh",
                }
            self.hass.states.async_set(self.entry.options[sensor], str(value), attrs)
            await self.hass.async_block_till_done()

    def trace(self, scenario, variant, focus):
        """Keep only simulated measurements and the resulting report fields."""

        def seconds(stamp):
            return (datetime.fromisoformat(stamp) - self.start).total_seconds()

        result = self.sessions[0] if self.sessions else {}
        return {
            "scenario": scenario,
            "variant": variant,
            "focus": focus,
            "start": self.start.isoformat(),
            "duration": seconds(result["ended_at"])
            if result
            else (dt_util.utcnow() - self.start).total_seconds(),
            "events": self.events,
            "uploads": [
                (sent, seconds(r["sampled_at"]), r["power_w"]) for sent, r in self.live
            ],
            "kwh": result.get("kwh"),
            "coverage": result.get("coverage"),
            "periods": [
                (seconds(p["started_at"]), seconds(p["ended_at"]), p["kwh"])
                for p in result.get("periods", [])
            ],
        }

    async def unplug(self, second, wh):
        await self.at(second, plug="off")
        await self.at(second + 1, meter=wh)
        await self.at(second + 181)

    async def finish(self, second, wh):
        await self.unplug(second, wh)
        (session,) = self.sessions
        return session


@asynccontextmanager
async def simulate(hass, aioclient_mock, freezer, *, initial_wh=0, **options):
    freezer.move_to("2026-12-25 16:51:05+00:00")
    mock_hosted(aioclient_mock)
    charger = Charger(hass, freezer, **options)
    with (
        patch(
            "custom_components.runsten.charging.async_track_point_in_utc_time",
            charger.track_wake,
        ),
        patch.object(RunstenClient, "put_power", charger.put_power),
        patch.object(RunstenClient, "put_session", charger.put_session),
    ):
        await charger.at(0, plug="off", meter=initial_wh)
        await setup(hass, charger.entry)
        await charger.at(0, plug="on")
        yield charger
