"""Occupancy Fusion lingering occupancy integration for Home Assistant."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.helpers import config_validation as cv

from .const import (
    ACTIVITY_DOMAINS,
    CONF_DELAY,
    CONF_PRESENCE,
    DOMAIN,
    PLATFORMS,
    SUBENTRY_GROUP,
)
from .runtime import LingeringGroup
from .services import async_register_services

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:  # noqa: ARG001 -- HA calls this signature
    """Register storage services independently of the config entry lifecycle."""
    await async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Build each subentry's runtime and forward the two entity platforms."""
    entry.runtime_data = {
        subentry_id: LingeringGroup(
            hass,
            name=subentry.title,
            presence=dict(subentry.data[CONF_PRESENCE]),
            activity={
                field: subentry.data[field]
                for field in ACTIVITY_DOMAINS
                if field in subentry.data
            },
            delay=timedelta(seconds=subentry.data[CONF_DELAY]),
        )
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_GROUP
    }
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload once for each config or subentry update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload entities before stopping their shared group runtimes."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    for group in entry.runtime_data.values():
        await group.async_stop()
    return True
