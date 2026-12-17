"""Pytest fixtures - conditionally loads unit or e2e fixtures based on environment.

ha-test-kit sets AUTOQA_MODE=unit or AUTOQA_MODE=e2e.
"""

from __future__ import annotations

import os

_mode = os.environ.get("AUTOQA_MODE", "").strip().lower()

if _mode == "e2e":
    from custom_components.occupancy_fusion.tests.conftest_e2e import ha as ha
    from custom_components.occupancy_fusion.tests.conftest_e2e import (
        ha_instance as ha_instance,
    )
    from custom_components.occupancy_fusion.tests.conftest_e2e import (
        ha_with_integration as ha_with_integration,
    )
elif _mode == "unit":
    from custom_components.occupancy_fusion.tests.conftest_unit import (
        empty_entity_registry as empty_entity_registry,
    )
    from custom_components.occupancy_fusion.tests.conftest_unit import (
        event_loop as event_loop,
    )
    from custom_components.occupancy_fusion.tests.conftest_unit import hass as hass
else:
    msg = (
        "AUTOQA_MODE must be set to 'unit' or 'e2e'. "
        "Run via ha-test-kit (./ha-test-kit/run_unit.sh or ./ha-test-kit/run_e2e.sh), "
        "or set AUTOQA_MODE explicitly."
    )
    raise RuntimeError(msg)
