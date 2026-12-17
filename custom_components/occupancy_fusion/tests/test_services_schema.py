"""Unit tests for the group storage schemas and the dump/set round trip.

Scope: ``SET_GROUP_SCHEMA``, :func:`group_data` and
:func:`dump_data` in ``custom_components/occupancy_fusion/services.py``. The
services themselves are thin wrappers over the config subentry API. Missing
config entries are checked here; successful CRUD remains covered by e2e.

Not covered here: successful subentry CRUD.

Conventions: targets use HA's target syntax; ``delay`` is a duration the
way Developer Tools sends it (``HH:MM:SS`` string) or the way the duration
selector emits it (dict / int seconds). Both activity fields are optional
and stored only when set, so ``ACTIVITY_COMBINATIONS`` covers every subset.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_services_schema.py \
    ./ha-test-kit/run_unit.sh
"""

from __future__ import annotations

import json
from itertools import combinations
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import probatio as vol
import pytest
from homeassistant.core import Context, ServiceRegistry
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from custom_components.occupancy_fusion.const import CONF_DELAY, CONF_PRESENCE
from custom_components.occupancy_fusion.services import (
    GROUP_NAME_SCHEMA,
    SET_GROUP_SCHEMA,
    async_register_services,
    dump_data,
    group_data,
)

if TYPE_CHECKING:
    from unittest.mock import MagicMock

CONF_ACTIVITY_LIGHTS = "activity_lights"
CONF_ACTIVITY_SWITCHES = "activity_switches"
ACTIVITY_TARGETS = {
    CONF_ACTIVITY_LIGHTS: {
        "area_id": "kitchen",
        "exclude": {"entity_id": "light.kitchen_night"},
    },
    CONF_ACTIVITY_SWITCHES: {"entity_id": "switch.kitchen_coffee"},
}
ACTIVITY_COMBINATIONS = [
    {field: ACTIVITY_TARGETS[field] for field in fields}
    for size in range(len(ACTIVITY_TARGETS) + 1)
    for fields in combinations(ACTIVITY_TARGETS, size)
]
BASE_PAYLOAD = {
    "group_name": "k",
    "presence": {"area_id": "kitchen"},
    "delay": "00:10:00",
}
PAYLOAD = {**BASE_PAYLOAD, **ACTIVITY_TARGETS}


@pytest.mark.parametrize("name", ["", " ", "\t\n"])
@pytest.mark.parametrize("schema", [SET_GROUP_SCHEMA, GROUP_NAME_SCHEMA])
def test_blank_group_name_rejected(schema: vol.Schema, name: str) -> None:
    """Blank storage keys must be rejected by every group service."""
    payload = (
        {**PAYLOAD, "group_name": name}
        if schema is SET_GROUP_SCHEMA
        else {"group_name": name}
    )
    with pytest.raises(vol.Invalid):
        schema(payload)


@pytest.mark.parametrize("schema", [SET_GROUP_SCHEMA, GROUP_NAME_SCHEMA])
def test_group_name_is_trimmed(schema: vol.Schema) -> None:
    """Surrounding whitespace must not create an inaccessible second storage key."""
    payload = (
        {**PAYLOAD, "group_name": " kitchen "}
        if schema is SET_GROUP_SCHEMA
        else {"group_name": " kitchen "}
    )
    assert schema(payload)["group_name"] == "kitchen"


@pytest.mark.parametrize("service", ["set_group", "delete_group", "dump_group"])
async def test_storage_service_rejects_non_admin_but_accepts_admin(
    hass: MagicMock, service: str
) -> None:
    """Deny non-admin users before accessing group storage, even on dumps."""
    hass.services = ServiceRegistry(hass)
    hass.auth = SimpleNamespace(async_get_user=_get_test_user)
    hass.async_run_hass_job.side_effect = lambda job, call: job.target(call)
    hass.config_entries.async_entries.return_value = []
    await async_register_services(hass)
    payload = PAYLOAD if service == "set_group" else {"group_name": "k"}

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "occupancy_fusion",
            service,
            payload,
            blocking=True,
            return_response=service == "dump_group",
            context=Context(user_id="user"),
        )
    hass.config_entries.async_entries.assert_not_called()

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            "occupancy_fusion",
            service,
            payload,
            blocking=True,
            return_response=service == "dump_group",
            context=Context(user_id="admin"),
        )
    assert err.value.translation_domain == "occupancy_fusion"
    assert err.value.translation_key == "entry_not_found"


