"""The coordinator: the state of every vehicle of the account, once a minute."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    Account,
    RunstenAuthError,
    RunstenClient,
    RunstenError,
    RunstenRateLimitedError,
)
from .const import DETAILS_INTERVAL, DOMAIN, ISSUE_FREE, UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)

type RunstenConfigEntry = ConfigEntry[RunstenCoordinator]

# The brand of a vehicle, from the provider of the connection that reads it.
BRANDS = {
    "volvo": "Volvo",
    "polestar": "Polestar",
    "polestar_id": "Polestar",
    "tesla": "Tesla",
    "tesla_fleet": "Tesla",
}

# The characters of a vehicle's ID that tell it apart where nothing else does.
ID_DIGITS = 6


@dataclass
class RunstenData:
    """What the coordinator read of the account."""

    account: Account | None = None
    # The vehicles (the core's Vehicle) and their states (State), by vehicle ID.
    vehicles: dict[str, dict[str, Any]] = field(default_factory=dict)
    states: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Each vehicle's health (the core's Health), None where Runsten serves none. Also
    # under "health" in its state, for the entities.
    health: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    # Each vehicle's name, as the web interface gives it (labels).
    labels: dict[str, str] = field(default_factory=dict)


class RunstenCoordinator(DataUpdateCoordinator[RunstenData]):
    """Reads the states of the account's vehicles; their details and its offer hourly."""

    config_entry: RunstenConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: RunstenConfigEntry, client: RunstenClient
    ) -> None:
        """Poll the account through client once a minute."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.subscribe_power: Callable[[str | None], None] | None = None
        self.stop_charging: Callable[[], Awaitable[None]] | None = None
        self._details_at: datetime | None = None

    @property
    def inventory_known(self) -> bool:
        """An empty inventory is authoritative only after a successful read."""
        return self._details_at is not None

    async def _async_update_data(self) -> RunstenData:
        previous = self.data or RunstenData()
        try:
            states = {s["vehicle_id"]: s for s in await self.client.states()}
            now = dt_util.utcnow()
            if (
                self._details_at is None
                or now - self._details_at >= DETAILS_INTERVAL
                or not states.keys() <= previous.vehicles.keys()
            ):
                account = await self.client.account()
                vehicles = {v["id"]: v for v in await self.client.vehicles()}
                health = await self._health(vehicles, previous.health)
                self._details_at = now
                data = RunstenData(
                    account,
                    vehicles,
                    with_health(states, health),
                    health,
                    labels(vehicles),
                )
                self._details_changed(data)
                self._software_changed(data)
                return data
        except RunstenAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except RunstenRateLimitedError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="rate_limited"
            ) from err
        except RunstenError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        data = RunstenData(
            previous.account,
            previous.vehicles,
            with_health(states, previous.health),
            previous.health,
            previous.labels,
        )
        self._software_changed(data)
        return data

    async def _health(
        self,
        vehicles: Iterable[str],
        previous: dict[str, dict[str, Any] | None],
    ) -> dict[str, dict[str, Any] | None]:
        """Read each vehicle's health; a failure keeps the previous one.

        The states are read already: the health never makes them unavailable. A refused
        token does, as on any other route.
        """

        async def read(vehicle_id: str) -> dict[str, Any] | None:
            try:
                return await self.client.health(vehicle_id)
            except RunstenAuthError:
                raise
            except RunstenError as err:
                _LOGGER.debug("Vehicle health not read: %s", err)
                return previous.get(vehicle_id)

        ids = list(vehicles)
        return dict(
            zip(ids, await asyncio.gather(*(read(i) for i in ids)), strict=True)
        )

    def _software_changed(self, data: RunstenData) -> None:
        """Give each device the version of its vehicle's software, where told."""
        registry = dr.async_get(self.hass)
        # Identifiers are unique only within a config entry.
        devices = {
            identifier: device
            for device in dr.async_entries_for_config_entry(
                registry, self.config_entry.entry_id
            )
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
        for vehicle_id in data.vehicles:
            device = devices.get(vehicle_id)
            software = (data.states.get(vehicle_id) or {}).get("software") or {}
            version = software.get("value")
            if device is not None and device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)

    def _details_changed(self, data: RunstenData) -> None:
        """Name the devices, remove those of the vehicles gone, and tell a Free account."""
        entry = self.config_entry
        registry = dr.async_get(self.hass)
        for vehicle_id, vehicle in data.vehicles.items():
            registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, vehicle_id)},
                name=data.labels[vehicle_id],
                manufacturer=brand(vehicle),
                model=model_name(vehicle),
            )
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if not any(
                d == DOMAIN and i in data.vehicles for d, i in device.identifiers
            ):
                registry.async_remove_device(device.id)

        issue_id = f"{ISSUE_FREE}_{entry.entry_id}"
        if data.account is not None and data.account.free:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                learn_more_url=data.account.offer_url,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_FREE,
                translation_placeholders={
                    "minutes": str(max(1, data.account.read_every_s // 60)),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)


def with_health(
    states: dict[str, dict[str, Any]], health: dict[str, dict[str, Any] | None]
) -> dict[str, dict[str, Any]]:
    """Return the states, each with its vehicle's health."""
    return {i: {**state, "health": health.get(i)} for i, state in states.items()}


def brand(vehicle: dict[str, Any]) -> str | None:
    """Return the vehicle's brand, as written."""
    return BRANDS.get(vehicle.get("connection", {}).get("provider", ""))


def model_name(vehicle: dict[str, Any]) -> str | None:
    """Return what the vehicle is: the variant in effect, else the family."""
    model = vehicle.get("model") or {}
    variant = model.get("variant") or {}
    return variant.get("name") or model.get("family")


def label(vehicle: dict[str, Any]) -> str:
    """Name the vehicle as the web interface does, never by its VIN.

    The name its owner gave it, else the variant or the family with the model year;
    before its details are read, the brand and the first characters of its ID.
    """
    sheet = vehicle.get("sheet") or {}
    if sheet.get("name"):
        return sheet["name"]
    name = model_name(vehicle)
    if not name:
        return f"{brand(vehicle) or 'Runsten'} {vehicle['id'][:ID_DIGITS]}"
    year = (vehicle.get("model") or {}).get("model_year")
    return f"{name} · {year}" if year else name


def labels(vehicles: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Name the vehicles: two that read alike end with the first characters of their ID."""
    names = {vehicle_id: label(v) for vehicle_id, v in vehicles.items()}
    count = Counter(names.values())
    return {
        vehicle_id: f"{name} · {vehicle_id[:ID_DIGITS]}" if count[name] > 1 else name
        for vehicle_id, name in names.items()
    }
