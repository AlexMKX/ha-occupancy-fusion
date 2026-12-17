"""Unit tests for the group subentry flow steps.

Scope: ``GroupSubentryFlow.async_step_user`` and ``async_step_reconfigure``
in ``custom_components/occupancy_fusion/config_flow.py``, driven as plain coroutines
with a ``MagicMock`` hass. The flow manager plumbing (HTTP, frontend
serialisation, duplicate-name abort by HA) is e2e-only.

Not covered here: registration of the subentry type, the parent config flow.

Conventions: form input mirrors what the frontend submits (single target
ids, duration as a dict); stored subentry ``data`` is the shape
``services.group_data`` produces.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 AUTOQA_LINT=0 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_group_subentry_flow.py \
    ./ha-test-kit/run_unit.sh
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigSubentry
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import DurationSelector, DurationSelectorConfig

from custom_components.occupancy_fusion.config_flow import FORM_SCHEMAS, GroupSubentryFlow, OccupancyFusionConfigFlow

STORED = {"presence": {"entity_id": ["binary_sensor.a"]}, "activity": {"area_id": ["kitchen"]}, "delay": 600}
FORM_INPUT: dict[str, Any] = {
    "name": "f1-entry",
    "presence": {"entity_id": "binary_sensor.a"},
    "activity": {"area_id": "kitchen"},
    "delay": {"minutes": 10},
}


@pytest.mark.parametrize("name", ["", " ", "\t\n"])
def test_add_form_rejects_blank_name(name) -> None:
    """The UI must not store a blank group title/unique id."""
    with pytest.raises(vol.Invalid):
        FORM_SCHEMAS["user"]({**FORM_INPUT, "name": name})


async def test_add_form_trims_name_before_creating_subentry() -> None:
    """The UI schema must normalise names like the service schema."""
    submitted = FORM_SCHEMAS["user"]({**FORM_INPUT, "name": " kitchen "})
    result = await _flow(SOURCE_USER).async_step_user(submitted)
    assert result["title"] == "kitchen"
    assert result["unique_id"] == "kitchen"


def _flow(source: str, subentry: ConfigSubentry | None = None) -> GroupSubentryFlow:
    """Return a flow wired the way the flow manager wires it."""
    hass = MagicMock()
    entry = MagicMock()
    entry.subentries = {"sub1": subentry} if subentry else {}
    entry.entry_id = "entry1"
    hass.config_entries.async_get_known_entry.return_value = entry
    flow = GroupSubentryFlow()
    flow.hass = hass
    flow.flow_id = "flow1"
    flow.handler = ("entry1", "group")
    flow.context = {"source": source, "subentry_id": "sub1"} if source == SOURCE_RECONFIGURE else {"source": source}
    return flow


async def test_user_step_creates_subentry_in_storage_shape() -> None:
    """Submitted form values become the subentry data the services also store.

    Validates: the UI and ``set_group`` must be interchangeable, so the
    flow stores ``delay`` as whole seconds and targets as lists, with the
    name as title and unique_id.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: CREATE_ENTRY with ``data == STORED``, title and unique_id ``f1-entry``.
    """
    result = await _flow(SOURCE_USER).async_step_user(FORM_INPUT)

    assert result["type"] == "create_entry"
    assert result["data"] == STORED
    assert result["title"] == "f1-entry"
    assert result["unique_id"] == "f1-entry"


async def test_user_step_empty_target_shows_field_error() -> None:
    """An empty presence target re-shows the form with an error, not a crash.

    Validates: the target selector accepts ``{}`` while the user is typing,
    so the step itself must catch the storage validator's rejection and point
    at the field; an unhandled ``vol.Invalid`` is a server error in the UI.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: FORM result for step ``user`` with ``errors == {"presence": "invalid_target"}``
    and the submitted values kept as suggestions.
    """
    result = await _flow(SOURCE_USER).async_step_user({**FORM_INPUT, "presence": {}})

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {"presence": "invalid_target"}
    suggested = {key.schema: (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert suggested["name"] == "f1-entry"
    assert suggested["delay"] == {"minutes": 10}


async def test_user_step_negative_delay_errors_on_delay_field() -> None:
    """A negative duration is reported on the delay field, not as a target error.

    Validates: the error key is derived from the failing field's path, so a
    duration failure must not be labelled ``invalid_target``.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: FORM result with ``errors == {"delay": "invalid_delay"}``.
    """
    result = await _flow(SOURCE_USER).async_step_user({**FORM_INPUT, "delay": {"days": -1}})

    assert result["type"] == "form"
    assert result["errors"] == {"delay": "invalid_delay"}


async def test_user_step_form_has_no_suggested_name() -> None:
    """The add form shows no pre-filled name.

    Validates: only the reconfigure step carries suggested values; the add
    form must start empty.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: no marker in the ``user`` form carries a suggested value.
    """
    result = await _flow(SOURCE_USER).async_step_user(None)

    assert result["type"] == "form"
    assert all("suggested_value" not in (key.description or {}) for key in result["data_schema"].schema)


async def test_reconfigure_prefills_duration_as_dict_and_hides_name() -> None:
    """Reconfigure pre-fills a duration dict and offers no editable name.

    Validates: the duration selector only accepts a dict, so the stored
    int seconds must be suggested as ``{days, hours, minutes, seconds}``;
    the name is the storage key and must not be on the form at all.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: suggested ``delay == {"days": 0, "hours": 0, "minutes": 10, "seconds": 0}``
    re-validates through ``DurationSelector``; no ``name`` marker.
    """
    subentry = ConfigSubentry(data=STORED, subentry_type="group", title="f1-entry", unique_id="f1-entry")
    result = await _flow(SOURCE_RECONFIGURE, subentry).async_step_reconfigure(None)

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    suggested = {key.schema: (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    assert "name" not in suggested
    assert suggested["delay"] == {"days": 0, "hours": 0, "minutes": 10, "seconds": 0}
    assert (
        int(
            cv.positive_time_period(
                DurationSelector(DurationSelectorConfig(enable_day=True))(suggested["delay"])
            ).total_seconds()
        )
        == 600
    )


async def test_reconfigure_untouched_submit_succeeds() -> None:
    """Submitting the pre-filled form unchanged writes the same data and aborts.

    Validates: the frontend echoes suggested values back as-is, so the
    pre-fill (duration dict, target lists) must pass the step's validation;
    reloads are owned by the integration's update listener alone, so the step
    finishes with ``async_update_and_abort``.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: ``async_update_subentry`` called once with ``data == STORED`` and
    the result is ABORT ``reconfigure_successful``; ``async_schedule_reload`` never called.
    """
    flow = _flow(
        SOURCE_RECONFIGURE, ConfigSubentry(data=STORED, subentry_type="group", title="f1-entry", unique_id="f1-entry")
    )
    form = await flow.async_step_reconfigure(None)
    suggested = {
        key.schema: key.description["suggested_value"] for key in form["data_schema"].schema
    }  # every marker is pre-filled

    result = await flow.async_step_reconfigure(suggested)

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    flow.hass.config_entries.async_update_subentry.assert_called_once()
    assert flow.hass.config_entries.async_update_subentry.call_args.kwargs["data"] == STORED
    flow.hass.config_entries.async_schedule_reload.assert_not_called()


async def test_reconfigure_empty_target_shows_field_error() -> None:
    """An empty activity target in reconfigure re-shows the form with an error.

    Validates: same contract as the add step; the submitted values survive
    so the user fixes one field instead of retyping the form.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: FORM result with ``errors == {"activity": "invalid_target"}``; no update.
    """
    subentry = ConfigSubentry(data=STORED, subentry_type="group", title="f1-entry", unique_id="f1-entry")
    flow = _flow(SOURCE_RECONFIGURE, subentry)

    result = await flow.async_step_reconfigure({**FORM_INPUT, "activity": {}})

    assert result["type"] == "form"
    assert result["errors"] == {"activity": "invalid_target"}
    flow.hass.config_entries.async_update_subentry.assert_not_called()


def test_reconfigure_step_is_offered_to_the_ui() -> None:
    """HA derives the UI reconfigure button from the handler's attributes.

    Validates: ``ConfigEntry.supported_subentry_types`` checks
    ``hasattr(handler, "async_step_reconfigure")``; a typo in the step name
    silently hides the button, and a missing entry in
    ``async_get_supported_subentry_types`` hides the subentry type itself.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow / OccupancyFusionConfigFlow
    Assertion: the step exists and the ``group`` type maps to it.
    """
    assert hasattr(GroupSubentryFlow, "async_step_reconfigure")
    assert OccupancyFusionConfigFlow.async_get_supported_subentry_types(MagicMock()) == {"group": GroupSubentryFlow}
