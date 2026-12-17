"""HA glue contracts with real deadline logic and mocked HA subscription boundaries."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from homeassistant.core import CoreState

from custom_components.occupancy_fusion.binary_sensor import LingeringOccupancySensor
from custom_components.occupancy_fusion.const import (
    CONF_ACTIVITY_LIGHTS,
    CONF_ACTIVITY_SWITCHES,
    CONF_PRESENCE,
    DOMAIN,
)
from custom_components.occupancy_fusion.runtime import LingeringGroup

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

NOW = datetime(2026, 12, 17, tzinfo=UTC)
DELAY = timedelta(seconds=60)
OWN_ID = "binary_sensor.kitchen_lingering_occupancy"
MOTION = "binary_sensor.motion"
LAMP = "light.lamp"
# Identity-only sentinel: "no explicit new state given, fire an off -> on edge".
DEFAULT_EDGE = SimpleNamespace()
PRESENCE_GROUP = "binary_sensor.house_presence"
NESTED_PRESENCE_GROUP = "binary_sensor.room_presence"
AREA_MOTION = "binary_sensor.area_motion"
AREA_DOOR = "binary_sensor.area_door"
# What HA resolves an ``area_id: kitchen`` target to: every entity in the area.
AREA = {
    LAMP,
    "switch.fan",
    AREA_MOTION,
    AREA_DOOR,
    "sensor.temperature",
    "button.restart",
}


def state(value: str, **attributes: object) -> SimpleNamespace:
    """Represent only the HA state fields consumed by the runtime."""
    return SimpleNamespace(state=value, attributes=attributes)


@pytest.fixture
async def runtime(
    hass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SimpleNamespace]:
    """Keep time controlled while exercising filters and snapshot callbacks.

    ``track`` doubles :func:`async_track_target_selector_state_change_event`:
    it runs the runtime's ``entity_filter`` like HA does, calls
    ``on_entities_update`` only when the tracked set changed (HA's
    ``TargetStateChangeTracker``), and dispatches a state change only to
    subscriptions whose tracked set contains the entity, exactly like HA's own
    ``state_change_listener``.
    """
    clock = [NOW]
    states: dict[str, SimpleNamespace] = {}
    subscriptions: list[SimpleNamespace] = []
    tasks: list[asyncio.Task[None]] = []
    groups: list[LingeringGroup] = []
    timer_cancellations: list[MagicMock] = []

    def schedule(*_args: object) -> MagicMock:
        cancel = MagicMock()
        timer_cancellations.append(cancel)
        return cancel

    timer = MagicMock(side_effect=schedule)
    hass.state = CoreState.not_running
    hass.is_running = False
    hass.states.get.side_effect = states.get

    async def track(
        _hass: MagicMock,
        selection: dict[str, Any],
        action: Callable[[object], None],
        *,
        entity_filter: Callable[[set[str]], set[str]],
        on_entities_update: Callable[
            [set[str], set[str], dict[str, SimpleNamespace | None]], None
        ]
        | None,
    ) -> MagicMock:
        assert _hass is hass  # the runtime must hand HA's tracker the group's own hass
        selected = AREA if selection.get("area_id") else set(selection["entity_id"])
        entities = entity_filter(selected)
        snapshot = {eid: states.get(eid) for eid in entities}
        previous = [sub for sub in subscriptions if not sub.unsubscribe.called]
        sub = SimpleNamespace(
            entities=entities,
            unsubscribe=MagicMock(),
            fire=action,
            refilter=lambda: entity_filter(selected),
            previous_active=previous,
        )
        subscriptions.append(sub)
        # Like HA, on_entities_update runs only when the tracked set changed (HA's
        # TargetStateChangeTracker._apply_entities_update); an unchanged set means HA
        # relies on state-change events alone.
        if on_entities_update and (not previous or entities != previous[-1].entities):
            on_entities_update(entities, set(), snapshot)
        return cast("MagicMock", sub.unsubscribe)

    def create_task(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def settle() -> None:
        """Let refresh tasks created by the runtime run to completion."""
        if tasks:
            await asyncio.gather(*tasks)

    async def started() -> None:
        hass.state = CoreState.running
        listener = hass.bus.async_listen_once.call_args.args[1]
        listener(None)
        await settle()

    def make_group(
        activity: dict[str, Any] | None = None,
        *,
        presence: dict[str, Any] | None = None,
    ) -> LingeringGroup:
        group = LingeringGroup(
            hass,
            name="Kitchen",
            presence={"entity_id": [MOTION]} if presence is None else presence,
            activity={CONF_ACTIVITY_LIGHTS: {"entity_id": [LAMP]}}
            if activity is None
            else activity,
            delay=DELAY,
        )
        subscriptions.clear()
        groups.append(group)
        return group

    def fire(
        entity_id: str = LAMP,
        *,
        old: SimpleNamespace | None = None,
        new: SimpleNamespace | None = DEFAULT_EDGE,
    ) -> None:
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
            state_change_event=SimpleNamespace(
                data={"entity_id": entity_id, "old_state": old, "new_state": new}
            ),
        )
        for sub in subscriptions:
            if entity_id in sub.entities and not sub.unsubscribe.called:
                event.targeted_entity_states = {
                    eid: states.get(eid) for eid in sub.entities
                }
                sub.fire(event)

    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: clock[0]
    )
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.async_track_target_selector_state_change_event",
        track,
    )
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.async_track_point_in_utc_time",
        timer,
    )
    hass.async_run_hass_job.side_effect = lambda job, *args: create_task(
        job.target(*args)
    )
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


async def test_area_activity_counts_only_its_own_domain_per_field(
    runtime: SimpleNamespace,
) -> None:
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
        {
            field: {"area_id": "kitchen"}
            for field in (CONF_ACTIVITY_LIGHTS, CONF_ACTIVITY_SWITCHES)
        }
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


async def test_open_area_door_does_not_hold_presence(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start the countdown when motion clears even if the area's door remains open.

    Regression: the open door used to keep presence on after motion stopped.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    """
    registry = MagicMock()
    registry.async_get.side_effect = {
        AREA_DOOR: SimpleNamespace(
            platform="mqtt", device_class=None, original_device_class="door"
        ),
        AREA_MOTION: SimpleNamespace(
            platform="mqtt", device_class=None, original_device_class="motion"
        ),
    }.get
    monkeypatch.setattr(
        "homeassistant.helpers.entity_registry.async_get", lambda _hass: registry
    )
    group = runtime.make_group({}, presence={"area_id": ["kitchen"]})
    runtime.states.update({AREA_DOOR: state("on"), AREA_MOTION: state("on")})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is True

    runtime.clock[0] += timedelta(seconds=30)
    runtime.fire(AREA_MOTION, new=state("off"))

    assert group.state.presence_on is False
    assert group.state.until(runtime.clock[0]) == runtime.clock[0] + DELAY


