# Testing Occupancy Fusion

All tests run in Docker through the
[ha-test-kit](../ha-test-kit/README.md) harness against the pinned Home
Assistant version. Nothing needs to be installed on the host except
Docker.

## Unit tests

Pure deadline rules (`test_lingering.py`), group runtime and restart
(`test_group_runtime.py`), target resolution and group-entity leaf
expansion (`test_expand_group_targets.py`, `test_tracked_entities.py`),
service schemas, the subentry flow and a module-layout guard.
Ruff (lint and format) runs first and blocks the run on any finding;
vulture reports dead code without failing.

```bash
HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 ./ha-test-kit/run_unit.sh
```

## End-to-end tests

A real Home Assistant starts in Docker with the component mounted; the
harness provisions a long-lived token, then `test_integration_e2e.py`
drives the REST and websocket APIs. Covered, each through real entities:
the deadline model (manual on without presence, presence then countdown,
off does not cancel, ping, `exclude`, a second lamp in an already-on
group), restart mid-countdown, entity ids for hyphenated names and the
`dump_group` round trip, delete, and the subentry add/reconfigure flows
plus `set_group` target validation. Expect about ten minutes.

**Coverage does not work against HA 2026.12.2.** Set
`AUTOQA_COVERAGE=false` for a green exit; otherwise the harness's coverage
collection can fail even when the tests pass.

```bash
HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 AUTOQA_COVERAGE=false ./ha-test-kit/run_e2e.sh
```

### Test entities

Seeded from `custom_components/occupancy_fusion/tests/ha_packages/occupancy_fusion_test.yaml`
and reset by the `ha` fixture before each test:

| Entity | Role |
|---|---|
| `binary_sensor.test_motion` | Presence, driven by `input_boolean.test_motion_state` |
| `light.test_light`, `light.test_light_2` | Activity, template lights driven by input booleans |
| `light.test_group` | Light group over both, for the leaf-expansion path |

Every e2e group uses a 5 s delay (`conftest_e2e.DELAY`).

### Options

| Variable | Effect |
|---|---|
| `AUTOQA_TEST_PATHS` | Run one file, e.g. `custom_components/occupancy_fusion/tests/test_integration_e2e.py` |
| `AUTOQA_PYTEST_ARGS` | Extra pytest arguments, e.g. `-vv --maxfail=1` or `-k ping` |
| `AUTOQA_COVERAGE=false` | Required for a green e2e exit on HA 2026.12.2; coverage collection is incompatible |

Unit coverage reports land in `.autoqa/coverage/unit/`; e2e coverage is
disabled on HA 2026.12.2.
