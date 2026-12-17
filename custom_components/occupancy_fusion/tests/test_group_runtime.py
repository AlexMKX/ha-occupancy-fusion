"""HA glue contracts with real deadline logic and mocked HA subscription boundaries."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.core import CoreState

from custom_components.occupancy_fusion.binary_sensor import LingeringOccupancySensor
from custom_components.occupancy_fusion.const import CONF_ACTIVITY_LIGHTS, CONF_ACTIVITY_SWITCHES
from custom_components.occupancy_fusion.runtime import LingeringGroup

NOW = datetime(2026, 12, 17, tzinfo=UTC)
DELAY = timedelta(seconds=60)
OWN_ID = "binary_sensor.kitchen_lingering_occupancy"
MOTION = "binary_sensor.motion"
LAMP = "light.lamp"
DEFAULT_EDGE = object()
PRESENCE_GROUP = "binary_sensor.house_presence"
NESTED_PRESENCE_GROUP = "binary_sensor.room_presence"
AREA_MOTION = "binary_sensor.area_motion"
AREA_DOOR = "binary_sensor.area_door"
# What HA resolves an ``area_id: kitchen`` target to: every entity in the area.
AREA = {LAMP, "switch.fan", AREA_MOTION, AREA_DOOR, "sensor.temperature", "button.restart"}


def state(value, **attributes):
    """Represent only the HA state fields consumed by the runtime."""
    return SimpleNamespace(state=value, attributes=attributes)


@pytest.fixture
async def runtime(hass, monkeypatch):
    """Keep time controlled while exercising filters and snapshot callbacks.

    ``track`` doubles :func:`async_track_target_selector_state_change_event`:
    it runs the runtime's ``entity_filter`` like HA does and dispatches a
    state change only to subscriptions whose tracked set contains the entity,
    exactly like HA's own ``state_change_listener``.
    """
    clock = [NOW]
    states = {}
    subscriptions = []
    tasks = []
    groups = []
    timer_cancellations = []

    def schedule(*_args):
        cancel = MagicMock()
        timer_cancellations.append(cancel)
        return cancel

    timer = MagicMock(side_effect=schedule)
    hass.state = CoreState.not_running
    hass.is_running = False
    hass.states.get.side_effect = states.get

    async def track(_hass, selection, action, *, entity_filter, on_entities_update):
        selected = AREA if selection.get("area_id") else set(selection["entity_id"])
        entities = entity_filter(selected)
        snapshot = {eid: states.get(eid) for eid in entities}
        sub = SimpleNamespace(
            entities=entities,
            unsubscribe=MagicMock(),
            fire=action,
            refilter=lambda: entity_filter(selected),
            previous_active=[sub for sub in subscriptions if not sub.unsubscribe.called],
        )
        subscriptions.append(sub)
        if on_entities_update:
            on_entities_update(entities, set(), snapshot)
        return sub.unsubscribe

    def create_task(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def settle():
        """Let refresh tasks created by the runtime run to completion."""
        if tasks:
            await asyncio.gather(*tasks)

    async def started():
        hass.state = CoreState.running
        listener = hass.bus.async_listen_once.call_args.args[1]
        listener(None)
        await settle()

    def make_group(activity=None, *, presence=None):
        group = LingeringGroup(
            hass,
            name="Kitchen",
            presence={"entity_id": [MOTION]} if presence is None else presence,
            activity={CONF_ACTIVITY_LIGHTS: {"entity_id": [LAMP]}} if activity is None else activity,
            delay=DELAY,
        )
        subscriptions.clear()
        groups.append(group)
        return group

    def fire(entity_id=LAMP, *, old=None, new=DEFAULT_EDGE):
        """Dispatch a state change only to active subscribers, with the current snapshot."""
        old = old if old is not None else states.get(entity_id)
        if new is DEFAULT_EDGE:
            old = old if old is not None else state("off")
            new = state("on")
        if new is None:
            states.pop(entity_id, None)
        else:
            states[entity_id] = new
        event = SimpleNamespace(
            state_change_event=SimpleNamespace(data={"entity_id": entity_id, "old_state": old, "new_state": new}),
        )
        for sub in subscriptions:
            if entity_id in sub.entities and not sub.unsubscribe.called:
                event.targeted_entity_states = {eid: states.get(eid) for eid in sub.entities}
                sub.fire(event)

    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: clock[0])
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.async_track_target_selector_state_change_event", track
    )
    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.async_track_point_in_utc_time", timer)
    hass.async_run_hass_job.side_effect = lambda job, *args: create_task(job.target(*args))
    hass.async_create_task.side_effect = create_task
    yield SimpleNamespace(
        group=make_group(),
        make_group=make_group,
        clock=clock,
        states=states,
        subscriptions=subscriptions,
        timer=timer,
        timer_cancellations=timer_cancellations,
        started=started,
        settle=settle,
        fire=fire,
        hass=hass,
    )
    for group in groups:
        await group.async_stop()


async def test_area_activity_counts_only_its_own_domain_per_field(runtime):
    """Area-resolved activity watches all members, but only lights or switches count per field.

    Validates: the runtime domain filter is the real guarantee behind the
    picker's selector filter, so a motion sensor, a temperature sensor or a
    button in the area never counts as activity; only the lights tracker's
    ``off -> on`` extends the deadline.
    Code: custom_components/occupancy_fusion/runtime.py::tracked_entities / LingeringGroup._subscribe
    Assertion: an area binary sensor leaves the deadline unchanged, while
    a light or switch's ``off -> on`` extends it.
    """
    group = runtime.make_group(
        {field: {"area_id": "kitchen"} for field in (CONF_ACTIVITY_LIGHTS, CONF_ACTIVITY_SWITCHES)}
    )
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)

    assert [sub.entities for sub in runtime.subscriptions] == [{MOTION}, AREA, AREA]

    runtime.fire(AREA_MOTION)
    assert group.state.deadline == NOW + DELAY

    runtime.fire(LAMP)
    assert group.state.deadline == runtime.clock[0] + DELAY

    runtime.clock[0] += timedelta(seconds=30)
    runtime.fire("switch.fan")
    assert group.state.deadline == runtime.clock[0] + DELAY


async def test_open_area_door_does_not_hold_presence(runtime, monkeypatch):
    """Start the countdown when motion clears even if the area's door remains open.

    Regression: the open door used to keep presence on after motion stopped.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    """
    registry = MagicMock()
    registry.async_get.side_effect = {
        AREA_DOOR: SimpleNamespace(platform="mqtt", device_class=None, original_device_class="door"),
        AREA_MOTION: SimpleNamespace(platform="mqtt", device_class=None, original_device_class="motion"),
    }.get
    monkeypatch.setattr("homeassistant.helpers.entity_registry.async_get", lambda _hass: registry)
    group = runtime.make_group({}, presence={"area_id": ["kitchen"]})
    runtime.states.update({AREA_DOOR: state("on"), AREA_MOTION: state("on")})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is True

    runtime.clock[0] += timedelta(seconds=30)
    runtime.fire(AREA_MOTION, new=state("off"))

    assert group.state.presence_on is False
    assert group.state.until(runtime.clock[0]) == runtime.clock[0] + DELAY


@pytest.mark.parametrize("nested", [False, True])
async def test_presence_group_with_feedback_does_not_hold_occupancy(runtime, empty_entity_registry, caplog, nested):
    """Drop a group with a direct or transitive fusion member and warn once per tracker."""
    empty_entity_registry.async_get.side_effect = {OWN_ID: SimpleNamespace(platform="occupancy_fusion")}.get
    runtime.states[PRESENCE_GROUP] = state("on", entity_id=[NESTED_PRESENCE_GROUP if nested else OWN_ID])
    runtime.states[NESTED_PRESENCE_GROUP] = state("on", entity_id=[OWN_ID])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP, MOTION]})
    await group.async_start(OWN_ID, None)

    assert group.state.presence_on is False
    runtime.subscriptions[-1].refilter()  # HA may rerun its filter on a registry update.
    assert sum(PRESENCE_GROUP in record.message for record in caplog.records) == 1
    runtime.fire(MOTION)
    assert group.state.presence_on is True
    runtime.fire(MOTION, new=state("off"))
    assert group.state.presence_on is False


@pytest.mark.parametrize("changed_group", [PRESENCE_GROUP, NESTED_PRESENCE_GROUP])
async def test_presence_membership_change_detects_new_feedback(runtime, empty_entity_registry, changed_group):
    """Catch a feedback loop introduced by changing a group without an on/off edge."""
    empty_entity_registry.async_get.side_effect = {OWN_ID: SimpleNamespace(platform="occupancy_fusion")}.get
    runtime.states[PRESENCE_GROUP] = state("on", entity_id=[NESTED_PRESENCE_GROUP])
    runtime.states[NESTED_PRESENCE_GROUP] = state("on", entity_id=[MOTION])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP]})
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)
    assert group.state.presence_on is True

    runtime.fire(changed_group, new=state("on", entity_id=[OWN_ID]))
    await runtime.settle()

    assert group.state.presence_on is False
    assert group.state.until(runtime.clock[0]) == runtime.clock[0] + DELAY

    runtime.fire(changed_group, new=state("on", entity_id=[MOTION]))
    await runtime.settle()
    assert group.state.presence_on is True


async def test_presence_detects_feedback_after_nested_group_reloads(runtime, empty_entity_registry):
    """Keep watching a nested group when HA drops its membership attribute."""
    empty_entity_registry.async_get.side_effect = {OWN_ID: SimpleNamespace(platform="occupancy_fusion")}.get
    runtime.states[PRESENCE_GROUP] = state("on", entity_id=[NESTED_PRESENCE_GROUP])
    runtime.states[NESTED_PRESENCE_GROUP] = state("on", entity_id=[MOTION])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP]})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is True

    runtime.fire(NESTED_PRESENCE_GROUP, new=state("unavailable"))
    await runtime.settle()
    runtime.fire(NESTED_PRESENCE_GROUP, new=state("on", entity_id=[OWN_ID]))
    await runtime.settle()

    assert group.state.presence_on is False


async def test_registry_refilter_drops_presence_without_changing_watched_ids(runtime, empty_entity_registry):
    """A registry-only feedback discovery must clear presence even without a state event."""
    runtime.states[PRESENCE_GROUP] = state("on", entity_id=[OWN_ID])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP]})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is True
    subscription = runtime.subscriptions[-1]

    empty_entity_registry.async_get.side_effect = {OWN_ID: SimpleNamespace(platform="occupancy_fusion")}.get
    assert subscription.refilter() == subscription.entities
    assert group.state.presence_on is False


async def test_absent_activity_field_creates_no_tracker_and_presence_only_works(runtime):
    """A group without activity fields is presence-only: no tracker, seed/presence/ping intact.

    Validates: "no tracker is created for an absent field" and the presence
    path plus first-run seed and ping are unchanged without any activity.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe / ping
    Assertion: exactly one subscription (presence); seed grants one delay;
    presence on then off re-arms the countdown; ping extends it.
    """
    group = runtime.make_group({})
    await group.async_start(OWN_ID, None)

    assert [sub.entities for sub in runtime.subscriptions] == [{MOTION}]
    assert group.state.deadline == NOW + DELAY
    assert LingeringOccupancySensor(group, "subentry").is_on is True

    runtime.clock[0] += timedelta(seconds=10)
    runtime.fire(MOTION, new=state("on"))
    assert group.state.presence_on is True
    assert LingeringOccupancySensor(group, "subentry").is_on is True

    runtime.clock[0] += timedelta(seconds=10)
    runtime.fire(MOTION, new=state("off"))
    assert group.state.presence_on is False
    assert group.state.deadline == runtime.clock[0] + DELAY

    runtime.clock[0] += timedelta(seconds=10)
    await LingeringOccupancySensor(group, "subentry").async_ping()
    assert group.state.deadline == runtime.clock[0] + DELAY
    assert len(runtime.subscriptions) == 1


@pytest.mark.parametrize("presence_on", [False, True])
async def test_occupancy_attributes_restore_exact_deadline_and_presence(runtime, presence_on):
    """Persisted entity attributes must round-trip through the runtime's parser."""
    original = runtime.group
    original.state.activity(NOW)
    original.state.set_presence(presence_on, NOW)
    sensor = LingeringOccupancySensor(original, "subentry")
    restored = runtime.make_group()
    runtime.states[MOTION] = state("on" if presence_on else "off")

    await restored.async_start(OWN_ID, state(sensor.state, **sensor.extra_state_attributes))

    assert restored.state.deadline == original.state.deadline
    assert restored.state.presence_on is presence_on
    runtime.clock[0] += timedelta(seconds=30)
    runtime.states[LAMP] = state("on")
    await runtime.started()
    assert restored.state.deadline == original.state.deadline


