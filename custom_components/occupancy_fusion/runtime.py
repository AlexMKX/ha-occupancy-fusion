"""Home Assistant target tracking and deadline scheduling for one group."""

from __future__ import annotations

import logging
from asyncio import CancelledError, Task
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial

from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.target import (
    TargetSelection,
    TargetStateChangedData,
    async_extract_excluded_entity_ids,
    async_track_target_selector_state_change_event,
)
from homeassistant.util import dt as dt_util

from .lingering import LingeringState, is_activity_transition

_LOGGER = logging.getLogger(__name__)


def expand_group_targets(hass, entity_ids: list[str]) -> list[str]:
    """Recursively expand any group-like targets to their leaves.

    A list or tuple ``entity_id`` attribute identifies a group, including
    an empty group (which contributes no leaves). Missing entities and
    entities without that attribute remain leaves for late-load tracking.

    Results are de-duplicated while preserving first-seen order. Cycles
    are broken via a ``visited`` set, so ``light.a -> light.b ->
    light.a`` terminates without recursion.

    Tracking leaves catches activity when another member turns on without
    changing the aggregate group's state.
    """
    seen: list[str] = []
    seen_set: set[str] = set()
    visited: set[str] = set()

    def _walk(eid: str) -> None:
        if eid in visited:
            return
        visited.add(eid)

        state = hass.states.get(eid)
        is_group = False
        children: list[str] = []
        if state is not None:
            attr = getattr(state, "attributes", {}) or {}
            raw = attr.get("entity_id")
            if isinstance(raw, list | tuple):
                # State has an entity_id sequence attribute -> treat as group,
                # even if the sequence is empty. An empty group has no leaves;
                # it is NOT a self-leaf.
                is_group = True
                children = [c for c in raw if isinstance(c, str)]

        if not is_group:
            # Not a group (or late-loaded entity): treat as a leaf.
            if eid not in seen_set:
                seen.append(eid)
                seen_set.add(eid)
            return

        # Group with possibly empty member list. Recurse into children;
        # if children is empty, the group contributes no leaves.
        for child in children:
            _walk(child)

    for entity_id in entity_ids:
        _walk(entity_id)
    return seen


def tracked_entities(
    hass: HomeAssistant, entities: set[str], *, selection: dict, own_entity_id: str | None, presence: bool
) -> set[str]:
    """Filter presence or expand activity without reintroducing excluded leaves."""
    if presence:
        return {eid for eid in entities if eid.startswith("binary_sensor.") and eid != own_entity_id}
    # shortcut: nested intermediate group membership is not tracked; upgrade when nested groups are used.
    expanded = entities | set(expand_group_targets(hass, sorted(entities)))
    return expanded - async_extract_excluded_entity_ids(hass, TargetSelection(selection)) - {own_entity_id}


