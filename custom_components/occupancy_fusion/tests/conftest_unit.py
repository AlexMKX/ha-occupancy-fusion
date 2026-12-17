"""Pytest fixtures for occupancy_fusion unit tests.

Only the ``hass`` stand-in is shared: the unit tests drive the pure state
machine, the storage schemas and the group runtime's HA glue with their own
local doubles. Behaviour against a real Home Assistant lives in the
``docker_e2e`` tests (``test_integration_e2e.py``, ``conftest_e2e.py``).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

collect_ignore = [
    "test_integration_e2e.py",
]


@pytest.fixture(scope="session")
def event_loop() -> Generator[asyncio.AbstractEventLoop]:
    """Create an instance of the default event loop for the test session."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(autouse=True)
def empty_entity_registry() -> Iterator[MagicMock]:
    """Provide an empty registry that tests can populate as needed."""
    registry = MagicMock()
    registry.async_get.return_value = None
    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=registry
    ):
        yield registry


@pytest.fixture
def hass() -> MagicMock:
    """Create a mock HomeAssistant; tests override the few members they touch."""
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    hass.loop = MagicMock()
    hass.loop.time = MagicMock(return_value=1000.0)
    hass.states = MagicMock()
    hass.services = MagicMock()
    hass.bus = MagicMock()
    hass.config_entries = MagicMock()
    hass.async_create_task = MagicMock()
    return hass