async def _get_test_user(user_id: str) -> SimpleNamespace:
    return SimpleNamespace(is_admin=user_id == "admin")


@pytest.mark.parametrize(
    ("field", "entity_ids", "domain"),
    [
        (CONF_PRESENCE, ["binary_sensor.valid", "light.invalid"], "binary_sensor"),
        (CONF_ACTIVITY_LIGHTS, "switch.invalid", "light"),
        (CONF_ACTIVITY_SWITCHES, "light.invalid", "switch"),
    ],
)
def test_explicit_target_entities_must_match_field_domain(
    field: str, entity_ids: list[str], domain: str
) -> None:
    """Reject a mismatched explicit ID rather than silently filtering it at runtime."""
    with pytest.raises(vol.Invalid, match=rf"\b{domain}\b") as err:
        SET_GROUP_SCHEMA({**PAYLOAD, field: {"entity_id": entity_ids}})
    assert err.value.path[0] == field


@pytest.mark.parametrize(
    "key", ["entity_id", "device_id", "area_id", "floor_id", "label_id"]
)
def test_empty_presence_id_list_is_not_a_target(key: str) -> None:
    """An empty ID list must not satisfy the required presence target."""
    with pytest.raises(vol.Invalid, match="at least one target") as err:
        SET_GROUP_SCHEMA({**PAYLOAD, CONF_PRESENCE: {key: []}})
    assert err.value.path[0] == CONF_PRESENCE


@pytest.mark.parametrize("delay", [0, 0.5, "00:00:01.5", {"seconds": 1.5}])
def test_delay_requires_at_least_one_whole_second(delay: object) -> None:
    """Zero and fractional delays must not silently truncate in storage."""
    with pytest.raises(vol.Invalid, match="whole second") as err:
        SET_GROUP_SCHEMA({**PAYLOAD, CONF_DELAY: delay})
    assert err.value.path[0] == CONF_DELAY


def test_one_second_and_mixed_empty_target_lists_are_valid() -> None:
    """Extra empty lists do not interfere with a valid target or one-second delay."""
    payload = {
        **PAYLOAD,
        CONF_PRESENCE: {"entity_id": [], "area_id": "kitchen"},
        CONF_DELAY: 1,
    }
    assert group_data(SET_GROUP_SCHEMA(payload))[CONF_DELAY] == 1


@pytest.mark.parametrize("field", list(ACTIVITY_TARGETS))
def test_exclude_only_activity_rejected(field: str) -> None:
    """An exclude-only block is rejected for each activity field.

    Validates: ``{"exclude": ...}`` without anything to exclude from would
    resolve to no entities at all, so it must not be stored under either
    activity field, exactly as for presence.
    Code: custom_components/occupancy_fusion/services.py::SET_GROUP_SCHEMA
    Assertion: ``vol.Invalid`` naming the offending field.
    """
    with pytest.raises(vol.Invalid) as err:
        SET_GROUP_SCHEMA({**PAYLOAD, field: {"exclude": {"entity_id": "light.a"}}})

    assert err.value.path[0] == field


def test_exclude_only_target_rejected() -> None:
    """A target that only excludes is rejected.

    Validates: ``{"exclude": ...}`` without anything to exclude from would
    resolve to no entities at all, so it must not be stored.
    Code: custom_components/occupancy_fusion/services.py::SET_GROUP_SCHEMA
    Assertion: ``vol.Invalid`` for presence.
    """
    with pytest.raises(vol.Invalid):
        SET_GROUP_SCHEMA(
            {**PAYLOAD, "presence": {"exclude": {"entity_id": "binary_sensor.a"}}}
        )


