"""End-to-end tests for the occupancy_fusion lingering-occupancy integration.

Scope: the three primitives of a group (``binary_sensor.<slug>_lingering_occupancy``,
``sensor.<slug>_lingering_until``, ``occupancy_fusion.ping``) and group storage
via services, the ``group`` subentry flow and Configure on a real Home Assistant
in Docker.

Not covered here: the pure deadline rules (``test_lingering.py``), target
resolution edge cases (``test_tracked_entities.py``).

Conventions
-----------
- Every group uses ``DELAY`` (5 s, ``conftest_e2e.DELAY``); ``presence`` is
  ``binary_sensor.test_motion`` driven by ``input_boolean.test_motion_state``,
  activity lights and switches are templates driven by input booleans.
- The ``ha`` fixture removes every group before each test, and group changes
  reload the config entry, so each test first waits for the entities it uses.
- Timing assertions are deliberately wide around the 5 s delay: a test fails
  only if the sensor is off *before* the deadline or still on well *after* it,
  never on scheduler jitter.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_integration_e2e.py \
    ./ha-test-kit/run_e2e.sh
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
from aiohttp import ClientResponseError

from custom_components.occupancy_fusion.tests.conftest_e2e import (
    DELAY_SECONDS,
    LIGHT,
    LIGHT_2,
    LIGHT_GROUP,
    LIGHT_TOGGLE,
    MOTION,
    MOTION_TOGGLE,
    SWITCH,
    HAInstance,
    occupancy_entity,
    until_entity,
)

pytestmark = pytest.mark.docker_e2e

PRESENCE = {"entity_id": MOTION}
ACTIVITY_LIGHTS = {"entity_id": LIGHT}


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def make_group(
    ha: HAInstance,
    name: str,
    *,
    activity_lights: object = ACTIVITY_LIGHTS,
    delay: str | None = None,
) -> str:
    """Create a group and wait for its occupancy entity; return the entity id."""
    kwargs: dict[str, Any] = {"delay": delay} if delay is not None else {}
    await ha.set_group(
        name, presence=PRESENCE, activity_lights=activity_lights, **kwargs
    )
    entity = occupancy_entity(name)
    await ha.wait_state(entity, "off")
    return str(entity)


async def turn_on_and_wait(ha: HAInstance, activity_entity: str, entity: str) -> float:
    """Turn on an activity source and return the loop time when occupancy turns on."""
    await ha.turn_on(activity_entity)
    await ha.wait_state(entity, "on", timeout=10)
    return asyncio.get_running_loop().time()


async def assert_still_on_at(
    ha: HAInstance, entity: str, t_on: float, at_seconds: float
) -> None:
    """Fail unless occupancy is on ``at_seconds`` after ``t_on`` (it is too early to be off)."""
    await asyncio.sleep(max(0.0, t_on + at_seconds - asyncio.get_running_loop().time()))
    state = await ha.state_of(entity)
    assert state == "on", (
        f"{entity} turned off before {at_seconds}s (deadline is {DELAY_SECONDS}s)"
    )


async def assert_off_within(
    ha: HAInstance, entity: str, t_on: float, within_seconds: float
) -> None:
    """Fail unless occupancy is off by ``within_seconds`` after ``t_on``."""
    try:
        await ha.wait_state(
            entity,
            "off",
            timeout=max(0.0, t_on + within_seconds - asyncio.get_running_loop().time()),
        )
    except AssertionError as err:
        pytest.fail(
            f"{entity} still on {within_seconds}s after activity (deadline is {DELAY_SECONDS}s): {err}"
        )


async def assert_stays_off(
    ha: HAInstance, group_name: str, *, seconds: float = 3
) -> None:
    """Fail unless occupancy stays ``off`` with no deadline for ``seconds`` (polled every 100 ms).

    A negative check must run *inside* the delay window: a wrongly started
    5 s countdown would already have expired by the time a later check looks.
    """
    entity, until = occupancy_entity(group_name), until_entity(group_name)
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        occupancy = await ha.state_of(entity)
        assert occupancy == "off", f"{entity} went {occupancy!r} without activity"
        assert await ha.state_of(until) == "unknown", (
            f"{until} started a countdown without activity"
        )
        await asyncio.sleep(0.1)


class TestLingeringOccupancy:
    """Deadline model rows of the design spec, driven through real entities."""

    async def test_manual_on_without_presence_holds_for_delay(
        self, ha: HAInstance
    ) -> None:
        """An activity entity turned on with no presence keeps occupancy on for the delay.

        Validates: the minimum on-time guarantee and that the countdown is
        exposed as a timestamp (``lingering_until`` is in the future while on).
        Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._activity_changed,
        custom_components/occupancy_fusion/lingering.py::LingeringState.activity
        Assertion: on immediately, still on at 3 s, off by 8 s; ``lingering_until``
        parses as a future ISO timestamp while counting down and is ``unknown`` after.
        """
        entity = await make_group(ha, "manual_on")
        t_on = await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)

        until = _parse(await ha.state_of(until_entity("manual_on")))
        assert until > datetime.now(tz=until.tzinfo), (
            "lingering_until must be in the future while counting down"
        )

        await assert_still_on_at(ha, entity, t_on, 3)
        await assert_off_within(ha, entity, t_on, 8)
        assert await ha.state_of(until_entity("manual_on")) == "unknown"

    async def test_presence_holds_then_counts_down(self, ha: HAInstance) -> None:
        """Presence keeps occupancy on without a countdown; leaving starts the delay.

        Validates: "presence on -> sensor on, deadline frozen" and "presence off
        -> off about ``delay`` later".
        Code: custom_components/occupancy_fusion/lingering.py::LingeringState.set_presence
        Assertion: on for the whole 10 s of presence and ``lingering_until`` is
        ``unknown`` meanwhile; off within 5 s + slack after presence clears, but
        not instantly (not before 3 s).
        """
        entity = await make_group(ha, "presence")

        await ha.turn_on(MOTION_TOGGLE)
        await ha.wait_state(entity, "on", timeout=10)
        for _ in range(5):
            await asyncio.sleep(2)
            assert await ha.state_of(entity) == "on", (
                "occupancy must hold while presence is on"
            )
        assert await ha.state_of(until_entity("presence")) == "unknown", (
            "no countdown while presence is on"
        )

        await ha.turn_off(MOTION_TOGGLE)
        t_off = asyncio.get_running_loop().time()
        await ha.wait_state(
            until_entity("presence"), lambda s: s != "unknown"
        )  # countdown visible
        await assert_still_on_at(ha, entity, t_off, 3)
        await assert_off_within(ha, entity, t_off, DELAY_SECONDS + 6)
        assert await ha.state_of(until_entity("presence")) == "unknown"

    async def test_light_off_does_not_cancel(self, ha: HAInstance) -> None:
        """Turning an activity entity off never shortens or cancels the deadline.

        Validates: the "activity entities turn off -> no effect" rule (owner
        confirmed). Without it, a lamp switched off by hand or restored from
        ``on`` would clear occupancy before the minimum on-time.
        Code: custom_components/occupancy_fusion/runtime.py::LingeringGroup._activity_changed
        Assertion: light off after 1 s, occupancy still on at 3 s and only off
        after a full delay (by 9 s).
        """
        entity = await make_group(ha, "light_off")
        t_on = await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)

        await asyncio.sleep(1)
        await ha.turn_off(LIGHT_TOGGLE)
        await ha.wait_state(LIGHT, "off")

        await assert_still_on_at(ha, entity, t_on, 3)
        await assert_off_within(ha, entity, t_on, 9)

    async def test_ping_extends_running_countdown(self, ha: HAInstance) -> None:
        """``occupancy_fusion.ping`` extends a running countdown and is a no-op while off.

        Validates: "ping while presence off and deadline in the future ->
        deadline = now + delay" and "ping otherwise -> no-op".
        Code: custom_components/occupancy_fusion/binary_sensor.py::LingeringOccupancySensor.async_ping,
        custom_components/occupancy_fusion/lingering.py::LingeringState.ping
        Assertion: ping at ~3 s keeps occupancy on at 6 s (an un-extended
        deadline would have expired at 5 s), off by ~3 s + delay + slack; a ping
        while off leaves occupancy off with no deadline (polled inside the
        delay window).
        """
        entity = await make_group(ha, "ping")
        t_on = await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)

        await asyncio.sleep(3)
        t_ping = asyncio.get_running_loop().time()
        await ha.ping(entity)
        assert t_ping - t_on < 4.5, (
            "ping landed too late for the 6 s check to be meaningful"
        )
        assert await ha.state_of(until_entity("ping")) != "unknown"

        # The original deadline expired at 5 s; being on at 6 s proves the extension.
        await assert_still_on_at(ha, entity, t_on, 6)
        # Extended deadline is ~t_ping + delay; allow for the REST round trip and scheduler slack.
        await assert_off_within(ha, entity, t_ping, DELAY_SECONDS + 3)

        await ha.ping(entity)
        # A ping while off must not start occupancy: polled inside the delay window.
        await assert_stays_off(ha, "ping")

    async def test_exclude_respected(self, ha: HAInstance) -> None:
        """An excluded entity in the activity target never counts as activity.

        Validates: ``exclude`` is applied on top of leaf expansion, so an
        excluded lamp changing its group's aggregate state still leaves occupancy off.
        Code: custom_components/occupancy_fusion/runtime.py::tracked_entities / LingeringGroup._activity_changed
        Assertion: ``light.test_light_2`` on -> occupancy stays ``off`` with
        ``lingering_until`` ``unknown`` (polled inside the delay window);
        ``light.test_light`` on -> occupancy ``on``.
        """
        entity = await make_group(
            ha,
            "excluded",
            activity_lights={
                "entity_id": LIGHT_GROUP,
                "exclude": {"entity_id": LIGHT_2},
            },
        )
        await ha.turn_on("input_boolean.test_light_2_state")
        await ha.wait_state(LIGHT_2, "on")
        # Polled inside the delay window, before a wrongly started countdown would have expired.
        await assert_stays_off(ha, "excluded")

        await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)

    async def test_switch_activity_starts_countdown(self, ha: HAInstance) -> None:
        """A switches-only activity target starts a countdown after the first-run seed has expired."""
        name = "switch_activity"
        await ha.set_group(
            name, presence=PRESENCE, activity_switches={"entity_id": SWITCH}
        )
        entity = occupancy_entity(name)
        await ha.wait_state(entity, "off")
        await ha.wait_state(until_entity(name), "unknown")

        start = await turn_on_and_wait(ha, SWITCH, entity)

        deadline = await ha.state_of(until_entity(name))
        assert deadline is not None
        assert _parse(deadline)
        await assert_off_within(ha, entity, start, DELAY_SECONDS + 3)

    async def test_second_leaf_in_on_group_extends(self, ha: HAInstance) -> None:
        """A second leaf of an already-on group entity counts as new activity.

        Validates: group entities are expanded to their leaves; without it,
        turning on a second lamp in a group that is already ``on`` does not
        change the group's state and the deadline would expire under the lamp.
        Code: custom_components/occupancy_fusion/runtime.py::expand_group_targets
        Assertion: ``light.test_light`` on, ``light.test_light_2`` on at ~3 s ->
        occupancy still on at 6 s (the first deadline expired at 5 s) and off
        ~delay + slack after the second lamp.
        """
        entity = await make_group(
            ha, "two_leaves", activity_lights={"entity_id": LIGHT_GROUP}
        )
        t_on = await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)

        await asyncio.sleep(3)
        await ha.turn_on("input_boolean.test_light_2_state")
        await ha.wait_state(LIGHT_2, "on")
        t_second = asyncio.get_running_loop().time()

        # The first deadline expired at 5 s; being on at 6 s proves the second leaf extended it.
        await assert_still_on_at(ha, entity, t_on, 6)
        # Extended deadline is t_second + delay, hence off by ~t_on + 8 s; allow scheduler slack.
        await assert_off_within(ha, entity, t_second, DELAY_SECONDS + 3)

    async def test_restart_mid_countdown_keeps_deadline(self, ha: HAInstance) -> None:
        """A restart in the middle of a countdown restores the exact deadline.

        Validates: "exact deadline survives an HA restart" (the one thing plain
        automations cannot do). Both ``RestoreEntity`` state and the resubscribe
        path run here: the activity light comes back ``on`` after the restart
        (its toggle is restored) and must not push the deadline forward.
        Code: custom_components/occupancy_fusion/binary_sensor.py::LingeringOccupancySensor (restore),
        custom_components/occupancy_fusion/lingering.py::LingeringState.restore
        Assertion: after ``homeassistant.restart`` the light is ``on`` again, the
        sensor is ``on`` and ``lingering_until`` equals the pre-restart value
        within 1 s.
        """
        # The long first-run seed is already on; no need to wait two minutes for idle.
        await ha.set_group(
            "restart",
            presence=PRESENCE,
            activity_lights=ACTIVITY_LIGHTS,
            delay="00:02:00",
        )
        entity = occupancy_entity("restart")
        await ha.wait_state(entity, "on")
        await turn_on_and_wait(ha, LIGHT_TOGGLE, entity)
        until = until_entity("restart")
        before = _parse(await ha.state_of(until))

        await ha.restart()

        # Premise: the restored activity entity is on again, i.e. the resubscribe
        # path sees a live activity entity and must still keep the stored deadline.
        await ha.wait_state(LIGHT, "on", timeout=60)
        await ha.wait_state(entity, "on", timeout=60)
        after = _parse(
            (await ha.wait_state(until, lambda s: s != "unknown", timeout=60))["state"]
        )
        assert abs((after - before).total_seconds()) <= 1, (
            f"deadline moved across restart: {before} -> {after}"
        )


class TestGroupStorage:
    """Group configuration via services, the subentry flow and Configure shares storage."""

    async def test_hyphenated_name_entity_ids_and_dump_roundtrip(
        self, ha: HAInstance
    ) -> None:
        """Group names become entity-id slugs, and ``dump_group`` output is a stable ``set_group`` payload.

        Validates: ``f1-entry`` -> ``binary_sensor.f1_entry_lingering_occupancy``
        and ``sensor.f1_entry_lingering_until``; feeding the dumped action block
        back into ``set_group`` reproduces the stored data byte-for-byte.
        Code: custom_components/occupancy_fusion/binary_sensor.py::LingeringOccupancySensor.__init__,
        custom_components/occupancy_fusion/services.py::dump_data
        Assertion: both entities exist; ``dump_group`` before == ``dump_group`` after
        a ``set_group`` call with the dumped ``data``.
        """
        await ha.set_group(
            "f1-entry",
            presence=PRESENCE,
            activity_lights={"entity_id": [LIGHT, LIGHT_2]},
        )
        await ha.wait_state(occupancy_entity("f1-entry"), "off")
        await ha.wait_state(until_entity("f1-entry"), "unknown")

        first = await ha.dump_group("f1-entry")
        assert first["action"] == "occupancy_fusion.set_group"
        assert first["data"]["delay"] == "00:00:05"
        await ha.call_service("occupancy_fusion", "set_group", first["data"])
        second = await ha.dump_group("f1-entry")
        assert second == first

    async def test_delete_group_removes_entities(self, ha: HAInstance) -> None:
        """``delete_group`` removes the subentry and both of its entities.

        Validates: the subentry removal reloads the entry and the entity
        registry drops the orphaned entities (no ``unavailable`` leftovers).
        Code: custom_components/occupancy_fusion/services.py::handle_delete_group
        Assertion: both entities return 404 and are absent from the entity registry.
        """
        name = "doomed"
        occupancy = await make_group(ha, name)
        until = until_entity(name)
        entities = {occupancy, until}
        before = await ha.ws_command({"type": "config/entity_registry/list"})
        assert entities <= {entry["entity_id"] for entry in before}

        await ha.delete_group(name)
        await ha.wait_gone(occupancy)
        await ha.wait_gone(until)
        after = await ha.ws_command({"type": "config/entity_registry/list"})
        assert entities.isdisjoint(entry["entity_id"] for entry in after)

    async def test_subentry_flow_creates_group(self, ha: HAInstance) -> None:
        """Adding a group through the UI flow creates the same entities as ``set_group``.

        Validates: the subentry flow end point the frontend calls
        (``POST /api/config/config_entries/subentries/flow``) with the payload
        shape the frontend sends (single target ids, duration dict).
        Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_user
        Assertion: ``create_entry``, then the occupancy sensor exists and reacts
        to activity exactly like a service-created group.
        """
        form = await ha.start_subentry_flow()
        assert form["type"] == "form"
        assert form["step_id"] == "user"
        result = await ha.submit_flow(
            form["flow_id"],
            {
                "name": "from_ui",
                "presence": {"entity_id": MOTION},
                "activity_lights": {"entity_id": LIGHT},
                "activity_switches": {"entity_id": SWITCH},
                "delay": {"seconds": DELAY_SECONDS},
            },
        )
        assert result["type"] == "create_entry", result

        # Wait out the first-run seed so the subsequent activity must re-arm occupancy.
        await ha.wait_state(occupancy_entity("from_ui"), "off")
        await turn_on_and_wait(ha, LIGHT_TOGGLE, occupancy_entity("from_ui"))

    async def test_options_flow_creates_groups_from_areas(self, ha: HAInstance) -> None:
        """Configure adds a group for the new area but preserves the existing group.

        Validates: the actual REST flow shares storage with the set_group action
        and the existing update listener loads the new group's entities.
        Code: custom_components/occupancy_fusion/config_flow.py::AreaGroupsOptionsFlow
        Assertion: the summary reports one created and one skipped, exactly one
        occupancy entity is new, and the existing subentry keeps its ID and data.
        """
        existing_name, new_name = "Options kitchen", "Options bedroom"
        area_ids: list[str] = []
        try:
            for name in (existing_name, new_name):
                area = await ha.ws_command(
                    {"type": "config/area_registry/create", "name": name}
                )
                area_ids.append(area["area_id"])
            await make_group(ha, existing_name)
            existing_id = await ha.subentry_id(existing_name)
            existing_data = await ha.dump_group(existing_name)
            before = {
                state["entity_id"]
                for state in await ha.get("/api/states")
                if state["entity_id"].endswith("_lingering_occupancy")
            }

            path = "/api/config/config_entries/options/flow"
            form = await ha.post(path, {"handler": await ha.entry_id()})
            assert form["type"] == "form", form
            assert form["step_id"] == "init"
            result = await ha.post(
                f"{path}/{form['flow_id']}",
                {
                    "areas": area_ids,
                    "lights": True,
                    "switches": False,
                    "delay": {"seconds": DELAY_SECONDS},
                },
            )
            assert result["type"] == "abort", result
            assert result["reason"] == "groups_created"
            assert result["description_placeholders"] == {
                "created": new_name,
                "skipped": existing_name,
            }

            new_entity = occupancy_entity(new_name)
            await ha.wait_state(new_entity, lambda state: state in {"on", "off"})
            after = {
                state["entity_id"]
                for state in await ha.get("/api/states")
                if state["entity_id"].endswith("_lingering_occupancy")
            }
            assert after - before == {new_entity}
            assert await ha.subentry_id(existing_name) == existing_id
            assert await ha.dump_group(existing_name) == existing_data
        finally:
            for area_id in area_ids:
                await ha.ws_command(
                    {"type": "config/area_registry/delete", "area_id": area_id}
                )

    async def test_reconfigure_prefills_delay(self, ha: HAInstance) -> None:
        """The reconfigure form suggests the stored values and accepts them unchanged.

        Validates: the ``reconfigure`` step pre-fills the presence and activity targets
        and ``delay`` (as a duration dict) from the stored subentry, and the
        frontend's suggested values pass validation. A non-zero delay here also
        proves seconds are converted, not echoed as ``0``.
        Code: custom_components/occupancy_fusion/config_flow.py::GroupSubentryFlow.async_step_reconfigure
        Assertion: the form suggests ``delay == {"days": 0, "hours": 0, "minutes": 1,
        "seconds": 0}`` for a 60 s group; submitting the suggestions unchanged
        ends in ``abort``/``reconfigure_successful`` with no ``errors``.
        """
        await ha.set_group(
            "reconf",
            presence=PRESENCE,
            activity_lights=ACTIVITY_LIGHTS,
            activity_switches={"entity_id": SWITCH},
            delay="00:01:00",
        )
        await ha.wait_state(occupancy_entity("reconf"), "on")

        form = await ha.start_subentry_flow(subentry_id=await ha.subentry_id("reconf"))
        assert form["type"] == "form"
        assert form["step_id"] == "reconfigure"
        suggested = ha.field_suggestions(form)
        assert suggested["delay"] == {"days": 0, "hours": 0, "minutes": 1, "seconds": 0}
        assert suggested["presence"] == {"entity_id": [MOTION]}, suggested
        assert suggested["activity_lights"] == {"entity_id": [LIGHT]}, suggested
        assert suggested["activity_switches"] == {"entity_id": [SWITCH]}, suggested

        result = await ha.submit_flow(form["flow_id"], suggested)
        assert result["type"] == "abort", result
        assert result["reason"] == "reconfigure_successful", result
        assert "errors" not in result
        assert (await ha.dump_group("reconf"))["data"]["delay"] == "00:01:00"

    async def test_set_group_rejects_target_without_selection(
        self, ha: HAInstance
    ) -> None:
        """A service payload HA cannot resolve as a target is refused, not stored.

        Validates: the ``set_group`` schema at the REST trust boundary.
        Code: custom_components/occupancy_fusion/services.py::SET_GROUP_SCHEMA
        Assertion: HTTP 400 and no ``group`` subentry or entity afterwards.
        """
        with pytest.raises(ClientResponseError) as err:
            await ha.set_group("empty", presence={})
        assert err.value.status == 400
        assert not any(s["title"] == "empty" for s in await ha.subentries())
