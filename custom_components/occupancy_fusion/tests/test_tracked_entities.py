"""Target filtering prevents feedback and keeps excluded group leaves excluded."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import CoreState

from custom_components.occupancy_fusion.const import CONF_ACTIVITY_LIGHTS, CONF_ACTIVITY_SWITCHES, CONF_PRESENCE
from custom_components.occupancy_fusion.runtime import LingeringGroup, tracked_entities


def test_presence_filter_keeps_only_binary_sensors(hass):
    """Mixed-domain targets cannot make lights count as presence."""
    entities = {"binary_sensor.m", "light.a", "switch.b"}
    assert tracked_entities(
        hass,
        entities,
        field=CONF_PRESENCE,
        selection={"entity_id": sorted(entities)},
        own_entity_id=None,
    ) == {"binary_sensor.m"}


def test_presence_filter_drops_own_sensor(hass):
    """Even explicit selection of the group's own sensor must not create feedback."""
    own = "binary_sensor.k_lingering_occupancy"
    assert tracked_entities(
        hass,
        {own, "binary_sensor.m"},
        field=CONF_PRESENCE,
        selection={"entity_id": [own, "binary_sensor.m"]},
        own_entity_id=own,
    ) == {"binary_sensor.m"}


def test_area_presence_keeps_only_presence_classes(hass):
    """Only presence-capable sensors in a mixed area can hold occupancy.

    Regression: an open door used to hold room occupancy indefinitely.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    """
    classes = {
        "binary_sensor.door": "door",
        "binary_sensor.window": "window",
        "binary_sensor.problem": "problem",
        "binary_sensor.motion": "motion",
        "binary_sensor.occupied": "occupancy",
        "binary_sensor.present": "presence",
        "binary_sensor.no_class": None,
    }
    registry = MagicMock()
    registry.async_get.side_effect = {
        eid: SimpleNamespace(device_class=None, original_device_class=device_class)
        for eid, device_class in classes.items()
    }.get
    hass.states.get.side_effect = {
        "binary_sensor.door": SimpleNamespace(state="on", attributes={"device_class": "door"}),
        "binary_sensor.no_class": SimpleNamespace(state="on", attributes={"device_class": "motion"}),
        "binary_sensor.state_only": SimpleNamespace(state="off", attributes={"device_class": "motion"}),
    }.get

    with patch("homeassistant.helpers.entity_registry.async_get", return_value=registry):
        assert tracked_entities(
            hass,
            set(classes) | {"binary_sensor.state_only", "binary_sensor.missing"},
            field=CONF_PRESENCE,
            selection={"area_id": ["kitchen"]},
            own_entity_id=None,
        ) == {"binary_sensor.motion", "binary_sensor.occupied", "binary_sensor.present", "binary_sensor.state_only"}


@pytest.mark.parametrize("explicit_id", ["binary_sensor.door", "binary_sensor.no_class"])
def test_explicit_presence_keeps_any_class_without_readding_exclusions(hass, explicit_id):
    """In a mixed target, an explicit choice wins over class filtering but not over exclusions."""
    entries = {
        "binary_sensor.door": SimpleNamespace(device_class=None, original_device_class="door"),
        "binary_sensor.no_class": SimpleNamespace(device_class=None, original_device_class=None),
    }
    registry = MagicMock()
    registry.async_get.side_effect = entries.get
    excluded_id = "binary_sensor.excluded"

    with patch("homeassistant.helpers.entity_registry.async_get", return_value=registry):
        assert tracked_entities(
            hass,
            set(entries),
            field=CONF_PRESENCE,
            selection={
                "area_id": ["kitchen"],
                "entity_id": [explicit_id, excluded_id],
                "exclude": {"entity_id": [excluded_id]},
            },
            own_entity_id=None,
        ) == {explicit_id}


def test_indirect_presence_uses_registry_override(hass):
    """An override can make a door count as presence or make motion stop counting."""
    registry = MagicMock()
    registry.async_get.side_effect = {
        "binary_sensor.door": SimpleNamespace(device_class="occupancy", original_device_class="door"),
        "binary_sensor.motion": SimpleNamespace(device_class="problem", original_device_class="motion"),
    }.get

    with patch("homeassistant.helpers.entity_registry.async_get", return_value=registry):
        assert tracked_entities(
            hass,
            {"binary_sensor.door", "binary_sensor.motion"},
            field=CONF_PRESENCE,
            selection={"area_id": ["kitchen"]},
            own_entity_id=None,
        ) == {"binary_sensor.door"}


