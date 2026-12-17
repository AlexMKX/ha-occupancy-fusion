"""Unit tests for the group subentry flow steps.

Scope: ``GroupSubentryFlow.async_step_user`` and ``async_step_reconfigure``
in ``custom_components/occupancy_fusion/config_flow.py``, driven as plain coroutines
with a ``MagicMock`` hass. The flow manager plumbing (HTTP, frontend
serialisation, duplicate-name abort by HA) is e2e-only.

Not covered here: registration of the subentry type, the parent config flow.

Conventions: form input mirrors what the frontend submits (single target
ids, duration as a dict); stored subentry ``data`` is the shape
``services.group_data`` produces. Both activity fields are optional: an
empty or absent value is stored as absent.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 AUTOQA_LINT=0 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_group_subentry_flow.py \
    ./ha-test-kit/run_unit.sh
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import probatio as vol
import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigSubentry
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import DurationSelector, DurationSelectorConfig

from custom_components.occupancy_fusion.config_flow import (
    FORM_SCHEMAS,
    GroupSubentryFlow,
    OccupancyFusionConfigFlow,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

STORED: dict[str, Any] = {
    "presence": {"entity_id": ["binary_sensor.a"]},
    "activity_lights": {"area_id": ["kitchen"]},
    "activity_switches": {"entity_id": ["switch.c"]},
    "delay": 600,
}
FORM_INPUT: dict[str, Any] = {
    "name": "f1-entry",
    "presence": {"entity_id": "binary_sensor.a"},
    "activity_lights": {"area_id": "kitchen"},
    "activity_switches": {"entity_id": "switch.c"},
    "delay": {"minutes": 10},
}
ACTIVITY_FIELDS = ("activity_lights", "activity_switches")


@pytest.mark.parametrize("name", ["", " ", "\t\n"])
def test_add_form_rejects_blank_name(name: str) -> None:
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
    flow.context = (
        {"source": source, "subentry_id": "sub1"}
        if source == SOURCE_RECONFIGURE
        else {"source": source}
    )
    return flow


def _suggested(form: Mapping[str, Any]) -> dict[str, Any]:
    """Return the suggested values of a FORM result's schema, keyed by field name."""
    schema = form["data_schema"]
    assert isinstance(schema, vol.Schema)
    return {
        key.schema: (key.description or {}).get("suggested_value")
        for key in schema.schema
    }


@pytest.mark.parametrize(
    ("field", "domain"), [("activity_lights", "light"), ("activity_switches", "switch")]
)
def test_activity_selectors_are_domain_filtered(field: str, domain: str) -> None:
    """Each activity field's picker offers its domain and old-style groups on both forms.

    Validates: the selector is what limits the frontend picker to lights or
    switches; a missing filter would offer every entity in a picked area.
    Code: custom_components/occupancy_fusion/config_flow.py::GROUP_FIELDS
    Assertion: HA serialises an optional target selector scoped to this domain and ``group``.
    """
    for step in FORM_SCHEMAS.values():
        marker, selector = next(
            (key, selector)
            for key, selector in step.schema.items()
            if key.schema == field
        )
        assert isinstance(marker, vol.Optional)
        assert selector.serialize() == {
            "selector": {"target": {"entity": [{"domain": [domain, "group"]}]}}
        }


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


@pytest.mark.parametrize("field", ACTIVITY_FIELDS)
@pytest.mark.parametrize(
    "empty", [{}, {"entity_id": []}, None], ids=["empty", "empty_ids", "absent"]
)
async def test_user_step_empty_activity_stored_as_absent(
    field: str, empty: dict[str, Any] | None
) -> None:
    """An empty or absent activity field is stored as absent, not as ``{}``.

    Validates: the target selector emits ``{}`` for a field the owner left
    blank; storing it would create a tracker with no target (and fail the
    service schema on a later reconfigure). A presence-only group must be
    creatable from the UI.
    Code: custom_components/occupancy_fusion/config_flow.py::_validate
    Assertion: CREATE_ENTRY whose ``data`` lacks the field and keeps the rest.
    """
    user_input = {key: value for key, value in FORM_INPUT.items() if key != field}
    result = await _flow(SOURCE_USER).async_step_user(
        {**user_input, field: empty} if empty is not None else user_input
    )

    assert result["type"] == "create_entry"
    assert set(result["data"]) == {
        "presence",
        "delay",
        *(other for other in ACTIVITY_FIELDS if other != field),
    }


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("activity_lights", "activity_switches"),
        ("activity_switches", "activity_lights"),
    ],
)
async def test_user_step_exclude_only_activity_shows_field_error(
    field: str, other: str
) -> None:
    """An exclude-only activity target re-shows the form with the error on that field.

    Validates: the target selector accepts a lone ``exclude`` block while the
    user is typing; the step must reject it (nothing to exclude from) and
    point at the right field instead of crashing with a server error.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: FORM result with ``errors == {field: "invalid_target"}`` and the
    other activity field kept as a suggestion.
    """
    result = await _flow(SOURCE_USER).async_step_user(
        {**FORM_INPUT, field: {"exclude": {"entity_id": "light.a"}}}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {field: "invalid_target"}
    assert _suggested(result)[other] == FORM_INPUT[other]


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
    suggested = _suggested(result)
    assert suggested["name"] == "f1-entry"
    assert suggested["delay"] == {"minutes": 10}


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("presence", {"entity_id": []}, "invalid_target"),
        ("activity_lights", {"entity_id": "switch.invalid"}, "invalid_target"),
        ("delay", {"seconds": 0.5}, "invalid_delay"),
    ],
)
async def test_user_step_rejects_same_semantic_errors_as_service(
    field: str, value: object, error: str
) -> None:
    """The UI must not store inputs the set_group service rejects."""
    result = await _flow(SOURCE_USER).async_step_user({**FORM_INPUT, field: value})
    assert result["type"] == "form"
    assert result["errors"] == {field: error}


