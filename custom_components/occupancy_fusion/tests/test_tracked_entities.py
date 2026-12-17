"""Target filtering prevents feedback and keeps excluded group leaves excluded."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import CoreState

from custom_components.occupancy_fusion.runtime import LingeringGroup, tracked_entities


def test_presence_filter_keeps_only_binary_sensors(hass):
    """Mixed-domain targets cannot make lights count as presence."""
    assert tracked_entities(
        hass,
        {"binary_sensor.m", "light.a", "switch.b"},
        selection={},
        own_entity_id=None,
        presence=True,
    ) == {"binary_sensor.m"}


def test_presence_filter_drops_own_sensor(hass):
    """An area/label containing this sensor must not create self-feedback."""
    own = "binary_sensor.k_lingering_occupancy"
    assert tracked_entities(
        hass,
        {own, "binary_sensor.m"},
        selection={},
        own_entity_id=own,
        presence=True,
    ) == {"binary_sensor.m"}


def test_activity_filter_expands_group_to_leaves(hass):
    """Track leaves for activity while retaining the group for membership changes."""
    hass.states.get.side_effect = lambda eid: SimpleNamespace(
        attributes={"entity_id": ["light.a", "light.b"]} if eid == "light.all" else {}
    )
    with patch("custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids", return_value=set()):
        assert tracked_entities(hass, {"light.all"}, selection={}, own_entity_id=None, presence=False) == {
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
            selection={"entity_id": ["light.all"], "exclude": {"entity_id": ["light.b"]}},
            own_entity_id=None,
            presence=False,
        ) == {"light.all", "light.a"}


async def test_empty_targets_get_first_run_seed(hass, monkeypatch):
    """A group with empty targets still loads and receives the unconditional first-run delay."""
    now = datetime(2026, 12, 17, tzinfo=UTC)
    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: now)
    hass.state = CoreState.not_running
    group = LingeringGroup(
        hass, name="Empty", presence={"entity_id": []}, activity={"entity_id": []}, delay=timedelta(seconds=60)
    )
    notifications = []
    group.add_listener(lambda: notifications.append((group.state.presence_on, group.state.deadline)))
    await group.async_start("binary_sensor.empty_lingering_occupancy", None)

    assert group.state.deadline == now + timedelta(seconds=60)
    assert group.state.presence_on is False
    assert notifications[-1] == (False, now + timedelta(seconds=60))
    await group.async_stop()