def test_empty_presence_target_rejected() -> None:
    """A group must have a nonempty presence target."""
    with pytest.raises(vol.Invalid) as err:
        SET_GROUP_SCHEMA({**PAYLOAD, CONF_PRESENCE: {}})
    assert err.value.path[0] == CONF_PRESENCE


@pytest.mark.parametrize("field", ACTIVITY_TARGETS)
@pytest.mark.parametrize("target", [{}, {"entity_id": []}])
def test_empty_activity_target_is_omitted(field: str, target: dict[str, Any]) -> None:
    """An empty optional activity target must not become a stored tracker."""
    stored = group_data(SET_GROUP_SCHEMA({**PAYLOAD, field: target}))
    assert field not in stored
    assert field not in dump_data("k", stored)["data"]


@pytest.mark.parametrize("field", ACTIVITY_TARGETS)
def test_activity_accepts_old_style_group_id(field: str) -> None:
    """An old-style group can supply members for either activity field."""
    stored = group_data(
        SET_GROUP_SCHEMA({**PAYLOAD, field: {"entity_id": "group.room"}})
    )
    assert stored[field] == {"entity_id": ["group.room"]}


def test_group_data_roundtrip() -> None:
    """Stored data is JSON-plain, delay is whole seconds, and a dump re-validates.

    Validates: ``group_data`` produces exactly the subentry ``data`` shape
    (``presence``, the activity fields that were set, ``delay`` as int
    seconds, targets as plain ``str`` keys and ``list`` values), and
    ``dump_data`` renders it back into a ``set_group`` payload that yields
    the same data.
    Code: custom_components/occupancy_fusion/services.py::group_data / dump_data
    Assertion: ``delay == 600``; the dump re-validated through
    ``SET_GROUP_SCHEMA`` gives identical ``group_data``; ``json.dumps`` works.
    """
    stored = group_data(SET_GROUP_SCHEMA(PAYLOAD))

    assert stored["delay"] == 600
    assert json.loads(json.dumps(stored)) == stored
    assert all(
        type(key) is str
        for field in (CONF_PRESENCE, *ACTIVITY_TARGETS)
        for key in stored[field]
    )
    assert stored[CONF_ACTIVITY_LIGHTS] == {
        "area_id": ["kitchen"],
        "exclude": {"entity_id": ["light.kitchen_night"]},
    }

    dumped = dump_data("k", stored)
    assert dumped["action"] == "occupancy_fusion.set_group"
    assert group_data(SET_GROUP_SCHEMA(dumped["data"])) == stored


@pytest.mark.parametrize(
    "activity_fields",
    ACTIVITY_COMBINATIONS,
    ids=["neither", "lights", "switches", "both"],
)
def test_each_activity_combination_roundtrips(activity_fields: dict[str, Any]) -> None:
    """Each field alone, both, and neither can be set, stored and dumped.

    Validates: "an empty/absent value is stored as absent (not ``{}``)" and
    "``dump_group`` emits only the fields that are set", so the runtime never
    builds a tracker for a field the owner did not configure.
    Code: custom_components/occupancy_fusion/services.py::group_data / dump_data
    Assertion: stored data has no other activity key; the dump has no other
    activity key; dump -> ``set_group`` -> ``group_data`` is lossless.
    """
    payload = {**BASE_PAYLOAD, **activity_fields}
    stored = group_data(SET_GROUP_SCHEMA(payload))

    assert stored.keys() == {CONF_PRESENCE, CONF_DELAY, *activity_fields}
    assert json.loads(json.dumps(stored)) == stored

    dumped = dump_data("k", stored)
    assert dumped["data"].keys() == {
        "group_name",
        CONF_PRESENCE,
        CONF_DELAY,
        *activity_fields,
    }
    assert group_data(SET_GROUP_SCHEMA(dumped["data"])) == stored