async def test_user_step_negative_delay_errors_on_delay_field() -> None:
    """A negative duration is reported on the delay field, not as a target error.

    Validates: the error key is derived from the failing field's path, so a
    duration failure must not be labelled ``invalid_target``.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
    Assertion: FORM result with ``errors == {"delay": "invalid_delay"}``.
    """
    result = await _flow(SOURCE_USER).async_step_user(
        {**FORM_INPUT, "delay": {"days": -1}}
    )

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
    assert all(value is None for value in _suggested(result).values())


async def test_reconfigure_prefills_duration_as_dict_and_hides_name() -> None:
    """Reconfigure pre-fills a duration dict and offers no editable name.

    Validates: the duration selector only accepts a dict, so the stored
    int seconds must be suggested as ``{days, hours, minutes, seconds}``;
    the name is the storage key and must not be on the form at all.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: suggested ``delay == {"days": 0, "hours": 0, "minutes": 10, "seconds": 0}``
    re-validates through ``DurationSelector``; no ``name`` marker.
    """
    subentry = ConfigSubentry(
        data=MappingProxyType(STORED),
        subentry_type="group",
        title="f1-entry",
        unique_id="f1-entry",
    )
    result = await _flow(SOURCE_RECONFIGURE, subentry).async_step_reconfigure(None)

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    suggested = _suggested(result)
    assert "name" not in suggested
    assert suggested["delay"] == {"days": 0, "hours": 0, "minutes": 10, "seconds": 0}
    assert (
        int(
            cv.positive_time_period(
                DurationSelector(DurationSelectorConfig(enable_day=True))(
                    suggested["delay"]
                )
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
        SOURCE_RECONFIGURE,
        ConfigSubentry(
            data=MappingProxyType(STORED),
            subentry_type="group",
            title="f1-entry",
            unique_id="f1-entry",
        ),
    )
    form = await flow.async_step_reconfigure(None)
    suggested = _suggested(form)

    result = await flow.async_step_reconfigure(suggested)

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    update_subentry = cast("MagicMock", flow.hass).config_entries.async_update_subentry
    update_subentry.assert_called_once()
    assert update_subentry.call_args.kwargs["data"] == STORED
    cast(
        "MagicMock", flow.hass
    ).config_entries.async_schedule_reload.assert_not_called()


async def test_reconfigure_presence_only_group_keeps_activity_absent() -> None:
    """Reconfiguring a presence-only group neither suggests nor stores empty activity targets.

    Validates: an absent activity field must stay absent through a
    reconfigure round trip, otherwise the untouched submit would send ``{}``
    back and fail validation (or store a tracker with no target).
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: no activity marker has a suggested value; submitting the
    suggestions unchanged stores the identical data.
    """
    stored = {"presence": {"entity_id": ["binary_sensor.a"]}, "delay": 600}
    flow = _flow(
        SOURCE_RECONFIGURE,
        ConfigSubentry(
            data=MappingProxyType(stored),
            subentry_type="group",
            title="presence_only",
            unique_id="p",
        ),
    )
    form = await flow.async_step_reconfigure(None)
    suggested = _suggested(form)

    assert all(suggested[field] is None for field in ACTIVITY_FIELDS)
    result = await flow.async_step_reconfigure(
        {key: value for key, value in suggested.items() if value is not None}
    )

    assert result["reason"] == "reconfigure_successful"
    assert (
        cast(
            "MagicMock", flow.hass
        ).config_entries.async_update_subentry.call_args.kwargs["data"]
        == stored
    )


async def test_reconfigure_clearing_activity_removes_both_targets() -> None:
    """Clearing both configured activity targets changes the group to presence-only."""
    flow = _flow(
        SOURCE_RECONFIGURE,
        ConfigSubentry(
            data=MappingProxyType(STORED),
            subentry_type="group",
            title="f1-entry",
            unique_id="f1-entry",
        ),
    )
    result = await flow.async_step_reconfigure(
        {**FORM_INPUT, **{field: {} for field in ACTIVITY_FIELDS}}
    )

    assert result["reason"] == "reconfigure_successful"
    assert cast(
        "MagicMock", flow.hass
    ).config_entries.async_update_subentry.call_args.kwargs["data"] == {
        "presence": STORED["presence"],
        "delay": STORED["delay"],
    }


@pytest.mark.parametrize("field", ACTIVITY_FIELDS)
async def test_reconfigure_exclude_only_activity_shows_field_error(field: str) -> None:
    """An exclude-only activity target in reconfigure re-shows the form with an error.

    Validates: same contract as the add step; the submitted values survive
    so the user fixes one field instead of retyping the form. Presence stays
    required, so only the activity fields may be cleared here.
    Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
    Assertion: FORM result with ``errors == {field: "invalid_target"}``; no update.
    """
    subentry = ConfigSubentry(
        data=MappingProxyType(STORED),
        subentry_type="group",
        title="f1-entry",
        unique_id="f1-entry",
    )
    flow = _flow(SOURCE_RECONFIGURE, subentry)

    result = await flow.async_step_reconfigure(
        {**FORM_INPUT, field: {"exclude": {"entity_id": "light.a"}}}
    )

    assert result["type"] == "form"
    assert result["errors"] == {field: "invalid_target"}
    cast(
        "MagicMock", flow.hass
    ).config_entries.async_update_subentry.assert_not_called()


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
    assert OccupancyFusionConfigFlow.async_get_supported_subentry_types(
        MagicMock()
    ) == {"group": GroupSubentryFlow}
