"""Group storage services: thin wrappers over the ``group`` config subentries.

Every service reads and writes subentries of the single
``occupancy_fusion`` config entry, the same storage the UI subentry flow
uses (``config_flow.py``), so both paths stay interchangeable. Each
change fires the integration's update listener, which owns the reload.

Services remain registered independently of the config entry lifecycle.
"""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import ServiceCall, SupportsResponse, split_entity_id
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    ACTIVITY_DOMAINS,
    CONF_DELAY,
    CONF_GROUP_NAME,
    CONF_PRESENCE,
    DOMAIN,
    SERVICE_DELETE_GROUP,
    SERVICE_DUMP_GROUP,
    SERVICE_SET_GROUP,
    SUBENTRY_GROUP,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def _target_schema(domain: str, *, required: bool) -> vol.All[Any]:
    domains = (domain,) if required else (domain, "group")

    def validate_target(target: dict[str, Any]) -> dict[str, Any]:
        if not any(target.get(key) for key in cv.TARGET_ID_KEYS):
            if required:
                msg = "Specify at least one target"
                raise vol.Invalid(msg)
            return {}
        if any(
            split_entity_id(eid)[0] not in domains
            for eid in target.get("entity_id", ())
        ):
            msg = f"Explicit entity_id target domains must be: {', '.join(domains)}"
            raise vol.Invalid(msg)
        return target

    return vol.All(
        vol.Schema(cv.TARGET_FIELDS), cv.exclude_requires_target, validate_target
    )


def _whole_second_delay(delay: timedelta) -> timedelta:
    if delay < timedelta(seconds=1) or delay.microseconds:
        msg = "Delay must be at least one whole second, with no fractional seconds"
        raise vol.Invalid(msg)
    return delay


FIELD_VALIDATORS = {
    CONF_PRESENCE: _target_schema("binary_sensor", required=True),
    **{
        field: _target_schema(domain, required=False)
        for field, domain in ACTIVITY_DOMAINS.items()
    },
    CONF_DELAY: vol.All(cv.time_period, _whole_second_delay),
}

GROUP_NAME_VALIDATOR = vol.All(cv.string, vol.Strip, vol.Length(min=1))

SET_GROUP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_GROUP_NAME): GROUP_NAME_VALIDATOR,
        vol.Required(CONF_PRESENCE): FIELD_VALIDATORS[CONF_PRESENCE],
        **{vol.Optional(field): FIELD_VALIDATORS[field] for field in ACTIVITY_DOMAINS},
        vol.Required(CONF_DELAY): FIELD_VALIDATORS[CONF_DELAY],
    }
)

GROUP_NAME_SCHEMA = vol.Schema({vol.Required(CONF_GROUP_NAME): GROUP_NAME_VALIDATOR})


def group_data(call_data: dict[str, Any]) -> dict[str, Any]:
    """Return the ``group`` subentry ``data`` for a validated ``set_group`` payload.

    ``delay`` arrives as a :class:`datetime.timedelta` from
    the shared delay validator and is stored as whole seconds; targets are
    already normalized and unset activity fields are omitted.
    """
    return {
        CONF_PRESENCE: call_data[CONF_PRESENCE],
        **{
            field: call_data[field]
            for field in ACTIVITY_DOMAINS
            if call_data.get(field)
        },
        CONF_DELAY: int(call_data[CONF_DELAY].total_seconds()),
    }


def new_group_subentry(name: str, data: dict[str, Any]) -> ConfigSubentry:
    """Build a group subentry whose title and unique ID are its validated name."""
    return ConfigSubentry(
        data=MappingProxyType(data),
        subentry_type=SUBENTRY_GROUP,
        title=name,
        unique_id=name,
    )


def dump_data(group_name: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a ``set_group`` action block that recreates the given subentry data.

    The block is what Developer Tools shows for ``dump_group`` and what
    ``set_group`` accepts when pasted back, so it must pass
    ``SET_GROUP_SCHEMA`` unchanged. The delay is rendered zero-padded
    ``HH:MM:SS``: ``str(timedelta)`` would give ``0:10:00``, and a bare
    ``10:00`` means ten hours, not ten minutes.
    """
    seconds = int(data[CONF_DELAY])
    delay = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return {
        "action": f"{DOMAIN}.{SERVICE_SET_GROUP}",
        "data": {
            CONF_GROUP_NAME: group_name,
            CONF_PRESENCE: dict(data[CONF_PRESENCE]),
            **{field: dict(data[field]) for field in ACTIVITY_DOMAINS if field in data},
            CONF_DELAY: delay,
        },
    }


def _find_subentry(entry: ConfigEntry, group_name: str) -> ConfigSubentry | None:
    return next(
        (sub for sub in entry.subentries.values() if sub.unique_id == group_name), None
    )


def _get_subentry(entry: ConfigEntry, group_name: str) -> ConfigSubentry:
    subentry = _find_subentry(entry, group_name)
    if subentry is None:
        msg = f"Group '{group_name}' does not exist"
        raise ServiceValidationError(
            msg,
            translation_domain=DOMAIN,
            translation_key="group_not_found",
            translation_placeholders={"group_name": group_name},
        )
    return subentry


async def async_register_services(hass: HomeAssistant) -> None:
    """Register admin-only group storage services against the single config entry."""

    def entry() -> ConfigEntry:
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_found"
            )
        return entries[0]

    async def handle_set_group(call: ServiceCall) -> None:
        """Create or update the ``group`` subentry named ``group_name``."""
        group_name = call.data[CONF_GROUP_NAME]
        data = group_data(call.data)
        config_entry = entry()
        subentry = _find_subentry(config_entry, group_name)
        if subentry is None:
            hass.config_entries.async_add_subentry(
                config_entry, new_group_subentry(group_name, data)
            )
        else:
            hass.config_entries.async_update_subentry(config_entry, subentry, data=data)

    async def handle_delete_group(call: ServiceCall) -> None:
        """Remove the ``group`` subentry named ``group_name``."""
        config_entry = entry()
        subentry = _get_subentry(config_entry, call.data[CONF_GROUP_NAME])
        hass.config_entries.async_remove_subentry(config_entry, subentry.subentry_id)

    async def handle_dump_group(call: ServiceCall) -> dict[str, Any]:
        """Return the ``set_group`` action block that recreates the group."""
        group_name = call.data[CONF_GROUP_NAME]
        return dump_data(group_name, _get_subentry(entry(), group_name).data)

    async_register_admin_service(
        hass, DOMAIN, SERVICE_SET_GROUP, handle_set_group, schema=SET_GROUP_SCHEMA
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_GROUP,
        handle_delete_group,
        schema=GROUP_NAME_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DUMP_GROUP,
        handle_dump_group,
        schema=GROUP_NAME_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
