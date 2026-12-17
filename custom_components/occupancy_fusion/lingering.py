"""Pure lingering-occupancy deadline state machine for the Occupancy Fusion integration.

This module is deliberately free of any ``homeassistant`` import so the
occupancy rules can be unit-tested (and reasoned about) in isolation. The
HA-facing runtime in :mod:`custom_components.occupancy_fusion.runtime`
owns the tracking and feeds every state change into :class:`LingeringState`
with the current time; it never computes a deadline itself.

Invariants
----------
- Occupancy is on while presence is on, or while a deadline is still in the
  future (``deadline > now``).
- After the unconditional first-run seed, only presence going ``on -> off``
  and activity grant a deadline, and both
  only ever *extend* it: a deadline is never shortened or cancelled, so
  turning entities off can only make occupancy last longer, never less.
- Activity is a state transition whose old state is exactly ``"off"`` and
  whose new state is ``"on"``; a sensor recovering from ``unavailable`` or
  ``unknown`` (or appearing for the first time) is not activity.

All datetimes are timezone-aware; callers pass ``now`` in so the rules are
deterministic and testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime, timedelta


def is_activity_transition(old_state: str | None, new_state: str | None) -> bool:
    """Return whether a state change is activity.

    Only ``"off" -> "on"`` counts: ``old_state`` must be exactly ``"off"``.
    A sensor that reports ``"on"`` after ``"unavailable"`` / ``"unknown"`` or
    on its first appearance (``old_state is None``) has not necessarily seen
    motion, so it must not re-arm the deadline.
    """
    return old_state == "off" and new_state == "on"


@dataclass
class LingeringState:
    """Deadline-based occupancy for one group.

    ``delay`` is how long occupancy lingers after the last presence/activity
    event; ``presence_on`` mirrors "any presence sensor is on"; ``deadline``
    is the instant the lingering countdown ends (``None`` when nothing runs).
    """

    delay: timedelta
    presence_on: bool = False
    deadline: datetime | None = None

    def is_on(self, now: datetime) -> bool:
        """Return whether occupancy is on at ``now``."""
        return self.presence_on or (self.deadline is not None and self.deadline > now)

    def until(self, now: datetime) -> datetime | None:
        """Return the running deadline, or ``None`` when no countdown is shown.

        While presence is on there is no countdown to display, even if a
        deadline is still stored, so ``None`` is returned.
        """
        if self.presence_on or not self.is_on(now):
            return None
        return self.deadline

    def _extend(self, now: datetime) -> bool:
        """Move the deadline to ``now + delay`` unless a later one is running.

        Return whether the deadline actually moved (so callers never report an
        extension that did not happen).
        """
        candidate = now + self.delay
        if self.deadline is not None and candidate <= self.deadline:
            return False
        self.deadline = candidate
        return True

    def set_presence(self, on: bool, now: datetime) -> None:  # noqa: FBT001 -- reads as the stored flag
        """Record the presence state; leaving (``True -> False``) extends."""
        if self.presence_on and not on:
            self._extend(now)
        self.presence_on = on

    def activity(self, now: datetime) -> None:
        """Record activity: extends the deadline."""
        self._extend(now)

    def ping(self, now: datetime) -> bool:
        """Extend a running countdown; return whether the deadline actually moved.

        A ping never starts occupancy from nothing: with no deadline, while
        presence is on, or once the deadline has been reached, it is a no-op
        and returns ``False``. It also returns ``False`` when the deadline is
        already at or beyond ``now + delay``, since nothing was extended.
        """
        if self.presence_on or self.deadline is None or self.deadline <= now:
            return False
        return self._extend(now)

    def expire(self, now: datetime) -> None:
        """Forget an elapsed deadline so occupancy turns off.

        Never clears it while presence is on: the deadline is irrelevant then
        and is kept as-is.
        """
        if not self.presence_on and self.deadline is not None and self.deadline <= now:
            self.deadline = None

    def restore(
        self, *, deadline: datetime | None, presence_on: bool, now: datetime
    ) -> None:
        """Restore a persisted state after a restart.

        A deadline is kept only if it is still in the future, so occupancy
        that already elapsed while HA was down does not resurrect.
        """
        self.deadline = deadline if deadline is not None and deadline > now else None
        self.presence_on = presence_on

    def seed(self, *, now: datetime) -> None:
        """Initialise when no previous state exists (first start).

        Grant one delay unconditionally: activity states can arrive after
        startup (for example, non-retained MQTT states after the birth message).
        """
        self._extend(now)