@pytest.mark.parametrize("nested", [False, True])
async def test_presence_group_with_feedback_does_not_hold_occupancy(
    runtime: SimpleNamespace,
    empty_entity_registry: MagicMock,
    caplog: pytest.LogCaptureFixture,
    nested: bool,  # noqa: FBT001 -- pytest supplies the named boolean case
) -> None:
    """Drop a group with a direct or transitive fusion member and warn once per tracker."""
    empty_entity_registry.async_get.side_effect = {
        OWN_ID: SimpleNamespace(platform="occupancy_fusion")
    }.get
    runtime.states[PRESENCE_GROUP] = state(
        "on", entity_id=[NESTED_PRESENCE_GROUP if nested else OWN_ID]
    )
    runtime.states[NESTED_PRESENCE_GROUP] = state("on", entity_id=[OWN_ID])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP, MOTION]})
    await group.async_start(OWN_ID, None)

    assert group.state.presence_on is False
    runtime.subscriptions[
        -1
    ].refilter()  # HA may rerun its filter on a registry update.
    assert [
        record.message for record in caplog.records if record.levelname == "WARNING"
    ] == [
        f"Group Kitchen: ignoring presence target {PRESENCE_GROUP} because it contains an {DOMAIN} entity"
    ]
    runtime.fire(MOTION)
    assert group.state.presence_on is True
    runtime.fire(MOTION, new=state("off"))
    assert group.state.presence_on is False


