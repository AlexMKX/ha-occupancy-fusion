"""Exercise reload synchronization without Docker or a real-time wait."""

from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import conftest_e2e


async def test_e2e_fixture_waits_for_reload_after_deleting_groups(monkeypatch):
    """Do not hand a test an HA instance before the deletion reload finishes."""
    instance = MagicMock(spec=conftest_e2e.HAInstance)
    instance.subentries.return_value = [{"title": "previous"}]
    instance.get_config_entries.side_effect = [[{"state": "setup_in_progress"}], [{"state": "loaded"}]]
    monkeypatch.setattr(
        conftest_e2e, "asyncio", SimpleNamespace(timeout=conftest_e2e.asyncio.timeout, sleep=AsyncMock())
    )

    async with aclosing(conftest_e2e.ha.__wrapped__(instance)) as fixture:
        assert await anext(fixture) is instance
        assert instance.get_config_entries.await_count == 2
        instance.wait_gone.assert_any_await(conftest_e2e.occupancy_entity("previous"))
        instance.wait_gone.assert_any_await(conftest_e2e.until_entity("previous"))
