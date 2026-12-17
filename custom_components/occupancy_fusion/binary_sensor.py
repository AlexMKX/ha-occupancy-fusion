"""Restorable lingering occupancy and the entity-targeted ping service."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN, SERVICE_PING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .runtime import LingeringGroup


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 -- HA calls this signature
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one occupancy entity per group and register its parameterless ping."""
    for subentry_id, group in entry.runtime_data.items():
        async_add_entities(
            [LingeringOccupancySensor(group, subentry_id)],
            config_subentry_id=subentry_id,
        )
    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_PING, None, "async_ping"
    )


class LingeringOccupancySensor(BinarySensorEntity, RestoreEntity):
    """Occupancy while presence is on or a lingering deadline is running."""

    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_has_entity_name = True
    _attr_translation_key = "lingering_occupancy"
    _attr_should_poll = False

    def __init__(self, group: LingeringGroup, subentry_id: str) -> None:
        """Bind the entity to its stable subentry identity and group runtime."""
        self._group = group
        self.entity_id = f"binary_sensor.{slugify(group.name)}_lingering_occupancy"
        self._attr_unique_id = f"{subentry_id}_lingering_occupancy"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry_id)}, name=f"Occupancy Fusion: {group.name}"
        )

    @property
    def is_on(self) -> bool:
        """Return current occupancy without owning deadline logic."""
        return self._group.state.is_on(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        """Persist the exact deadline and presence flag through RestoreEntity."""
        deadline = self._group.state.deadline
        return {
            "deadline": deadline.isoformat() if deadline is not None else None,
            "presence_on": self._group.state.presence_on,
        }

    async def async_added_to_hass(self) -> None:
        """Restore and start the runtime before publishing the first state."""
        await super().async_added_to_hass()
        await self._group.async_start(self.entity_id, await self.async_get_last_state())
        self.async_on_remove(self._group.add_listener(self.async_write_ha_state))

    async def async_ping(self) -> None:
        """Extend an active countdown, leaving idle or occupied groups alone."""
        self._group.ping()
