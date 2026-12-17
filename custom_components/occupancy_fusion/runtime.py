"""Home Assistant target tracking and deadline scheduling for one group."""

from __future__ import annotations

import logging
from asyncio import CancelledError, Task
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from homeassistant.const import ATTR_DEVICE_CLASS, STATE_ON
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.target import (
    TargetSelection,
    TargetStateChangedData,
    async_extract_excluded_entity_ids,
    async_track_target_selector_state_change_event,
)
from homeassistant.util import dt as dt_util

from .const import ACTIVITY_DOMAINS, CONF_PRESENCE, DOMAIN, PRESENCE_DEVICE_CLASSES
from .lingering import LingeringState, is_activity_transition

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime, timedelta

    from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)


def expand_group_targets(
    hass: HomeAssistant, entity_ids: list[str], *, visited: set[str] | None = None
) -> list[str]:
    """Recursively expand any group-like targets to their leaves.

    A list or tuple ``entity_id`` attribute identifies a group, including
    an empty group (which contributes no leaves). Missing entities and
    entities without that attribute remain leaves for late-load tracking.

    Results are de-duplicated while preserving first-seen order. Cycles
    are broken via a ``visited`` set, so ``light.a -> light.b ->
    light.a`` terminates without recursion.

    Tracking leaves catches activity when another member turns on without
    changing the aggregate group's state. Pass an empty ``visited`` set to
    retain every reachable ID, even if it is temporarily missing or unavailable.
    """
    seen: list[str] = []
    visited = set() if visited is None else visited

    def _walk(eid: str) -> None:
        if eid in visited:
            return
        visited.add(eid)

        state = hass.states.get(eid)
        if state is None or not isinstance(
            children := state.attributes.get("entity_id"), list | tuple
        ):
            seen.append(eid)
            return

        for child in children:
            if isinstance(child, str):
                _walk(child)

    for entity_id in entity_ids:
        _walk(entity_id)
    return seen


# Keep the separate activity and presence policies with their shared API.
def tracked_entities(  # noqa: C901, PLR0913
    hass: HomeAssistant,
    entities: set[str],
    *,
    field: str,
    selection: ConfigType,
    watched: set[str] | None = None,
    feedback_groups: set[str] | None = None,
) -> set[str]:
    """Return counting targets separately from IDs watched for membership changes."""
    if field != CONF_PRESENCE:
        leaves = set(expand_group_targets(hass, sorted(entities), visited=watched))
        excluded = async_extract_excluded_entity_ids(hass, TargetSelection(selection))
        domain = ACTIVITY_DOMAINS[field]
        return {eid for eid in leaves - excluded if eid.startswith(f"{domain}.")}

    registry = er.async_get(hass)
    explicit = TargetSelection(selection).entity_ids
    presence: set[str] = set()
    for entity_id in entities:
        if not entity_id.startswith("binary_sensor."):
            continue
        entry = registry.async_get(entity_id)
        if entry is not None and entry.platform == DOMAIN:
            continue
        if entity_id not in explicit:
            if entry is not None:
                device_class = entry.device_class or entry.original_device_class
            elif state := hass.states.get(entity_id):
                device_class = state.attributes.get(ATTR_DEVICE_CLASS)
            else:
                continue
            if (
                not isinstance(device_class, str)
                or device_class not in PRESENCE_DEVICE_CLASSES
            ):
                continue

        members: set[str] = set()
        expand_group_targets(hass, [entity_id], visited=members)
        if watched is not None:
            watched.update(members)
        if any(
            (member := registry.async_get(eid)) is not None
            and member.platform == DOMAIN
            for eid in members - {entity_id}
        ):
            if feedback_groups is not None:
                feedback_groups.add(entity_id)
            continue
        presence.add(entity_id)
    return presence


