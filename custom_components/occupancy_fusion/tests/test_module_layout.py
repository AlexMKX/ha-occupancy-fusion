"""Unit test pinning the component's module layout against HA's platform discovery.

HA loads ``custom_components/<domain>/<platform>.py`` as the integration's
implementation of that platform, and some core integrations (``group``) probe
every component for a same-named module on setup. A helper module named after
a platform therefore gets imported as one and crashes with an ``ERROR``
traceback on every setup and reload. The e2e run on HA 2026.12.2 caught exactly
that for a helper ``group.py`` (``AttributeError: ... has no attribute
'async_describe_on_off_states'``); the unit suite cannot, so this test does.

Run:
    HA_VERSION=2026.12.2 PYTHON_VERSION=3.14 \
    AUTOQA_TEST_PATHS=custom_components/occupancy_fusion/tests/test_module_layout.py \
    ./ha-test-kit/run_unit.sh
"""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path

import pytest
from homeassistant.const import Platform

COMPONENT_DIR = Path(__file__).resolve().parents[1]
REAL_PLATFORMS = {Platform.BINARY_SENSOR, Platform.SENSOR}
# Every HA platform name plus the ``group`` integration platform, minus the
# platforms this component really implements.
FORBIDDEN_NAMES = (
    {platform.value for platform in Platform} | {"group"}
) - REAL_PLATFORMS


@pytest.mark.parametrize("name", sorted(FORBIDDEN_NAMES))
def test_no_helper_module_is_named_like_a_platform(name: str) -> None:
    """Only the real platforms may be importable as ``custom_components.occupancy_fusion.<name>``."""
    reason = f"is loaded by HA as the {name!r} platform; rename it (see test docstring)"
    assert find_spec(f"custom_components.occupancy_fusion.{name}") is None, (
        f"{COMPONENT_DIR / (name + '.py')} {reason}"
    )


def test_real_platforms_exist() -> None:
    """The platforms the manifest declares are where HA expects them."""
    for name in REAL_PLATFORMS:
        assert find_spec(f"custom_components.occupancy_fusion.{name.value}") is not None