@pytest.mark.parametrize("changed_group", [PRESENCE_GROUP, NESTED_PRESENCE_GROUP])
async def test_presence_membership_change_detects_new_feedback(
    runtime: SimpleNamespace, empty_entity_registry: MagicMock, changed_group: str
) -> None:
    """Catch a feedback loop introduced by changing a group without an on/off edge."""
    empty_entity_registry.async_get.side_effect = {
        OWN_ID: SimpleNamespace(platform="occupancy_fusion")
    }.get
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


async def test_presence_detects_feedback_after_nested_group_reloads(
    runtime: SimpleNamespace, empty_entity_registry: MagicMock
) -> None:
    """Keep watching a nested group when HA drops its membership attribute."""
    empty_entity_registry.async_get.side_effect = {
        OWN_ID: SimpleNamespace(platform="occupancy_fusion")
    }.get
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


async def test_registry_refilter_drops_presence_without_changing_watched_ids(
    runtime: SimpleNamespace, empty_entity_registry: MagicMock
) -> None:
    """A registry-only feedback discovery must clear presence even without a state event."""
    runtime.states[PRESENCE_GROUP] = state("on", entity_id=[OWN_ID])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP]})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is True
    subscription = runtime.subscriptions[-1]

    empty_entity_registry.async_get.side_effect = {
        OWN_ID: SimpleNamespace(platform="occupancy_fusion")
    }.get
    assert subscription.refilter() == subscription.entities
    assert group.state.presence_on is False


async def test_absent_activity_field_creates_no_tracker_and_presence_only_works(
    runtime: SimpleNamespace,
) -> None:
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
async def test_occupancy_attributes_restore_exact_deadline_and_presence(
    runtime: SimpleNamespace,
    presence_on: bool,  # noqa: FBT001 -- pytest supplies the named boolean case
) -> None:
    """Persisted entity attributes must round-trip through the runtime's parser."""
    original = runtime.group
    original.state.activity(NOW)
    original.state.set_presence(presence_on, NOW)
    sensor = LingeringOccupancySensor(original, "subentry")
    restored = runtime.make_group()
    runtime.states[MOTION] = state("on" if presence_on else "off")

    await restored.async_start(
        OWN_ID, state(str(sensor.state), **sensor.extra_state_attributes)
    )

    assert restored.state.deadline == original.state.deadline
    assert restored.state.presence_on is presence_on
    runtime.clock[0] += timedelta(seconds=30)
    runtime.states[LAMP] = state("on")
    await runtime.started()
    assert restored.state.deadline == original.state.deadline


@pytest.mark.parametrize("initial_activity", [None, "unknown", "off", "on"])
async def test_first_run_seeds_before_late_activity_arrives(
    runtime: SimpleNamespace, initial_activity: str | None
) -> None:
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
async def test_group_edges_do_not_extend_restored_deadline(
    runtime: SimpleNamespace, group_side: str, members: list[str]
) -> None:
    """Aggregate off/on edges must not bypass leaf excludes or extend on reconnect."""
    await runtime.group.async_start(
        OWN_ID, state("on", deadline=(NOW + DELAY).isoformat(), presence_on=False)
    )
    runtime.clock[0] += timedelta(seconds=30)

    runtime.fire(
        old=state(
            "off", **({"entity_id": members} if group_side in ("old", "both") else {})
        ),
        new=state(
            "on", **({"entity_id": members} if group_side in ("new", "both") else {})
        ),
    )

    assert runtime.group.state.deadline == NOW + DELAY


