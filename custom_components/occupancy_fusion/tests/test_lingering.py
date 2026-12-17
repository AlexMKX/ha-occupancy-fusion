"""Unit tests for the pure lingering-occupancy deadline state machine.

Scope: every transition of :class:`custom_components.occupancy_fusion.lingering.LingeringState`
plus :func:`custom_components.occupancy_fusion.lingering.is_activity_transition`.
The module is HA-free, so these tests need no ``hass`` fixture and run fast.

Not covered here: platform wiring, entity ids, restore from HA storage
(covered by the integration tests added alongside the platforms).

Conventions: all timestamps are timezone-aware UTC; ``now`` is a fixed
instant so the tests never depend on the wall clock.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_lingering.py \
    ./ha-test-kit/run_unit.sh
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.occupancy_fusion.lingering import (
    LingeringState,
    is_activity_transition,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
DELAY = timedelta(minutes=10)


@pytest.fixture
def state() -> LingeringState:
    """Provide a fresh state with a 10-minute delay and nothing running."""
    return LingeringState(delay=DELAY)


def test_activity_without_presence_holds_for_delay(state: LingeringState) -> None:
    """A single activity grants exactly ``delay`` of occupancy, no longer.

    Validates: the deadline is ``now + delay`` at the moment of activity and
    the state is off at the deadline itself (strict ``deadline > now``).
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.activity / is_on
    Assertion: on at ``now + 9m59s``, off at ``now + 10m``.
    """
    state.activity(NOW)

    assert state.is_on(NOW + timedelta(minutes=9, seconds=59)) is True
    assert state.is_on(NOW + DELAY) is False


def test_presence_on_freezes_and_off_extends(state: LingeringState) -> None:
    """Presence holds occupancy without a deadline; leaving starts the countdown.

    Validates: while presence is on ``until`` is None (no countdown to show)
    even when a deadline is still stored, and occupancy does not expire; the
    ``True -> False`` transition extends.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.set_presence / until
    Assertion: ``until(NOW)`` is None while present; after leaving at ``NOW + 1h``
    the deadline is ``NOW + 1h + delay``.
    """
    state.set_presence(True, NOW)

    assert state.until(NOW) is None
    assert state.is_on(NOW + timedelta(hours=5)) is True

    state.set_presence(False, NOW + timedelta(hours=1))

    assert state.deadline == NOW + timedelta(hours=1) + DELAY

    # Presence back on: the stored deadline stays, but it is not shown.
    state.set_presence(True, NOW + timedelta(hours=1, minutes=1))
    assert state.deadline == NOW + timedelta(hours=1) + DELAY
    assert state.until(NOW + timedelta(hours=1, minutes=1)) is None


def test_never_shortens(state: LingeringState) -> None:
    """Turning things off or an early ping never pulls a deadline closer.

    Validates: global constraint "turning entities off never shortens or cancels
    a deadline". A ``True -> False`` presence transition at ``NOW + 6m`` would
    naively set ``NOW + 16m`` only if that is later than the existing
    ``NOW + 15m`` from activity at ``NOW + 5m``; a ping long before the
    deadline must leave it untouched.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState._extend / ping / set_presence
    Assertion: ``deadline == NOW + 16m`` after the transition; a ping at
    ``NOW + 1m`` against ``NOW + 30m`` leaves the deadline unchanged and
    reports ``False`` (nothing was extended).
    """
    state.activity(NOW + timedelta(minutes=5))
    state.set_presence(True, NOW + timedelta(minutes=6))
    state.set_presence(False, NOW + timedelta(minutes=6))

    assert state.deadline == NOW + timedelta(minutes=16)

    later = LingeringState(delay=DELAY)
    later.restore(deadline=NOW + timedelta(minutes=30), presence_on=False, now=NOW)
    assert later.ping(NOW + timedelta(minutes=1)) is False
    assert later.deadline == NOW + timedelta(minutes=30)


def test_set_presence_off_while_absent_keeps_deadline(state: LingeringState) -> None:
    """Repeated "absent" updates never move an existing deadline.

    Validates: only the ``True -> False`` edge extends. Presence tracking
    re-fires "absent" on every unrelated state change of a tracked entity; if
    each of those extended, occupancy would never expire while the sensors
    flap, and if each of those reset the deadline it could also shorten it.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.set_presence
    Assertion: the deadline stays at ``NOW + delay`` after ``set_presence(False,
    NOW + 2m)`` and ``set_presence(False, NOW + 5h)`` (both while already absent).
    """
    state.set_presence(True, NOW)
    state.set_presence(False, NOW)  # deadline = NOW + 10m

    state.set_presence(False, NOW + timedelta(minutes=2))
    assert state.deadline == NOW + DELAY

    state.set_presence(False, NOW + timedelta(hours=5))
    assert state.deadline == NOW + DELAY
    assert state.is_on(NOW + timedelta(hours=5)) is False


def test_ping_extends_only_running_countdown(state: LingeringState) -> None:
    """A ping re-arms a running countdown but never starts one.

    Validates: ``ping`` only matters when the deadline is already running
    (occupancy lingers while something still ticks); idle or present states
    are left alone so a stray ping cannot create occupancy from nothing.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.ping
    Assertion: idle -> False and ``deadline is None``; present -> False;
    countdown running -> True and ``deadline == ping_time + delay``.
    """
    ping_at = NOW + timedelta(minutes=3)

    assert state.ping(ping_at) is False
    assert state.deadline is None

    state.set_presence(True, NOW)
    assert state.ping(ping_at) is False
    assert state.deadline is None

    # Presence on again, but now with a live deadline in the store: still no.
    state.set_presence(False, NOW)  # deadline = NOW + 10m
    state.set_presence(True, NOW)
    assert state.ping(ping_at) is False
    assert state.deadline == NOW + DELAY

    # Countdown running (no presence): ping re-arms it from the ping time.
    state.set_presence(False, NOW)  # deadline = NOW + 10m
    assert state.ping(ping_at) is True
    assert state.deadline == ping_at + DELAY


def test_ping_reports_whether_deadline_moved(state: LingeringState) -> None:
    """``ping`` returns True only when it actually pushed the deadline later.

    Validates: the return value is what the runtime uses to decide whether
    anything changed (entity refresh, rescheduled expiry). A ping whose own
    ``now + delay`` is not later than the running deadline is a no-op and must
    report ``False`` for both the strictly-earlier and the exactly-equal case.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.ping / _extend
    Assertion: earlier candidate -> False, equal candidate -> False, later -> True;
    deadline untouched in the no-op cases.
    """
    state.activity(NOW)  # deadline = NOW + 10m

    # Candidate NOW+8m+10m = NOW+18m is later: extends.
    assert state.ping(NOW + timedelta(minutes=8)) is True
    assert state.deadline == NOW + timedelta(minutes=18)

    # Candidate NOW+5m+10m = NOW+15m is earlier than NOW+18m: no-op.
    assert state.ping(NOW + timedelta(minutes=5)) is False
    assert state.deadline == NOW + timedelta(minutes=18)

    # Candidate NOW+8m+10m = NOW+18m equals the deadline: still a no-op.
    assert state.ping(NOW + timedelta(minutes=8)) is False
    assert state.deadline == NOW + timedelta(minutes=18)


def test_ping_at_or_after_deadline_is_noop(state: LingeringState) -> None:
    """A ping at or after the deadline neither resurrects nor alters the state.

    Validates: once the countdown has reached its end the lingering window is
    over; a late ping must behave exactly like an idle ping (return ``False``,
    leave ``deadline`` as stored so ``expire`` can still clear it). Otherwise a
    late entity refresh would grant a fresh ``delay`` without any activity.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.ping
    Assertion: at the deadline -> False; after it -> False; ``deadline``
    unchanged and ``is_on`` False at both instants.
    """
    state.activity(NOW)  # deadline = NOW + 10m

    at_deadline = NOW + DELAY
    assert state.ping(at_deadline) is False
    assert state.deadline == at_deadline
    assert state.is_on(at_deadline) is False

    after = NOW + DELAY + timedelta(seconds=1)
    assert state.ping(after) is False
    assert state.deadline == at_deadline
    assert state.is_on(after) is False


def test_expire_before_deadline_keeps_it(state: LingeringState) -> None:
    """``expire`` called early must not cancel a deadline that is still ahead.

    Validates: global constraint "turning entities off never shortens or cancels
    a deadline". The expiry timer fires at ``state.deadline``; a mis-scheduled
    early callback must be harmless.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.expire
    Assertion: deadline unchanged and the state still on before the deadline.
    """
    state.activity(NOW)
    early = NOW + timedelta(minutes=1)

    state.expire(early)

    assert state.deadline == NOW + DELAY
    assert state.is_on(early) is True


def test_expire_clears_only_without_presence(state: LingeringState) -> None:
    """``expire`` forgets an elapsed deadline, but not while presence is on.

    Validates: a deadline that is already in the past is dropped once ``now``
    has passed it, unless presence keeps the state on (the deadline is then
    irrelevant but must not flip ``is_on``).
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.expire / is_on
    Assertion: with presence on an elapsed deadline is kept and ``is_on`` stays
    True; without presence ``expire`` at/after the deadline clears it and the
    state is off.
    """
    state.set_presence(True, NOW)
    state.set_presence(False, NOW)  # deadline = NOW + 10m
    state.set_presence(True, NOW)
    late = NOW + timedelta(hours=1)

    state.expire(late)

    assert state.deadline == NOW + DELAY
    assert state.is_on(late) is True

    # Without presence the same elapsed deadline is dropped. Presence is
    # cleared while the deadline is still ahead (so leaving does not extend),
    # then time moves past it.
    state.set_presence(False, NOW)
    assert state.deadline == NOW + DELAY
    state.expire(NOW + DELAY)
    assert state.deadline is None
    assert state.is_on(NOW + DELAY) is False


def test_restore_future_deadline_kept_past_dropped(state: LingeringState) -> None:
    """Restore keeps a deadline only while it is still in the future.

    Validates: after a restart the persisted deadline is reused as-is if later
    than ``now``; an elapsed one is discarded so occupancy does not resurrect.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.restore
    Assertion: future deadline kept; past deadline becomes None.
    """
    state.restore(deadline=NOW + timedelta(minutes=5), presence_on=False, now=NOW)
    assert state.deadline == NOW + timedelta(minutes=5)
    assert state.is_on(NOW) is True

    for elapsed in (NOW - timedelta(minutes=5), NOW):
        state.restore(deadline=elapsed, presence_on=False, now=NOW)
        assert state.deadline is None
        assert state.is_on(NOW) is False


def test_restore_presence_then_absent_starts_countdown(state: LingeringState) -> None:
    """A restored "present" state still starts the countdown when presence drops.

    Validates: ``restore`` sets ``presence_on`` so the later ``True -> False``
    transition is recognised and extends.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.restore / set_presence
    Assertion: ``deadline == now + delay`` after ``set_presence(False, now)``.
    """
    state.restore(deadline=None, presence_on=True, now=NOW)

    state.set_presence(False, NOW)

    assert state.deadline == NOW + DELAY


def test_seed_grants_delay(state: LingeringState) -> None:
    """First start grants one delay without relying on available activity states.

    Validates: first start must protect lamps whose state arrives after startup.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.seed
    Assertion: ``deadline == now + delay`` and the state is on.
    """
    state.seed(now=NOW)

    assert state.deadline == NOW + DELAY
    assert state.is_on(NOW) is True


def test_unavailable_to_on_is_not_activity() -> None:
    """Only a real ``off -> on`` edge counts as activity.

    Validates: global constraint "activity = transition with old state exactly
    ``off`` and new state ``on``". A sensor recovering from ``unavailable`` /
    ``unknown`` (or appearing for the first time) reports ``on`` without motion
    having happened, so it must not re-arm the deadline.
    Code: custom_components/occupancy_fusion/lingering.py::is_activity_transition
    Assertion: ``unavailable/unknown/None -> on`` are False; ``off -> on`` is True;
    ``off -> off`` / ``off -> unavailable`` / ``off -> None`` are False too (both
    sides of the edge must match exactly).
    """
    assert is_activity_transition("unavailable", "on") is False
    assert is_activity_transition(None, "on") is False
    assert is_activity_transition("unknown", "on") is False
    assert is_activity_transition("off", "on") is True
    assert is_activity_transition("on", "on") is False
    assert is_activity_transition("off", "off") is False
    assert is_activity_transition("off", "unavailable") is False
    assert is_activity_transition("off", None) is False


def test_presence_unavailable_starts_countdown(state: LingeringState) -> None:
    """Presence going ``unavailable`` is treated as absent and starts the countdown.

    Validates: the runtime passes ``False`` for anything but state ``on``, so a
    present person whose sensor drops out must not keep occupancy on forever.
    Code: custom_components/occupancy_fusion/lingering.py::LingeringState.set_presence
    Assertion: after ``set_presence(True)`` then ``set_presence(False)`` the
    countdown is running and ``until`` returns the deadline.
    """
    state.set_presence(True, NOW)

    state.set_presence(False, NOW)

    assert state.is_on(NOW) is True
    assert state.until(NOW) == NOW + DELAY