def test_dump_data_renders_hms_delay() -> None:
    """The dump renders the delay as ``HH:MM:SS``.

    Validates: Developer Tools shows the response as-is; ``str(timedelta)``
    would print ``0:10:00`` and ``10:00`` would mean ten hours when pasted
    back, so the zero-padded 3-part form is the only safe rendering.
    Code: custom_components/occupancy_fusion/services.py::dump_data
    Assertion: ``"00:10:00"`` for 600 s and ``"01:02:03"`` for 3723 s.
    """
    stored = {
        "presence": {"entity_id": ["binary_sensor.a"]},
        CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.b"]},
    }

    assert dump_data("k", {**stored, CONF_DELAY: 600})["data"]["delay"] == "00:10:00"
    assert dump_data("k", {**stored, CONF_DELAY: 3723})["data"]["delay"] == "01:02:03"


@pytest.mark.parametrize(
    ("group_name", "payload", "stored"),
    [
        (
            "f1-entry",
            {
                "presence": {"entity_id": "binary_sensor.a"},
                CONF_ACTIVITY_LIGHTS: {"entity_id": "light.b"},
                CONF_ACTIVITY_SWITCHES: {"entity_id": "switch.c"},
                "delay": "00:10:00",
            },
            {
                "presence": {"entity_id": ["binary_sensor.a"]},
                CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.b"]},
                CONF_ACTIVITY_SWITCHES: {"entity_id": ["switch.c"]},
                "delay": 600,
            },
        ),
        (
            "kitchen",
            {
                "presence": {
                    "entity_id": ["binary_sensor.a", "binary_sensor.c"],
                    "area_id": "kitchen",
                },
                CONF_ACTIVITY_LIGHTS: {"entity_id": "light.b"},
                "delay": 90,
            },
            {
                "presence": {
                    "entity_id": ["binary_sensor.a", "binary_sensor.c"],
                    "area_id": ["kitchen"],
                },
                CONF_ACTIVITY_LIGHTS: {"entity_id": ["light.b"]},
                "delay": 90,
            },
        ),
        (
            "kitchen",
            {
                "presence": {
                    "area_id": "kitchen",
                    "exclude": {
                        "entity_id": ["binary_sensor.a"],
                        "label_id": "no_occupancy_fusion",
                    },
                },
                CONF_ACTIVITY_SWITCHES: {"device_id": "dev1", "floor_id": "f0"},
                "delay": {"minutes": 10, "seconds": 5},
            },
            {
                "presence": {
                    "area_id": ["kitchen"],
                    "exclude": {
                        "entity_id": ["binary_sensor.a"],
                        "label_id": ["no_occupancy_fusion"],
                    },
                },
                CONF_ACTIVITY_SWITCHES: {"device_id": ["dev1"], "floor_id": ["f0"]},
                "delay": 605,
            },
        ),
    ],
)
def test_group_data_roundtrip_cases(
    group_name: str, payload: dict[str, Any], stored: dict[str, Any]
) -> None:
    """Every accepted target spelling stores the same plain shape and dumps losslessly.

    Validates: Developer Tools, automations and scripts send single ids, lists,
    nested excludes and duration dicts; each must normalise to lists of str
    with ``delay`` as whole seconds, survive JSON, and ``dump_group`` must
    render a payload that re-validates to the identical stored data. Group
    names are free text (a hyphenated name is the production shape).
    Code: custom_components/occupancy_fusion/services.py::SET_GROUP_SCHEMA / group_data / dump_data
    Assertion: ``group_data`` equals ``stored``; dump -> ``set_group`` -> ``group_data`` is lossless.
    """
    actual = group_data(SET_GROUP_SCHEMA({"group_name": group_name, **payload}))

    assert actual == stored
    assert json.loads(json.dumps(actual)) == actual

    dumped = dump_data(group_name, actual)
    assert dumped["data"]["group_name"] == group_name
    assert group_data(SET_GROUP_SCHEMA(dumped["data"])) == actual
