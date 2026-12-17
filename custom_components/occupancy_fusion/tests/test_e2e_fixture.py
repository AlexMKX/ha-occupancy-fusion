"""Exercise reload synchronization without Docker or a real-time wait."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from inspect import unwrap
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from custom_components.occupancy_fusion.tests import conftest_e2e

if TYPE_CHECKING:
    import pytest


async def test_e2e_fixture_waits_for_reload_after_deleting_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not hand a test an HA instance before the deletion reload finishes."""
    instance = MagicMock(spec=conftest_e2e.HAInstance)
    instance.subentries.return_value = [{"title": "previous"}]
    instance.get_config_entries.side_effect = [
        [{"state": "setup_in_progress"}],
        [{"state": "loaded"}],
    ]
    monkeypatch.setattr(
        conftest_e2e,
        "asyncio",
        SimpleNamespace(timeout=asyncio.timeout, sleep=AsyncMock()),
    )

    async with aclosing(unwrap(conftest_e2e.ha)(instance)) as fixture:
        assert await anext(fixture) is instance
        assert instance.get_config_entries.await_count == 2
        instance.wait_gone.assert_any_await(conftest_e2e.occupancy_entity("previous"))
        instance.wait_gone.assert_any_await(conftest_e2e.until_entity("previous"))