class LingeringGroup:
    """Own target subscriptions, one expiry timer, and the pure occupancy state."""

    def __init__(self, hass: HomeAssistant, *, name: str, presence: dict, activity: dict, delay: timedelta) -> None:
        """Create an inactive group; its occupancy entity supplies restore state."""
        self.hass = hass
        self.name = name
        self.state = LingeringState(delay)
        self._selections = {True: presence, False: activity}
        self._entities: dict[bool, set[str]] = {True: set(), False: set()}
        self._subscriptions: dict[bool, Callable[[], None]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._own_entity_id: str | None = None
        self._timer_unsub: Callable[[], None] | None = None
        self._startup_unsub: Callable[[], None] | None = None
        self._refresh_task: Task[None] | None = None
        self._stopped = True

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to state changes; return the unsubscribe callback."""
        self._listeners.append(cb)
        return partial(self._listeners.remove, cb)

    async def async_start(self, own_entity_id: str, last_state: State | None) -> None:
        """Restore the deadline, resolve current presence, and start tracking."""
        self._stopped = False
        # shortcut: self-exclusion uses the start-time entity id; revisit before HA 2027.11 removes rename re-add.
        self._own_entity_id = own_entity_id
        now = dt_util.utcnow()
        if last_state is not None:
            raw = last_state.attributes.get("deadline")
            self.state.restore(
                deadline=dt_util.parse_datetime(raw) if isinstance(raw, str) else None,
                presence_on=last_state.attributes.get("presence_on") is True,
                now=now,
            )
        await self._subscribe(True)
        await self._subscribe(False)
        if last_state is None:
            self.state.seed(now=now)
        self._changed()
        self._startup_unsub = async_at_started(self.hass, self._started)

    async def async_stop(self) -> None:
        """Cancel all subscriptions, pending refresh work, and the expiry timer."""
        self._stopped = True
        if self._startup_unsub:
            self._startup_unsub()
            self._startup_unsub = None
        if self._refresh_task:
            self._refresh_task.cancel()
            with suppress(CancelledError):
                await self._refresh_task
            self._refresh_task = None
        for unsub in self._subscriptions.values():
            unsub()
        self._subscriptions.clear()
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None

    async def _started(self, _hass: HomeAssistant) -> None:
        self._startup_unsub = None
        if self._stopped:
            return
        await self._subscribe(True)
        await self._subscribe(False)

    async def _subscribe(self, presence: bool) -> None:
        if self._stopped:
            return
        if unsub := self._subscriptions.pop(presence, None):
            unsub()
        selection = self._selections[presence]
        if not TargetSelection(selection).has_any_target:
            _LOGGER.debug(
                "Group %s (%s): %s subscription resolved 0 entities",
                self.name,
                self._own_entity_id,
                "presence" if presence else "activity",
            )
            if presence:
                self._presence_updated(set(), set(), {})
            return

        def entity_filter(entities: set[str]) -> set[str]:
            result = tracked_entities(
                self.hass, entities, selection=selection, own_entity_id=self._own_entity_id, presence=presence
            )
            self._entities[presence] = result
            _LOGGER.debug(
                "Group %s (%s): %s subscription resolved %d entities",
                self.name,
                self._own_entity_id,
                "presence" if presence else "activity",
                len(result),
            )
            return result

        unsub = await async_track_target_selector_state_change_event(
            self.hass,
            selection,
            self._presence_changed if presence else self._activity_changed,
            entity_filter=entity_filter,
            on_entities_update=self._presence_updated if presence else None,
        )
        if self._stopped:
            unsub()
        else:
            self._subscriptions[presence] = unsub
        if presence and not self._entities[True]:
            self._presence_updated(set(), set(), {})

    @callback
    def _presence_updated(self, _added: set[str], _removed: set[str], states: Mapping[str, State | None]) -> None:
        self.state.set_presence(
            any(state is not None and state.state == STATE_ON for state in states.values()), dt_util.utcnow()
        )
        self._changed()

    @callback
    def _presence_changed(self, data: TargetStateChangedData) -> None:
        event = data.state_change_event.data
        old, new = event["old_state"], event["new_state"]
        if (old is not None and old.state == STATE_ON) != (new is not None and new.state == STATE_ON):
            _LOGGER.debug(
                "Group %s: presence %s %s -> %s",
                self.name,
                event["entity_id"],
                old.state if old else None,
                new.state if new else None,
            )
        self._presence_updated(set(), set(), data.targeted_entity_states)

    @callback
    def _activity_changed(self, data: TargetStateChangedData) -> None:
        event = data.state_change_event.data
        old, new = event["old_state"], event["new_state"]
        is_group = any(
            state is not None and isinstance(state.attributes.get("entity_id"), list | tuple) for state in (old, new)
        )
        if not is_group and is_activity_transition(old.state if old else None, new.state if new else None):
            _LOGGER.debug("Group %s: activity accepted from %s", self.name, event["entity_id"])
            self.state.activity(dt_util.utcnow())
            self._changed()
        membership_changed = (old.attributes.get("entity_id") if old else None) != (
            new.attributes.get("entity_id") if new else None
        )
        if membership_changed and (self._refresh_task is None or self._refresh_task.done()):
            self._refresh_task = self.hass.async_create_task(self._subscribe(False))

    @callback
    def ping(self) -> None:
        """Extend only an already-running countdown while presence is off."""
        if self.state.ping(dt_util.utcnow()):
            self._changed()

    @callback
    def _expire(self, now: datetime) -> None:
        self._timer_unsub = None
        _LOGGER.debug("Group %s (%s): deadline reached at %s", self.name, self._own_entity_id, now)
        self.state.expire(now)
        self._changed()

    @callback
    def _changed(self) -> None:
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None
        deadline = self.state.deadline
        # A frozen, elapsed deadline must not repeatedly schedule itself in the past.
        if deadline is not None and (not self.state.presence_on or deadline > dt_util.utcnow()):
            self._timer_unsub = async_track_point_in_utc_time(self.hass, self._expire, deadline)
        for listener in tuple(self._listeners):
            listener()