@pytest.mark.parametrize("initial_activity", [None, "unknown", "off", "on"])
async def test_first_run_seeds_before_late_activity_arrives(runtime, initial_activity):
    """No saved state grants one delay even before MQTT republishes after STARTED."""
    if initial_activity is not None:
        runtime.states[LAMP] = state(initial_activity)
    await runtime.group.async_start(OWN_ID, None)
    assert runtime.group.state.deadline == NOW + DELAY
    runtime.clock[0] += timedelta(seconds=30)

    await runtime.started()

    runtime.states[LAMP] = state("on")
    assert runtime.group.state.deadline == NOW + DELAY
    assert LingeringOccupancySensor(runtime.group, "subentry").is_on is True


@pytest.mark.parametrize("group_side", ["old", "new", "both"])
@pytest.mark.parametrize("members", [[], ["light.member"], ("light.member",)])
async def test_group_edges_do_not_extend_restored_deadline(runtime, group_side, members):
    """Aggregate off/on edges must not bypass leaf excludes or extend on reconnect."""
    await runtime.group.async_start(OWN_ID, state("on", deadline=(NOW + DELAY).isoformat(), presence_on=False))
    runtime.clock[0] += timedelta(seconds=30)

    runtime.fire(
        old=state("off", **({"entity_id": members} if group_side in ("old", "both") else {})),
        new=state("on", **({"entity_id": members} if group_side in ("new", "both") else {})),
    )

    assert runtime.group.state.deadline == NOW + DELAY