class LingeringGroup:
    """Own target subscriptions, one expiry timer, and the pure occupancy state."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        name: str,
        presence: ConfigType,
        activity: Mapping[str, ConfigType],
        delay: timedelta,
    ) -> None:
        """Create an inactive group; its occupancy entity supplies restore state."""
        self.hass = hass
        self.name = name
        self.state = LingeringState(delay)
        self._selections = {CONF_PRESENCE: presence, **activity}
        self._subscriptions: dict[str, Callable[[], None]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._own_entity_id: str | None = None
        self._timer_unsub: Callable[[], None] | None = None
        self._startup_unsub: Callable[[], None] | None = None
        self._refresh_tasks: dict[str, Task[None]] = {}
        self._stopped = True

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to state changes; return the unsubscribe callback."""
        self._listeners.append(cb)
        return partial(self._listeners.remove, cb)

    async def async_start(self, own_entity_id: str, last_state: State | None) -> None:
        """Restore the deadline, resolve current presence, and start tracking."""
        self._stopped = False
        self._own_entity_id = own_entity_id
        now = dt_util.utcnow()
        if last_state is not None:
            raw = last_state.attributes.get("deadline")
            self.state.restore(
                deadline=dt_util.parse_datetime(raw) if isinstance(raw, str) else None,
                presence_on=last_state.attributes.get("presence_on") is True,
                now=now,
            )
        for field in self._selections:
            await self._subscribe(field)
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
        for unsub in self._subscriptions.values():
            unsub()
        self._subscriptions.clear()
        for task in self._refresh_tasks.values():
            task.cancel()
        for task in self._refresh_tasks.values():
            with suppress(CancelledError):
                await task
        self._refresh_tasks.clear()
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None

    async def _started(self, _hass: HomeAssistant) -> None:
        self._startup_unsub = None
        if self._stopped:
            return
        for field in self._selections:
            await self._subscribe(field)

    # Keep callback setup and the tracker handoff together to preserve their order.
    async def _subscribe(self, field: str) -> None:  # noqa: C901
        if self._stopped:
            return
        selection = self._selections[field]
        presence = field == CONF_PRESENCE
        if not TargetSelection(selection).has_any_target:
            if unsub := self._subscriptions.pop(field, None):
                unsub()
            _LOGGER.debug(
                "Group %s (%s): %s subscription resolved 0 entities",
                self.name,
                self._own_entity_id,
                field,
            )
            if presence:
                self._presence_updated(set(), {})
            return

        counted_entities: set[str] = set()
        watched_entities: set[str] = set()
        warned_feedback: set[str] = set()

        def entity_filter(entities: set[str]) -> set[str]:
            nonlocal watched_entities
            watched: set[str] = set()
            feedback: set[str] = set()
            result = tracked_entities(
                self.hass,
                entities,
                field=field,
                selection=selection,
                watched=watched,
                feedback_groups=feedback,
            )
            for entity_id in sorted(feedback - warned_feedback):
                _LOGGER.warning(
                    "Group %s: ignoring presence target %s because it contains an %s entity",
                    self.name,
                    entity_id,
                    DOMAIN,
                )
            warned_feedback.update(feedback)
            # HA skips on_entities_update if only which watched entities count as presence changed.
            if presence and watched == watched_entities and result != counted_entities:
                self._presence_updated(
                    result, {eid: self.hass.states.get(eid) for eid in result}
                )
            counted_entities.clear()
            counted_entities.update(result)
            watched_entities = watched
            _LOGGER.debug(
                "Group %s (%s): %s subscription resolved %d entities",
                self.name,
                self._own_entity_id,
                field,
                len(watched),
            )
            return watched

        @callback
        def on_entities_update(
            _added: set[str], _removed: set[str], states: Mapping[str, State | None]
        ) -> None:
            self._presence_updated(counted_entities, states)

        unsub = await async_track_target_selector_state_change_event(
            self.hass,
            selection,
            partial(self._presence_changed, counted_entities)
            if presence
            else partial(self._activity_changed, field, counted_entities),
            entity_filter=entity_filter,
            on_entities_update=on_entities_update if presence else None,
        )
        if self._stopped:
            unsub()
            return
        # Keep HA's shared listener alive until the replacement can receive queued events.
        previous_unsub = self._subscriptions.get(field)
        self._subscriptions[field] = unsub
        if previous_unsub:
            previous_unsub()
        if presence and not watched_entities:
            self._presence_updated(set(), {})

    @callback
    def _presence_updated(
        self, entities: set[str], states: Mapping[str, State | None]
    ) -> None:
        self.state.set_presence(
            any(
                (state := states.get(eid)) is not None and state.state == STATE_ON
                for eid in entities
            ),
            dt_util.utcnow(),
        )
        self._changed()

    @callback
    def _presence_changed(
        self, entities: set[str], data: TargetStateChangedData
    ) -> None:
        event = data.state_change_event.data
        old, new = event["old_state"], event["new_state"]
        if (
            self._refresh_on_membership_change(CONF_PRESENCE, old, new)
            or event["entity_id"] not in entities
        ):
            return
        if (old is not None and old.state == STATE_ON) != (
            new is not None and new.state == STATE_ON
        ):
            _LOGGER.debug(
                "Group %s: presence %s %s -> %s",
                self.name,
                event["entity_id"],
                old.state if old else None,
                new.state if new else None,
            )
        self._presence_updated(entities, data.targeted_entity_states)

    @callback
    def _activity_changed(
        self, field: str, entities: set[str], data: TargetStateChangedData
    ) -> None:
        event = data.state_change_event.data
        old, new = event["old_state"], event["new_state"]
        self._refresh_on_membership_change(field, old, new)
        if event["entity_id"] not in entities:
            return
        is_group = any(
            state is not None
            and isinstance(state.attributes.get("entity_id"), list | tuple)
            for state in (old, new)
        )
        if not is_group and is_activity_transition(
            old.state if old else None, new.state if new else None
        ):
            _LOGGER.debug(
                "Group %s: activity accepted from %s", self.name, event["entity_id"]
            )
            self.state.activity(dt_util.utcnow())
            self._changed()

    @callback
    def _refresh_on_membership_change(
        self, field: str, old: State | None, new: State | None
    ) -> bool:
        membership_changed = (old.attributes.get("entity_id") if old else None) != (
            new.attributes.get("entity_id") if new else None
        )
        if membership_changed and (
            (task := self._refresh_tasks.get(field)) is None or task.done()
        ):
            self._refresh_tasks[field] = self.hass.async_create_task(
                self._subscribe(field)
            )
        return membership_changed

    @callback
    def ping(self) -> None:
        """Extend only an already-running countdown while presence is off."""
        if self.state.ping(dt_util.utcnow()):
            self._changed()

    @callback
    def _expire(self, now: datetime) -> None:
        self._timer_unsub = None
        _LOGGER.debug(
            "Group %s (%s): deadline reached at %s", self.name, self._own_entity_id, now
        )
        self.state.expire(now)
        self._changed()

    @callback
    def _changed(self) -> None:
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None
        deadline = self.state.deadline
        # A frozen, elapsed deadline must not repeatedly schedule itself in the past.
        if deadline is not None and (
            not self.state.presence_on or deadline > dt_util.utcnow()
        ):
            self._timer_unsub = async_track_point_in_utc_time(
                self.hass, self._expire, deadline
            )
        for listener in tuple(self._listeners):
            listener()
