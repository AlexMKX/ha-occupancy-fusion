"""Unit tests for the Configure flow with a fake registry and config entry.

The flow and its form schema are real; tests inspect writes at the Home
Assistant config-entry boundary. REST entry points and reload are covered in
``test_integration_e2e.py``. Run via ``ha-test-kit/run_unit.sh``.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import probatio as vol
import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import area_registry as ar

from custom_components.occupancy_fusion import services
from custom_components.occupancy_fusion.config_flow import OccupancyFusionConfigFlow

if TYPE_CHECKING:
    from custom_components.occupancy_fusion.config_flow import AreaGroupsOptionsFlow

FORM_INPUT = {
    "areas": ["kitchen", "bed"],
    "lights": True,
    "switches": False,
    "delay": {"minutes": 5},
}
KITCHEN_PRESENCE_ONLY = {"presence": {"area_id": ["kitchen"]}, "delay": 300}


@pytest.fixture
def areas(monkeypatch: pytest.MonkeyPatch) -> dict[str, ar.AreaEntry]:
    """Provide two registry entries whose names differ from their IDs."""
    entries = {
        area_id: ar.AreaEntry(
            id=area_id,
            name=name,
            aliases=set(),
            floor_id=None,
            humidity_entity_id=None,
            icon=None,
            picture=None,
            temperature_entity_id=None,
        )
        for area_id, name in [("kitchen", "Кухня"), ("bed", "Спальня")]
    }
    registry = MagicMock(spec=ar.AreaRegistry)
    registry.async_get_area.side_effect = entries.get
    monkeypatch.setattr(ar, "async_get", lambda _hass: registry)
    return entries


def _flow(subentry: ConfigSubentry | None = None) -> AreaGroupsOptionsFlow:
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.subentries = {subentry.subentry_id: subentry} if subentry else {}
    flow = cast(
        "AreaGroupsOptionsFlow", OccupancyFusionConfigFlow.async_get_options_flow(entry)
    )
    hass = MagicMock()
    hass.config_entries.async_get_known_entry.return_value = entry
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.flow_id = "flow1"
    flow.context = {}
    return flow


def _manager(flow: AreaGroupsOptionsFlow) -> MagicMock:
    return cast("MagicMock", flow.hass.config_entries)


def _added(flow: AreaGroupsOptionsFlow) -> list[ConfigSubentry]:
    return [
        args[1] for args, _kwargs in _manager(flow).async_add_subentry.call_args_list
    ]


async def test_form_defaults() -> None:
    """The Configure form accepts multiple area IDs and defaults to light activity.

    Validates: the picker and defaults submitted from the unedited form.
    Code: config_flow.py::AreaGroupsOptionsFlow.async_step_init
    Assertion: only area IDs are needed to get lights on, switches off and 5 minutes.
    """
    result = await _flow().async_step_init(None)

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    schema = result["data_schema"]
    assert isinstance(schema, vol.Schema)
    with pytest.raises(vol.Invalid):
        schema({})
    assert schema({"areas": ["kitchen", "bed"]}) == {
        **FORM_INPUT,
        "delay": {"hours": 0, "minutes": 5, "seconds": 0},
    }


@pytest.mark.usefixtures("areas")
async def test_creates_one_group_per_area() -> None:
    """Each area becomes one group targeting that area, in submitted order.

    Validates: localized names survive unchanged and the summary reports both.
    Code: config_flow.py::AreaGroupsOptionsFlow.async_step_init
    Assertion: exact group data, with the name as unique ID and no options stored.
    """
    flow = _flow()
    result = await flow.async_step_init(FORM_INPUT)

    added = _added(flow)
    assert [sub.title for sub in added] == ["Кухня", "Спальня"]
    assert [sub.unique_id for sub in added] == ["Кухня", "Спальня"]
    assert [sub.data for sub in added] == [
        {
            "presence": {"area_id": ["kitchen"]},
            "activity_lights": {"area_id": ["kitchen"]},
            "delay": 300,
        },
        {
            "presence": {"area_id": ["bed"]},
            "activity_lights": {"area_id": ["bed"]},
            "delay": 300,
        },
    ]
    assert result["type"] == "abort"
    assert result["reason"] == "groups_created"
    assert result["description_placeholders"] == {
        "created": "Кухня, Спальня",
        "skipped": "none",
    }
    assert all(
        call.args[0] is flow.config_entry
        for call in _manager(flow).async_add_subentry.call_args_list
    )
    _manager(flow).async_reload.assert_not_called()
    _manager(flow).async_schedule_reload.assert_not_called()


@pytest.mark.usefixtures("areas")
async def test_switches_flag_adds_switch_activity() -> None:
    """Enabling switches can track switch activity without tracking lights.

    Validates: the two activity toggles are independent.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: switches target the area; no light activity is stored.
    """
    flow = _flow()
    await flow.async_step_init(
        {**FORM_INPUT, "areas": ["kitchen"], "lights": False, "switches": True}
    )

    assert [sub.data for sub in _added(flow)] == [
        {**KITCHEN_PRESENCE_ONLY, "activity_switches": {"area_id": ["kitchen"]}}
    ]


@pytest.mark.usefixtures("areas")
async def test_both_flags_off_creates_presence_only() -> None:
    """Disabling both types of activity still creates a working presence group.

    Validates: neither optional target is written as an empty placeholder.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: only presence and delay are stored.
    """
    flow = _flow()
    await flow.async_step_init({**FORM_INPUT, "areas": ["kitchen"], "lights": False})

    assert [sub.data for sub in _added(flow)] == [KITCHEN_PRESENCE_ONLY]


async def test_existing_name_is_skipped_with_warning(
    areas: dict[str, ar.AreaEntry], caplog: pytest.LogCaptureFixture
) -> None:
    """A mixed batch adds the new group without touching the same-name group.

    Validates: a padded area name still conflicts with the normalized group name.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: the collision is warned and reported, with no update or replacement.
    """
    areas["kitchen"] = replace(areas["kitchen"], name=" Кухня ")
    original = MappingProxyType(
        {"presence": {"entity_id": ["binary_sensor.a"]}, "delay": 42}
    )
    existing = ConfigSubentry(
        data=original, subentry_type="group", title="Кухня", unique_id="Кухня"
    )
    flow = _flow(existing)

    result = await flow.async_step_init(FORM_INPUT)

    assert [sub.title for sub in _added(flow)] == ["Спальня"]
    assert result["description_placeholders"] == {
        "created": "Спальня",
        "skipped": "Кухня",
    }
    assert any(
        level == logging.WARNING and "Кухня" in msg
        for _, level, msg in caplog.record_tuples
    )
    _manager(flow).async_update_subentry.assert_not_called()
    _manager(flow).async_remove_subentry.assert_not_called()
    assert flow.config_entry.subentries[existing.subentry_id].data is original


@pytest.mark.parametrize("area_name", [None, " \t"], ids=["deleted", "blank_name"])
async def test_missing_area_is_skipped(
    areas: dict[str, ar.AreaEntry],
    caplog: pytest.LogCaptureFixture,
    area_name: str | None,
) -> None:
    """An area without a usable name does not stop the rest of the batch.

    Validates: missing or blank registry names cannot create groups.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: the vanished ID is reported and only the surviving group is written.
    """
    if area_name is None:
        del areas["kitchen"]
    else:
        areas["kitchen"] = replace(areas["kitchen"], name=area_name)
    flow = _flow()

    result = await flow.async_step_init(FORM_INPUT)

    assert [sub.title for sub in _added(flow)] == ["Спальня"]
    assert result["description_placeholders"] == {
        "created": "Спальня",
        "skipped": "kitchen",
    }
    assert any(
        level == logging.WARNING and "kitchen" in msg
        for _, level, msg in caplog.record_tuples
    )


@pytest.mark.usefixtures("areas")
async def test_all_areas_missing_reports_no_groups_created() -> None:
    """A stale selection lists every missing ID and reports no new groups.

    Validates: a batch can complete without writing any groups.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: the summary renders an empty created list as ``none``.
    """
    flow = _flow()
    result = await flow.async_step_init({**FORM_INPUT, "areas": ["gone", "also_gone"]})

    assert result["type"] == "abort"
    assert result["reason"] == "groups_created"
    assert result["description_placeholders"] == {
        "created": "none",
        "skipped": "gone, also_gone",
    }
    _manager(flow).async_add_subentry.assert_not_called()


async def test_name_is_stripped(areas: dict[str, ar.AreaEntry]) -> None:
    """An area's group name follows the same trimming as the set_group action.

    Validates: padding is removed from both the title and the uniqueness key.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: the saved and reported name is the stripped registry name.
    """
    areas["kitchen"] = replace(areas["kitchen"], name="  Кухня\t")
    flow = _flow()

    result = await flow.async_step_init({**FORM_INPUT, "areas": ["kitchen"]})

    (subentry,) = _added(flow)
    assert subentry.title == subentry.unique_id == "Кухня"
    assert result["description_placeholders"] == {"created": "Кухня", "skipped": "none"}


@pytest.mark.usefixtures("areas")
async def test_repeated_area_is_not_created_twice() -> None:
    """Repeated area IDs do not reach HA's duplicate-subentry exception.

    Validates: names created earlier in the submission already count as taken.
    Code: config_flow.py::AreaGroupsOptionsFlow
    Assertion: the first occurrence is created, subsequent occurrences skipped.
    """
    flow = _flow()
    result = await flow.async_step_init({**FORM_INPUT, "areas": ["kitchen", "kitchen"]})

    assert [sub.title for sub in _added(flow)] == ["Кухня"]
    assert result["description_placeholders"] == {
        "created": "Кухня",
        "skipped": "Кухня",
    }


@pytest.mark.usefixtures("areas")
@pytest.mark.parametrize("delay", [{"seconds": 0}, {"seconds": 1.5}])
async def test_invalid_delay_creates_nothing(delay: dict[str, float]) -> None:
    """A zero or fractional delay must be corrected before creating any groups.

    Validates: batch validation uses the set_group delay rules before writing.
    Code: config_flow.py::AreaGroupsOptionsFlow.async_step_init
    Assertion: field error and no subentry writes.
    """
    flow = _flow()
    result = await flow.async_step_init({**FORM_INPUT, "delay": delay})

    assert result["type"] == "form"
    assert result["errors"] == {"delay": "invalid_delay"}
    _manager(flow).async_add_subentry.assert_not_called()


async def test_empty_areas_creates_nothing() -> None:
    """An explicitly empty selection stays on the form instead of reporting success.

    Validates: the multiple area selector alone allows an empty list.
    Code: config_flow.py::AreaGroupsOptionsFlow.async_step_init
    Assertion: a selection error and no subentry writes.
    """
    flow = _flow()
    result = await flow.async_step_init({**FORM_INPUT, "areas": []})

    assert result["type"] == "form"
    assert result["errors"] == {"areas": "no_areas"}
    _manager(flow).async_add_subentry.assert_not_called()


def test_set_group_uses_shared_subentry_builder() -> None:
    """The shared builder assigns the group type, title, unique ID and data.

    Validates: set_group and Configure write records that runtime loads identically.
    Code: services.py::new_group_subentry
    Assertion: the title and unique ID agree without changing the normalized data.
    """
    data: dict[str, Any] = KITCHEN_PRESENCE_ONLY
    subentry = services.new_group_subentry("x", data)

    assert subentry.subentry_type == "group"
    assert subentry.title == subentry.unique_id == "x"
    assert subentry.data == data
