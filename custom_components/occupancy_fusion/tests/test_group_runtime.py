"""HA glue contracts with real deadline logic and mocked HA subscription boundaries."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.core import CoreState

from custom_components.occupancy_fusion.binary_sensor import LingeringOccupancySensor
from custom_components.occupancy_fusion.runtime import LingeringGroup

NOW = datetime(2026, 12, 17, tzinfo=UTC)
DELAY = timedelta(seconds=60)
OWN_ID = "binary_sensor.kitchen_lingering_occupancy"


def state(value, **attributes):
    """Represent only the HA state fields consumed by the runtime."""
    return SimpleNamespace(state=value, attributes=attributes)


@pytest.fixture
async def runtime(hass, monkeypatch):
    """Keep time controlled while exercising filters and snapshot callbacks."""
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
        entities = entity_filter(set(selection["entity_id"]))
        snapshot = {eid: states.get(eid) for eid in entities}
        unsub = MagicMock()
        subscriptions.append(SimpleNamespace(action=action, entities=entities, unsubscribe=unsub))
        if on_entities_update:
            on_entities_update(entities, set(), snapshot)
        return unsub

    def run_job(job, *args):
        task = asyncio.create_task(job.target(*args))
        tasks.append(task)
        return task

    async def started():
        hass.state = CoreState.running
        listener = hass.bus.async_listen_once.call_args.args[1]
        listener(None)
        if tasks:
            await asyncio.gather(*tasks)

    def make_group():
        group = LingeringGroup(
            hass,
            name="Kitchen",
            presence={"entity_id": ["binary_sensor.motion"]},
            activity={"entity_id": ["light.lamp"]},
            delay=DELAY,
        )
        groups.append(group)
        return group

    def activity(*, old=None, new=None):
        subscription = next(sub for sub in reversed(subscriptions) if "light.lamp" in sub.entities)
        subscription.action(
            SimpleNamespace(
                state_change_event=SimpleNamespace(
                    data={
                        "entity_id": "light.lamp",
                        "old_state": old if old is not None else state("off"),
                        "new_state": new if new is not None else state("on"),
                    }
                )
            )
        )

    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.dt_util.utcnow", lambda: clock[0])
    monkeypatch.setattr(
        "custom_components.occupancy_fusion.runtime.async_track_target_selector_state_change_event", track
    )
    monkeypatch.setattr("custom_components.occupancy_fusion.runtime.async_track_point_in_utc_time", timer)
    hass.async_run_hass_job.side_effect = run_job
    hass.async_create_task.side_effect = asyncio.create_task
    yield SimpleNamespace(
        group=make_group(),
        make_group=make_group,
        clock=clock,
        states=states,
        subscriptions=subscriptions,
        timer=timer,
        timer_cancellations=timer_cancellations,
        started=started,
        activity=activity,
        hass=hass,
    )
    for group in groups:
        await group.async_stop()


@pytest.mark.parametrize("presence_on", [False, True])
async def test_occupancy_attributes_restore_exact_deadline_and_presence(runtime, presence_on):
    """Persisted entity attributes must round-trip through the runtime's parser."""
    original = runtime.group
    original.state.activity(NOW)
    original.state.set_presence(presence_on, NOW)
    sensor = LingeringOccupancySensor(original, "subentry")
    restored = runtime.make_group()
    runtime.states["binary_sensor.motion"] = state("on" if presence_on else "off")

    await restored.async_start(OWN_ID, state(sensor.state, **sensor.extra_state_attributes))

    assert restored.state.deadline == original.state.deadline
    assert restored.state.presence_on is presence_on
    runtime.clock[0] += timedelta(seconds=30)
    runtime.states["light.lamp"] = state("on")
    await runtime.started()
    assert restored.state.deadline == original.state.deadline


@pytest.mark.parametrize("initial_activity", [None, "unknown", "off", "on"])
async def test_first_run_seeds_before_late_activity_arrives(runtime, initial_activity):
    """No saved state grants one delay even before MQTT republishes after STARTED."""
    if initial_activity is not None:
        runtime.states["light.lamp"] = state(initial_activity)
    await runtime.group.async_start(OWN_ID, None)
    assert runtime.group.state.deadline == NOW + DELAY
    runtime.clock[0] += timedelta(seconds=30)

    await runtime.started()

    runtime.states["light.lamp"] = state("on")
    assert runtime.group.state.deadline == NOW + DELAY
    assert LingeringOccupancySensor(runtime.group, "subentry").is_on is True


@pytest.mark.parametrize("group_side", ["old", "new", "both"])
@pytest.mark.parametrize("members", [[], ["light.member"], ("light.member",)])
async def test_group_edges_do_not_extend_restored_deadline(runtime, group_side, members):
    """Aggregate off/on edges must not bypass leaf excludes or extend on reconnect."""
    await runtime.group.async_start(OWN_ID, state("on", deadline=(NOW + DELAY).isoformat(), presence_on=False))
    runtime.clock[0] += timedelta(seconds=30)

    runtime.activity(
        old=state("off", **({"entity_id": members} if group_side in ("old", "both") else {})),
        new=state("on", **({"entity_id": members} if group_side in ("new", "both") else {})),
    )

    assert runtime.group.state.deadline == NOW + DELAY


async def test_setup_during_starting_waits_for_started(runtime):
    """HA considers starting 'is_running', but late entities still need resolution."""
    runtime.hass.state = CoreState.starting
    runtime.hass.is_running = True
    await runtime.group.async_start(OWN_ID, None)
    runtime.states["light.lamp"] = state("on")

    await runtime.started()

    assert runtime.group.state.deadline == NOW + DELAY


async def test_activity_schedules_expiry_and_firing_it_clears_occupancy(runtime):
    """The timer must use the state machine deadline and clear its entity on expiry."""
    await runtime.group.async_start(OWN_ID, None)
    runtime.activity()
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
    runtime.states["binary_sensor.motion"] = state("on")
    await runtime.group.async_start(OWN_ID, None)
    runtime.activity()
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
    runtime.activity()
    runtime.clock[0] += timedelta(seconds=30)

    await LingeringOccupancySensor(runtime.group, "subentry").async_ping()

    assert runtime.group.state.deadline == runtime.clock[0] + DELAY
    assert runtime.timer.call_args.args[2] == runtime.group.state.deadline


async def test_stop_cancels_timer_trackers_and_start_listener(runtime):
    """Unloading before startup must not leave callbacks that can revive the group."""
    await runtime.group.async_start(OWN_ID, None)
    runtime.activity()
    timer_unsub = runtime.timer_cancellations[-1]

    await runtime.group.async_stop()

    timer_unsub.assert_called_once()
    assert runtime.subscriptions
    for subscription in runtime.subscriptions:
        subscription.unsubscribe.assert_called_once()
    runtime.hass.bus.async_listen_once.return_value.assert_called_once()