async def test_group_membership_change_resubscribes_only_that_field(
    runtime: SimpleNamespace,
) -> None:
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
        {
            CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.group"]},
            CONF_ACTIVITY_SWITCHES: {"entity_id": ["switch.fan"]},
        }
    )
    runtime.states["light.group"] = state("on", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    runtime.clock[0] += timedelta(seconds=30)
    assert sorted(len(sub.entities) for sub in runtime.subscriptions) == [1, 1, 2]

    lights = next(sub for sub in runtime.subscriptions if "light.group" in sub.entities)
    runtime.fire("light.group", new=state("on", entity_id=[LAMP, "light.new"]))
    await runtime.settle()

    lights.unsubscribe.assert_called_once()
    assert {
        frozenset(sub.entities)
        for sub in runtime.subscriptions
        if not sub.unsubscribe.called
    } == {
        frozenset({MOTION}),
        frozenset({"switch.fan"}),
        frozenset({"light.group", LAMP, "light.new"}),
    }
    assert len(runtime.subscriptions) == 4
    assert group.state.deadline == NOW + DELAY
    runtime.fire("light.new")
    assert group.state.deadline == runtime.clock[0] + DELAY


@pytest.mark.parametrize("intermediate", ["light.room", "group.room"])
async def test_activity_follows_nested_group_membership_changes(
    runtime: SimpleNamespace, intermediate: str
) -> None:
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
async def test_activity_resumes_after_old_style_group_reloads(
    runtime: SimpleNamespace, gap: str
) -> None:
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


async def test_replacement_tracker_is_installed_before_unsubscribing(
    runtime: SimpleNamespace,
) -> None:
    """Keep the old listener alive so HA will deliver queued state-change events."""
    group = runtime.make_group({CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.house"]}})
    runtime.states["light.house"] = state("off", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    original = runtime.subscriptions[-1]

    runtime.fire("light.house", new=state("off", entity_id=[LAMP, "light.new"]))
    await runtime.settle()

    assert original in runtime.subscriptions[-1].previous_active
    original.unsubscribe.assert_called_once()


async def test_setup_during_starting_waits_for_started(
    runtime: SimpleNamespace,
) -> None:
    """HA considers starting 'is_running', but late entities still need resolution."""
    runtime.hass.state = CoreState.starting
    runtime.hass.is_running = True
    await runtime.group.async_start(OWN_ID, None)
    runtime.states[LAMP] = state("on")

    await runtime.started()

    assert runtime.group.state.deadline == NOW + DELAY


async def test_activity_schedules_expiry_and_firing_it_clears_occupancy(
    runtime: SimpleNamespace,
) -> None:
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


async def test_elapsed_deadline_frozen_by_presence_does_not_reschedule(
    runtime: SimpleNamespace,
) -> None:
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


async def test_entity_ping_extends_running_countdown(runtime: SimpleNamespace) -> None:
    """The entity service method must call the runtime, not be a disconnected stub."""
    await runtime.group.async_start(OWN_ID, None)
    runtime.fire()
    runtime.clock[0] += timedelta(seconds=30)

    await LingeringOccupancySensor(runtime.group, "subentry").async_ping()

    assert runtime.group.state.deadline == runtime.clock[0] + DELAY
    assert runtime.timer.call_args.args[2] == runtime.group.state.deadline


async def test_stop_cancels_timer_trackers_and_start_listener(
    runtime: SimpleNamespace,
) -> None:
    """Unloading before startup must not leave callbacks that can revive a group."""
    group = runtime.make_group(
        {
            CONF_ACTIVITY_LIGHTS: {"entity_id": [LAMP]},
            CONF_ACTIVITY_SWITCHES: {"entity_id": ["switch.fan"]},
        }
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


async def test_stopping_fresh_group_is_harmless(runtime: SimpleNamespace) -> None:
    """A group that was created but never started can be stopped without effect.

    Validates: the unsubscribe slots start as ``None``, so ``async_stop`` must
    not try to call them; nothing is subscribed, cancelled or fired.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.__init__ / async_stop
    Assertion: no error, no tracker was ever created, no timer cancelled.
    """
    group = runtime.make_group()

    await group.async_stop()

    assert runtime.subscriptions == []
    assert runtime.timer_cancellations == []


async def test_stopped_group_ignores_a_late_start_callback(
    runtime: SimpleNamespace,
) -> None:
    """Unloading must win over a ``started`` callback HA already queued.

    Validates: ``async_stop`` marks the group stopped, so a ``started`` listener
    fired afterwards must return without re-creating trackers.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.async_stop / _started
    Assertion: the subscription count stays at the pre-stop count after the
    late callback ran and the refresh tasks settled.
    """
    group = runtime.make_group()
    await group.async_start(OWN_ID, None)
    late_started = runtime.hass.bus.async_listen_once.call_args.args[1]
    await group.async_stop()

    late_started(None)
    await runtime.settle()

    assert len(runtime.subscriptions) == 2
    assert all(
        subscription.unsubscribe.called for subscription in runtime.subscriptions
    )


async def test_stop_while_started_awaits_cancelled_refresh(
    runtime: SimpleNamespace,
) -> None:
    """Stopping with a pending membership refresh must absorb its cancellation.

    Validates: ``async_stop`` cancels the refresh task and awaits it under
    ``suppress(CancelledError)``, so unloading never surfaces the cancellation.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.async_stop
    Assertion: no exception; the refresh task is done and no new tracker appeared.
    """
    group = runtime.make_group({CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.house"]}})
    runtime.states["light.house"] = state("off", entity_id=[LAMP])
    await group.async_start(OWN_ID, None)
    runtime.fire(
        "light.house", new=state("off", entity_id=[LAMP, "light.new"])
    )  # schedules a refresh task

    await group.async_stop()

    assert len(runtime.subscriptions) == 2
    assert runtime.subscriptions[-1].unsubscribe.called


async def test_stopped_group_discards_tracker_that_resolves_after_stop(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drop a tracker that Home Assistant installs while the group unloads.

    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    Assertion: the late tracker is removed without restarting the timer.
    """
    group = runtime.make_group()
    await group.async_start(OWN_ID, None)
    late_unsub = MagicMock()
    timers = runtime.timer.call_count

    async def resolve_late(*_args: object, **_kwargs: object) -> MagicMock:
        await group.async_stop()
        return late_unsub

    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime."
        "async_track_target_selector_state_change_event",
        resolve_late,
    )
    # Drive the refresh itself, without a background task that stop would cancel.
    await group._subscribe(CONF_PRESENCE)  # noqa: SLF001

    late_unsub.assert_called_once()
    assert runtime.timer.call_count == timers


async def test_restored_presence_holds_linger_when_sensor_now_reads_off(
    runtime: SimpleNamespace,
) -> None:
    """Presence restored as on must extend the deadline once the live sensor reads off.

    Validates: ``async_start`` restores ``presence_on`` from the entity attribute
    before the first presence resolution; the resolution then sees "off", and
    leaving presence extends the deadline instead of keeping the restored one.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.async_start / LingeringState.set_presence
    Assertion: ``presence_on`` is False and the deadline is ``now + delay``,
    not the restored (earlier) deadline.
    """
    restored = runtime.make_group()
    runtime.states[MOTION] = state("off")
    attributes = {"presence_on": True, "deadline": str(NOW + timedelta(seconds=5))}

    await restored.async_start(OWN_ID, state("on", **attributes))

    assert restored.state.presence_on is False
    assert restored.state.deadline == NOW + DELAY


async def test_restored_deadline_that_elapsed_while_down_is_dropped(
    runtime: SimpleNamespace,
) -> None:
    """A deadline already in the past at start must not resurrect occupancy.

    Validates: the deadline attribute is parsed and handed to ``restore``, which
    drops it when it is not in the future.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.async_start / LingeringState.restore
    Assertion: no deadline and occupancy off after start with no live presence.
    """
    restored = runtime.make_group()
    runtime.states[MOTION] = state("off")

    await restored.async_start(
        OWN_ID, state("on", presence_on=False, deadline=str(NOW - timedelta(seconds=5)))
    )

    assert restored.state.deadline is None
    assert restored.state.presence_on is False


async def test_tracker_resolution_is_logged_with_counts(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Each tracker resolution logs group, own entity id, field and watched count.

    Validates: the debug line written after HA ran the entity filter carries the
    resolved numbers, so a mis-resolving target is diagnosable from the log.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    Assertion: one line per field with the exact text, including the watched
    count (1 presence sensor, 1 lamp).
    """
    group = runtime.make_group()
    caplog.set_level(logging.DEBUG, logger="custom_components.occupancy_fusion")
    caplog.clear()

    await group.async_start(OWN_ID, None)

    assert caplog.messages == [
        f"Group Kitchen ({OWN_ID}): {CONF_PRESENCE} subscription resolved 1 entities",
        f"Group Kitchen ({OWN_ID}): {CONF_ACTIVITY_LIGHTS} subscription resolved 1 entities",
    ]


async def test_restore_tolerates_missing_deadline_attribute(
    runtime: SimpleNamespace,
) -> None:
    """A persisted state without a ``deadline`` attribute restores presence only.

    Validates: the deadline is parsed only when the attribute is a string, so
    an absent or non-string value must not reach ``dt_util.parse_datetime``.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup.async_start
    Assertion: no error; presence restores from the attribute and no deadline is set.
    """
    restored = runtime.make_group()
    runtime.states[MOTION] = state("on")

    await restored.async_start(OWN_ID, state("on", presence_on=True))

    assert restored.state.presence_on is True
    assert restored.state.deadline is None


async def test_empty_presence_target_clears_presence_without_tracker(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Clear restored presence when an empty target doesn't create a tracker."""
    group = runtime.make_group({}, presence={})
    caplog.set_level(logging.DEBUG, logger="custom_components.occupancy_fusion.runtime")
    caplog.clear()

    await group.async_start(OWN_ID, state("on", presence_on=True))

    assert runtime.subscriptions == []
    assert group.state.presence_on is False
    assert group.state.deadline == NOW + DELAY
    assert caplog.messages == [
        f"Group Kitchen ({OWN_ID}): {CONF_PRESENCE} subscription resolved 0 entities"
    ]


async def test_presence_refilter_that_drops_one_target_reads_the_remaining_state(
    runtime: SimpleNamespace, empty_entity_registry: MagicMock
) -> None:
    """A refilter that drops a feedback group must rebuild presence from the remaining sensors.

    Validates: when the counting set shrinks while the watched set is unchanged,
    the runtime snapshots ``hass.states`` for the entities that still count and
    updates presence from that snapshot (HA delivers no event for the dropped
    group's own state).
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    Assertion: presence turns on because the remaining sensor reads on, with no
    state-change event fired.
    """
    clean = "binary_sensor.clean_presence"
    runtime.states[PRESENCE_GROUP] = state("off", entity_id=[OWN_ID])
    runtime.states[clean] = state("off", entity_id=[MOTION])
    group = runtime.make_group({}, presence={"entity_id": [PRESENCE_GROUP, clean]})
    await group.async_start(OWN_ID, None)
    assert group.state.presence_on is False
    presence = runtime.subscriptions[-1]
    # Only the clean sensor reads on now, but no state-change event reaches the runtime yet.
    runtime.states[clean] = state("on", entity_id=[MOTION])

    empty_entity_registry.async_get.side_effect = {
        OWN_ID: SimpleNamespace(platform=DOMAIN)
    }.get
    assert presence.refilter() == {
        PRESENCE_GROUP,
        clean,
        OWN_ID,
        MOTION,
    }  # watched ids unchanged
    assert (
        group.state.presence_on is True
    )  # recomputed from the remaining sensor's live state


async def test_activity_refilter_cannot_turn_on_presence(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An already-on light joining the counting set cannot count as presence."""
    excluded = {LAMP}
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.async_extract_excluded_entity_ids",
        lambda *_: excluded,
    )
    group = runtime.group
    runtime.states[LAMP] = state("on")
    await group.async_start(OWN_ID, None)
    lights = next(sub for sub in runtime.subscriptions if sub.entities == {LAMP})

    excluded.clear()
    lights.refilter()

    assert group.state.presence_on is False


async def test_presence_target_resolving_to_nothing_watched_reports_presence_off(
    runtime: SimpleNamespace,
) -> None:
    """A presence target whose sensors all drop out must switch presence off at once.

    Validates: after the tracker is installed, a presence field with no watched
    entities pushes an empty presence update, so a restored ``presence_on`` or a
    stale deadline does not linger.
    Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._subscribe
    Assertion: presence turns off and the leaving edge starts a new deadline.
    """
    group = runtime.make_group({}, presence={"entity_id": ["light.not_a_sensor"]})
    await group.async_start(OWN_ID, state("on", presence_on=True))

    assert group.state.presence_on is False
    assert group.state.deadline == NOW + DELAY