def test_activity_filter_expands_group_to_leaves(hass):
    """Track leaves for activity while retaining the group for membership changes."""
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes={"entity_id": ["light.a", "light.b"]} if eid == "light.all" else {}
    )
    with patch("custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids", return_value=set()):
        assert tracked_entities(hass, {"light.all"}, field=CONF_ACTIVITY_LIGHTS, selection={}, own_entity_id=None) == {
            "light.all",
            "light.a",
            "light.b",
        }


def test_activity_exclude_applies_after_expansion(hass):
    """Expanding an included group must never reintroduce excluded leaves."""
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes={"entity_id": ["light.a", "light.b"]} if eid == "light.all" else {}
    )
    with patch(
        "custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids", return_value={"light.b"}
    ):
        assert tracked_entities(
            hass,
            {"light.all"},
            field=CONF_ACTIVITY_LIGHTS,
            selection={"entity_id": ["light.all"], "exclude": {"entity_id": ["light.b"]}},
            own_entity_id=None,
        ) == {"light.all", "light.a"}


# What HA resolves an ``area_id: kitchen`` target to: one entity per domain.
AREA_ENTITIES = {
    "light.kitchen_ceiling": {},
    "light.kitchen_coffee_machine": {"entity_id": ["switch.kitchen_coffee"]},
    "switch.kitchen_coffee": {},
    "binary_sensor.kitchen_motion": {},
    "sensor.kitchen_temperature": {},
    "button.kitchen_restart": {},
    "binary_sensor.kitchen_lingering_occupancy": {},
}


def _area_hass(hass):
    hass.states.get.side_effect = lambda eid: SimpleNamespace(attributes=AREA_ENTITIES.get(eid, {}))


def test_lights_tracker_keeps_only_lights_of_the_area(hass):
    """An area-resolved lights target tracks lights only, plus same-domain groups for membership.

    Validates: the runtime domain filter is the real guarantee (the selector
    only limits the picker), so a motion sensor, a temperature sensor or a
    button in the area can never count as activity.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    Assertion: only ``light.*`` entities, with the own sensor removed and the
    mixed-domain light group kept while its non-light leaf is dropped.
    """
    _area_hass(hass)
    own = "binary_sensor.kitchen_lingering_occupancy"

    assert tracked_entities(hass, set(AREA_ENTITIES), field=CONF_ACTIVITY_LIGHTS, selection={}, own_entity_id=own) == {
        "light.kitchen_ceiling",
        "light.kitchen_coffee_machine",
    }


def test_switches_tracker_keeps_only_switches_of_the_area(hass):
    """An area-resolved switches target tracks switches only.

    Validates: same guarantee for the switches field; the light group that
    lists the switch is expanded and its switch leaf is tracked, so turning
    the switch on counts even when reached through a group.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    Assertion: only ``switch.kitchen_coffee``.
    """
    _area_hass(hass)

    assert tracked_entities(
        hass,
        set(AREA_ENTITIES) - {"switch.kitchen_coffee"},
        field=CONF_ACTIVITY_SWITCHES,
        selection={},
        own_entity_id=None,
    ) == {"switch.kitchen_coffee"}


async def test_empty_targets_get_first_run_seed(hass, monkeypatch):
    """A group with empty targets still loads and receives the unconditional first-run delay."""
    now = datetime(2026, 12, 17, tzinfo=UTC)
    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: now)
    hass.state = CoreState.not_running
    group = LingeringGroup(hass, name="Empty", presence={"entity_id": []}, activity={}, delay=timedelta(seconds=60))
    notifications = []
    group.add_listener(lambda: notifications.append((group.state.presence_on, group.state.deadline)))
    await group.async_start("binary_sensor.empty_lingering_occupancy", None)

    assert group.state.deadline == now + timedelta(seconds=60)
    assert group.state.presence_on is False
    assert notifications[-1] == (False, now + timedelta(seconds=60))
    await group.async_stop()
