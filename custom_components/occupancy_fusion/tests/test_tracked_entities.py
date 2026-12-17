"""Target filtering prevents feedback and keeps excluded group leaves excluded."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import CoreState

from custom_components.occupancy_fusion.const import (
    CONF_ACTIVITY_LIGHTS,
    CONF_ACTIVITY_SWITCHES,
    CONF_PRESENCE,
)
from custom_components.occupancy_fusion.runtime import LingeringGroup, tracked_entities


def test_presence_filter_keeps_only_binary_sensors(hass: MagicMock) -> None:
    """Mixed-domain targets cannot make lights count as presence."""
    entities = {"binary_sensor.m", "light.a", "switch.b"}
    assert tracked_entities(
        hass,
        entities,
        field=CONF_PRESENCE,
        selection={"entity_id": sorted(entities)},
    ) == {"binary_sensor.m"}


@pytest.mark.parametrize("explicit", [True, False])
def test_presence_ignores_every_occupancy_fusion_sensor(
    hass: MagicMock,
    explicit: bool,  # noqa: FBT001 -- pytest supplies the named boolean case
) -> None:
    """No sensor of this integration feeds presence, explicit or via an area.

    Validates: groups cannot hold themselves or each other occupied, even when
    their devices sit in the same area or are listed by entity id.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    Assertion: only the foreign motion sensor survives.
    """
    ours = {
        "binary_sensor.k_lingering_occupancy",
        "binary_sensor.other_lingering_occupancy",
    }
    entries = {
        eid: SimpleNamespace(
            platform="occupancy_fusion",
            device_class=None,
            original_device_class="occupancy",
        )
        for eid in ours
    }
    entries["binary_sensor.m"] = SimpleNamespace(
        platform="mqtt", device_class=None, original_device_class="motion"
    )
    registry = MagicMock()
    registry.async_get.side_effect = entries.get
    selection = {"entity_id": sorted(entries)} if explicit else {"area_id": ["room"]}
    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=registry
    ):
        assert tracked_entities(
            hass, set(entries), field=CONF_PRESENCE, selection=selection
        ) == {"binary_sensor.m"}


def test_area_presence_keeps_only_presence_classes(hass: MagicMock) -> None:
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
        eid: SimpleNamespace(
            platform="mqtt", device_class=None, original_device_class=device_class
        )
        for eid, device_class in classes.items()
    }.get
    hass.states.get.side_effect = {
        "binary_sensor.door": SimpleNamespace(
            state="on", attributes={"device_class": "door"}
        ),
        "binary_sensor.no_class": SimpleNamespace(
            state="on", attributes={"device_class": "motion"}
        ),
        "binary_sensor.state_only": SimpleNamespace(
            state="off", attributes={"device_class": "motion"}
        ),
    }.get

    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=registry
    ):
        assert tracked_entities(
            hass,
            set(classes) | {"binary_sensor.state_only", "binary_sensor.missing"},
            field=CONF_PRESENCE,
            selection={"area_id": ["kitchen"]},
        ) == {
            "binary_sensor.motion",
            "binary_sensor.occupied",
            "binary_sensor.present",
            "binary_sensor.state_only",
        }


@pytest.mark.parametrize("rejected_kind", ["missing", "feedback_group"])
def test_rejected_presence_target_does_not_skip_later_sensors(
    hass: MagicMock, empty_entity_registry: MagicMock, rejected_kind: str
) -> None:
    """Skip a missing sensor or a feedback group without losing valid presence."""
    targets = {"binary_sensor.first", "binary_sensor.second"}
    # Assign roles in the order the same set will be visited, independent of the hash seed.
    rejected, valid = targets
    own = "binary_sensor.fusion_occupancy"
    states = {valid: SimpleNamespace(attributes={"device_class": "motion"})}
    if rejected_kind == "feedback_group":
        states[rejected] = SimpleNamespace(
            attributes={"device_class": "occupancy", "entity_id": [own]}
        )
        empty_entity_registry.async_get.side_effect = {
            own: SimpleNamespace(platform="occupancy_fusion"),
        }.get
    hass.states.get.side_effect = states.get

    assert tracked_entities(
        hass, targets, field=CONF_PRESENCE, selection={"area_id": ["room"]}
    ) == {valid}


@pytest.mark.parametrize(
    "explicit_id", ["binary_sensor.door", "binary_sensor.no_class"]
)
def test_explicit_presence_keeps_any_class_without_readding_exclusions(
    hass: MagicMock, explicit_id: str
) -> None:
    """In a mixed target, an explicit choice wins over class filtering but not over exclusions."""
    entries = {
        "binary_sensor.door": SimpleNamespace(
            platform="mqtt", device_class=None, original_device_class="door"
        ),
        "binary_sensor.no_class": SimpleNamespace(
            platform="mqtt", device_class=None, original_device_class=None
        ),
    }
    registry = MagicMock()
    registry.async_get.side_effect = entries.get
    excluded_id = "binary_sensor.excluded"

    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=registry
    ):
        assert tracked_entities(
            hass,
            set(entries),
            field=CONF_PRESENCE,
            selection={
                "area_id": ["kitchen"],
                "entity_id": [explicit_id, excluded_id],
                "exclude": {"entity_id": [excluded_id]},
            },
        ) == {explicit_id}


def test_indirect_presence_uses_registry_override(hass: MagicMock) -> None:
    """An override can make a door count as presence or make motion stop counting."""
    registry = MagicMock()
    registry.async_get.side_effect = {
        "binary_sensor.door": SimpleNamespace(
            platform="mqtt", device_class="occupancy", original_device_class="door"
        ),
        "binary_sensor.motion": SimpleNamespace(
            platform="mqtt", device_class="problem", original_device_class="motion"
        ),
    }.get

    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=registry
    ):
        assert tracked_entities(
            hass,
            {"binary_sensor.door", "binary_sensor.motion"},
            field=CONF_PRESENCE,
            selection={"area_id": ["kitchen"]},
        ) == {"binary_sensor.door"}


def test_activity_filter_expands_group_to_leaves(hass: MagicMock) -> None:
    """Track leaves for activity while retaining the group for membership changes."""
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes={"entity_id": ["light.a", "light.b"]} if eid == "light.all" else {}
    )
    watched: set[str] = set()
    with patch(
        "custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids",
        return_value=set(),
    ):
        assert tracked_entities(
            hass,
            {"light.all"},
            field=CONF_ACTIVITY_LIGHTS,
            selection={},
            watched=watched,
        ) == {
            "light.a",
            "light.b",
        }
    assert watched == {"light.all", "light.a", "light.b"}


def test_activity_exclude_applies_after_expansion(hass: MagicMock) -> None:
    """Watch excluded leaves for membership changes, but never count their activity."""
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes={"entity_id": ["light.a", "light.b"]} if eid == "light.all" else {}
    )
    watched: set[str] = set()
    with patch(
        "custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids",
        return_value={"light.b"},
    ):
        assert tracked_entities(
            hass,
            {"light.all"},
            field=CONF_ACTIVITY_LIGHTS,
            selection={
                "entity_id": ["light.all"],
                "exclude": {"entity_id": ["light.b"]},
            },
            watched=watched,
        ) == {"light.a"}
    assert watched == {"light.all", "light.a", "light.b"}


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


def _area_hass(hass: MagicMock) -> None:
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes=AREA_ENTITIES.get(eid, {})
    )


def test_lights_tracker_counts_only_light_leaves_of_the_area(hass: MagicMock) -> None:
    """An area-resolved lights target watches all entities but counts light leaves only.

    Validates: the runtime domain filter is the real guarantee (the selector
    only limits the picker), so a motion sensor, a temperature sensor or a
    button in the area can never count as activity.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    Assertion: only the light leaf counts, not the light group or its switch.
    """
    _area_hass(hass)

    assert tracked_entities(
        hass, set(AREA_ENTITIES), field=CONF_ACTIVITY_LIGHTS, selection={}
    ) == {
        "light.kitchen_ceiling",
    }


def test_switches_tracker_counts_only_switch_leaves_of_the_area(
    hass: MagicMock,
) -> None:
    """An area-resolved switches target counts its own leaves even through other domains.

    Validates: same guarantee for the switches field; the light group that
    lists the switch is expanded and its switch leaf is tracked, so turning
    the switch on counts even when reached through a group.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities
    Assertion: count ``switch.kitchen_coffee`` but not its cross-domain group.
    """
    _area_hass(hass)

    assert tracked_entities(
        hass,
        set(AREA_ENTITIES) - {"switch.kitchen_coffee"},
        field=CONF_ACTIVITY_SWITCHES,
        selection={},
    ) == {"switch.kitchen_coffee"}


async def test_empty_targets_get_first_run_seed(
    hass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group with empty targets still loads and receives the unconditional first-run delay."""
    now = datetime(2026, 12, 17, tzinfo=UTC)
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: now
    )
    hass.state = CoreState.not_running
    group = LingeringGroup(
        hass,
        name="Empty",
        presence={"entity_id": []},
        activity={},
        delay=timedelta(seconds=60),
    )
    notifications = []
    group.add_listener(
        lambda: notifications.append((group.state.presence_on, group.state.deadline))
    )
    await group.async_start("binary_sensor.empty_lingering_occupancy", None)

    assert group.state.deadline == now + timedelta(seconds=60)
    assert group.state.presence_on is False
    assert notifications[-1] == (False, now + timedelta(seconds=60))
    await group.async_stop()
