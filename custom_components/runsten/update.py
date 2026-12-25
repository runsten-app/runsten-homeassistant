"""The software of a vehicle: the version installed and the one waiting."""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RunstenConfigEntry
from .entity import RunstenEntity, async_add_vehicle_entities, reading, tells_software

PARALLEL_UPDATES = 0

SOFTWARE = UpdateEntityDescription(
    key="software",
    translation_key="software",
    device_class=UpdateDeviceClass.FIRMWARE,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RunstenConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the software of each vehicle that tells its version."""
    async_add_vehicle_entities(
        entry,
        async_add_entities,
        (SOFTWARE,),
        lambda _, s: tells_software(s),
        RunstenSoftware,
    )


class RunstenSoftware(RunstenEntity, UpdateEntity):
    """A vehicle's software. Runsten installs nothing: no install feature."""

    # Without it, Home Assistant ignores in_progress and update_percentage.
    _attr_supported_features = UpdateEntityFeature.PROGRESS

    @property
    def _update(self) -> dict[str, Any] | None:
        return reading(self.state_data, "software_update")

    @property
    def installed_version(self) -> str | None:
        """The version the vehicle runs."""
        return reading(self.state_data, "software")

    @property
    def latest_version(self) -> str | None:
        """The version waiting, None when the vehicle does not name it."""
        if self._update is None:
            return self.installed_version
        return self._update.get("version")

    @property
    def in_progress(self) -> bool:
        """Whether the vehicle installs it now."""
        return self._update is not None and self._update.get("status") == "installing"

    @property
    def update_percentage(self) -> float | None:
        """How much of it is installed, while it installs."""
        return self._update.get("install_pct") if self.in_progress else None