async def test_group_membership_change_resubscribes_only_that_field(runtime):
    """A membership change in the lights tracker re-resolves lights, not switches or presence.

    Validates: each activity field owns its tracker, so a refresh must not
    duplicate or drop the other fields' subscriptions, and the new leaf must
    be tracked by the refreshed subscription.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._activity_changed
    Assertion: after one membership change the subscriptions are presence,
    switches and one refreshed lights tracker covering the new leaf; the
    membership edge itself is not activity.
    """
    group = runtime.make_group(
        {CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.group"]}, CONF_ACTIVITY_SWITCHES: {"entity_id": ["switch.fan"]}}
    )
    runtime.states["light.group"] = state("on", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)
    assert sorted(len(sub.entities) for sub in runtime.subscriptions) == [1, 1, 2]

    lights = next(sub for sub in runtime.subscriptions if "light.group" in sub.entities)
    runtime.fire("light.group", new=state("on", entity_id=[LAMP, "light.new"]))
    await runtime.settle()

    lights.unsubscribe.assert_called_once()
    assert {frozenset(sub.entities) for sub in runtime.subscriptions if not sub.unsubscribe.called} == {
        frozenset({MOTION}),
        frozenset({"switch.fan"}),
        frozenset({"light.group", LAMP, "light.new"}),
    }
    assert len(runtime.subscriptions) == 4
    assert group.state.deadline == NOW + DELAY
    runtime.fire("light.new")
    assert group.state.deadline == runtime.clock[0] + DELAY


@pytest.mark.parametrize("intermediate", ["light.room", "group.room"])
async def test_activity_follows_nested_group_membership_changes(runtime, intermediate):
    """An intermediate group must remain watched even outside the activity domain."""
    group = runtime.make_group({CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.house"]}})
    runtime.states["light.house"] = state("on", entity_id=[intermediate])
    runtime.states[intermediate] = state("off", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)

    runtime.fire(intermediate, new=state("on", entity_id=["light.new"]))
    await runtime.settle()
    assert group.state.deadline == NOW + DELAY

    runtime.fire(LAMP)
    assert group.state.deadline == NOW + DELAY
    runtime.fire("light.new")
    assert group.state.deadline == runtime.clock[0] + DELAY


@pytest.mark.parametrize("gap", ["unavailable", "removed"])
async def test_activity_resumes_after_old_style_group_reloads(runtime, gap):
    """Reappearance of a cross-domain group must restore its light activity tracker."""
    target = "group.lights"
    group = runtime.make_group({CONF_ACTIVITY_LIGHTS: {"entity_id": [target]}})
    runtime.states[target] = state("off", entity_id=[LAMP, "switch.fan"])
    runtime.states[LAMP] = state("off")
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)

    runtime.fire(target, new=state("unavailable") if gap == "unavailable" else None)
    await runtime.settle()
    runtime.fire(target, new=state("off", entity_id=[LAMP, "switch.fan"]))
    await runtime.settle()

    runtime.fire("switch.fan")
    assert group.state.deadline == NOW + DELAY
    runtime.fire(LAMP)
    assert group.state.deadline == runtime.clock[0] + DELAY


async def test_replacement_tracker_is_installed_before_unsubscribing(runtime):
    """Keep the old listener alive so HA will deliver queued state-change events."""
    group = runtime.make_group({CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.house"]}})
    runtime.states["light.house"] = state("off", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    original = runtime.subscriptions[-1]

    runtime.fire("light.house", new=state("off", entity_id=[LAMP, "light.new"]))
    await runtime.settle()

    assert original in runtime.subscriptions[-1].previous_active
    original.unsubscribe.assert_called_once()


async def test_setup_during_starting_waits_for_started(runtime):
    """HA considers starting 'is_running', but late entities still need resolution."""
    runtime.hass.state = CoreState.starting
    runtime.hass.is_running = True
    await runtime.group.async_start(OWN_ID, None)
    runtime.states[LAMP] = state("on")

    await runtime.started()

    assert runtime.group.state.deadline == NOW + DELAY


async def test_activity_schedules_expiry_and_firing_it_clears_occupancy(runtime):
    """The timer must use the state machine deadline and clear its entity on expiry."""
    await runtime.group.async_start(OWN_ID, None)
    runtime.fire()
    sensor = LingeringOccupancySensor(runtime.group, "subentry")
    _, expire, deadline = runtime.timer.call_args.args
    assert deadline == NOW + DELAY
    assert sensor.is_on is True

    runtime.clock[0] = deadline
    expire(deadline)

    assert sensor.is_on is False
    assert runtime.group.state.deadline is None


async def test_elapsed_deadline_frozen_by_presence_does_not_reschedule(runtime):
    """An occupied group's elapsed deadline cannot generate an immediate timer loop."""
    runtime.states[MOTION] = state("on")
    await runtime.group.async_start(OWN_ID, None)
    runtime.fire()
    _, expire, deadline = runtime.timer.call_args.args
    calls = runtime.timer.call_count
    runtime.clock[0] = deadline

    expire(deadline)

    assert LingeringOccupancySensor(runtime.group, "subentry").is_on is True
    assert runtime.group.state.deadline == deadline
    assert runtime.timer.call_count == calls


async def test_entity_ping_extends_running_countdown(runtime):
    """The entity service method must call the runtime, not be a disconnected stub."""
    await runtime.group.async_start(OWN_ID, None)
    runtime.fire()
    runtime.clock[0] += timedelta(seconds=30)

    await LingeringOccupancySensor(runtime.group, "subentry").async_ping()

    assert runtime.group.state.deadline == runtime.clock[0] + DELAY
    assert runtime.timer.call_args.args[2] == runtime.group.state.deadline


async def test_stop_cancels_timer_trackers_and_start_listener(runtime):
    """Unloading before startup must not leave callbacks that can revive a group."""
    group = runtime.make_group(
        {CONF_ACTIVITY_LIGHTS: {"entity_id": [LAMP]}, CONF_ACTIVITY_SWITCHES: {"entity_id": ["switch.fan"]}}
    )
    await group.async_start(OWN_ID, None)
    runtime.fire()
    timer_unsub = runtime.timer_cancellations[-1]

    await group.async_stop()

    timer_unsub.assert_called_once()
    assert len(runtime.subscriptions) == 3
    for subscription in runtime.subscriptions:
        subscription.unsubscribe.assert_called_once()
    runtime.hass.bus.async_listen_once.return_value.assert_called_once()
