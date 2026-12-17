"""Timestamp view of a group's active lingering countdown."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .runtime import LingeringGroup


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 -- HA calls this signature
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the timestamp view under the same subentry and device as occupancy."""
    for subentry_id, group in entry.runtime_data.items():
        async_add_entities(
            [LingeringUntilSensor(group, subentry_id)], config_subentry_id=subentry_id
        )


class LingeringUntilSensor(SensorEntity):
    """Show the deadline only while an unoccupied group's countdown runs."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_has_entity_name = True
    _attr_translation_key = "lingering_until"
    _attr_should_poll = False

    def __init__(self, group: LingeringGroup, subentry_id: str) -> None:
        """Bind this read-only view to the group's stable subentry identity."""
        self._group = group
        self.entity_id = f"sensor.{slugify(group.name)}_lingering_until"
        self._attr_unique_id = f"{subentry_id}_lingering_until"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry_id)}, name=f"Occupancy Fusion: {group.name}"
        )

    @property
    def native_value(self) -> datetime | None:
        """Return unknown when presence is on or the deadline has expired."""
        return self._group.state.until(dt_util.utcnow())

    async def async_added_to_hass(self) -> None:
        """Publish whenever the shared state changes; occupancy owns restoration."""
        await super().async_added_to_hass()
        self.async_on_remove(self._group.add_listener(self.async_write_ha_state))
