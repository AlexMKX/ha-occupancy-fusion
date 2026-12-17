"""Config flow for Occupancy Fusion integration: one entry, groups as subentries."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    DurationSelector,
    DurationSelectorConfig,
    TargetSelector,
    TargetSelectorConfig,
)

from .const import ACTIVITY_DOMAINS, CONF_DELAY, CONF_PRESENCE, DOMAIN, SUBENTRY_GROUP
from .services import FIELD_VALIDATORS, GROUP_NAME_VALIDATOR, group_data

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry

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
    """Handle the config flow: no options, everything lives in subentries."""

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

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls,
        config_entry: ConfigEntry,  # noqa: ARG003 -- HA calls this signature
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return subentries supported by this handler."""
        return {SUBENTRY_GROUP: GroupSubentryFlow}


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
