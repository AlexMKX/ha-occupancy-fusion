"""Config flow for Occupancy Fusion integration: one entry, groups as subentries."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import ATTR_AREA_ID
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.selector import (
    AreaSelector,
    AreaSelectorConfig,
    BooleanSelector,
    DurationSelector,
    DurationSelectorConfig,
    TargetSelector,
    TargetSelectorConfig,
)

from .const import (
    ACTIVITY_DOMAINS,
    CONF_ACTIVITY_LIGHTS,
    CONF_ACTIVITY_SWITCHES,
    CONF_AREAS,
    CONF_DELAY,
    CONF_LIGHTS,
    CONF_PRESENCE,
    CONF_SWITCHES,
    DEFAULT_DELAY,
    DOMAIN,
    SUBENTRY_GROUP,
)
from .services import (
    FIELD_VALIDATORS,
    GROUP_NAME_VALIDATOR,
    group_data,
    new_group_subentry,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import timedelta

    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

CONF_NAME = "name"

# Per step: the add form also takes the name (the subentry title and
# unique_id); reconfigure cannot change it, so it offers no name field.
GROUP_FIELDS = vol.Schema(
    {
        vol.Required(CONF_PRESENCE): TargetSelector(
            TargetSelectorConfig(entity={"domain": "binary_sensor"})
        ),
        **{
            vol.Optional(field): TargetSelector(
                TargetSelectorConfig(entity={"domain": [domain, "group"]})
            )
            for field, domain in ACTIVITY_DOMAINS.items()
        },
        vol.Required(CONF_DELAY): DurationSelector(
            DurationSelectorConfig(enable_day=True)
        ),
    }
)
FORM_SCHEMAS = {
    "user": vol.Schema(
        {vol.Required(CONF_NAME): GROUP_NAME_VALIDATOR, **GROUP_FIELDS.schema}
    ),
    "reconfigure": GROUP_FIELDS,
}


def _duration_dict(seconds: int) -> dict[str, int]:
    """Return the duration selector's dict for stored seconds (it accepts nothing else)."""
    return {
        "days": seconds // 86400,
        "hours": seconds % 86400 // 3600,
        "minutes": seconds % 3600 // 60,
        "seconds": seconds % 60,
    }


AREA_GROUPS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_AREAS): AreaSelector(AreaSelectorConfig(multiple=True)),
        vol.Optional(CONF_LIGHTS, default=True): BooleanSelector(),
        vol.Optional(CONF_SWITCHES, default=False): BooleanSelector(),
        vol.Required(
            CONF_DELAY,
            default={
                unit: value
                for unit, value in _duration_dict(DEFAULT_DELAY).items()
                if unit != "days" or value
            },
        ): DurationSelector(DurationSelectorConfig(enable_day=True)),
    }
)


def _validate(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Return the subentry ``data`` for submitted form values.

    The target selectors emit what the frontend sends (single values, not
    lists) and the duration selector a dict; the service validators
    normalise both, so the UI and ``set_group`` store identical shapes.
    Raises ``vol.Invalid`` with the offending field for an invalid target or delay.
    """
    validated = {}
    for field, check in FIELD_VALIDATORS.items():
        value = user_input.get(field)
        if field in ACTIVITY_DOMAINS and value is None:
            continue
        # A one-key schema, so the raised error's path names the field.
        validated[field] = vol.Schema({vol.Required(field): check})({field: value})[
            field
        ]
    return group_data(validated)


class OccupancyFusionConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the integration; groups live in subentries, not in options."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the single instance without asking for anything."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Occupancy Fusion", data={})
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,  # noqa: ARG004 -- HA calls this signature
    ) -> OptionsFlow:
        """Return the Configure flow that creates groups from areas."""
        return AreaGroupsOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls,
        config_entry: ConfigEntry,  # noqa: ARG003 -- HA calls this signature
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return subentries supported by this handler."""
        return {SUBENTRY_GROUP: GroupSubentryFlow}


class AreaGroupsOptionsFlow(OptionsFlow):
    """Create groups from selected areas without saving entry options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the entire submission before creating any subentries."""
        errors = {}
        if user_input is not None:
            if not user_input[CONF_AREAS]:
                errors[CONF_AREAS] = "no_areas"
            try:
                delay = FIELD_VALIDATORS[CONF_DELAY](user_input[CONF_DELAY])
            except vol.Invalid:
                errors[CONF_DELAY] = "invalid_delay"
            else:
                if not errors:
                    return self._create_groups(user_input, delay)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                AREA_GROUPS_SCHEMA, user_input
            )
            if errors
            else AREA_GROUPS_SCHEMA,
            errors=errors,
        )

    def _create_groups(
        self, user_input: dict[str, Any], delay: timedelta
    ) -> ConfigFlowResult:
        entry = self.config_entry
        registry = ar.async_get(self.hass)
        names = {
            sub.unique_id
            for sub in entry.subentries.values()
            if sub.subentry_type == SUBENTRY_GROUP
        }
        target_fields = [CONF_PRESENCE]
        if user_input[CONF_LIGHTS]:
            target_fields.append(CONF_ACTIVITY_LIGHTS)
        if user_input[CONF_SWITCHES]:
            target_fields.append(CONF_ACTIVITY_SWITCHES)

        created = []
        skipped = []
        for area_id in user_input[CONF_AREAS]:
            area = registry.async_get_area(area_id)
            try:
                name: str = GROUP_NAME_VALIDATOR(area.name) if area else ""
            except vol.Invalid:
                name = ""
            if not name:
                _LOGGER.warning("Skipping area %s: no usable area name", area_id)
                skipped.append(area_id)
                continue
            if name in names:
                _LOGGER.warning("Skipping group %s: name already exists", name)
                skipped.append(name)
                continue

            data = group_data(
                {
                    **{field: {ATTR_AREA_ID: [area_id]} for field in target_fields},
                    CONF_DELAY: delay,
                }
            )
            self.hass.config_entries.async_add_subentry(
                entry, new_group_subentry(name, data)
            )
            names.add(name)
            created.append(name)

        return self.async_abort(
            reason="groups_created",
            description_placeholders={
                "created": ", ".join(created) or "none",
                "skipped": ", ".join(skipped) or "none",
            },
        )


class GroupSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure one group (``group`` subentry).

    Subentry changes fire the integration's update listener, which owns
    the reload; nothing here schedules a second reload.
    """

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a group; a name that already exists aborts (``unique_id`` clash)."""
        if user_input is not None:
            try:
                data = _validate(user_input)
            except vol.Invalid as err:
                return self._form_with_error("user", err, user_input)
            name = user_input[CONF_NAME]
            return self.async_create_entry(title=name, data=data, unique_id=name)
        return self.async_show_form(step_id="user", data_schema=FORM_SCHEMAS["user"])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Reconfigure a group; its name is the storage key and stays fixed."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            try:
                data = _validate(user_input)
            except vol.Invalid as err:
                return self._form_with_error("reconfigure", err, user_input)
            return self.async_update_and_abort(self._get_entry(), subentry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                FORM_SCHEMAS["reconfigure"],
                {
                    **subentry.data,
                    CONF_DELAY: _duration_dict(subentry.data[CONF_DELAY]),
                },
            ),
        )

    def _form_with_error(
        self, step_id: str, err: vol.Invalid, user_input: dict[str, Any]
    ) -> SubentryFlowResult:
        """Re-show the step with the submitted values and the error on the failing field."""
        field = err.path[0]
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                FORM_SCHEMAS[step_id], user_input
            ),
            errors={
                field: "invalid_delay" if field == CONF_DELAY else "invalid_target"
            },
        )
