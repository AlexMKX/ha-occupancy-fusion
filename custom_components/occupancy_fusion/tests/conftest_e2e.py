"""Pytest fixtures for Docker-based E2E tests against a real Home Assistant.

ha-test-kit exports before running pytest:
  - HA_BASE_URL
  - HASS_LONG_LIVED_TOKEN
  - AUTOQA_MODE=e2e

Conventions
-----------
- Groups are created through ``occupancy_fusion.set_group`` (same storage as the UI
  subentry flow); every group change reloads the config entry, so tests must
  wait for entities with :meth:`HAInstance.wait_state` instead of sleeping.
- ``DELAY`` is the one delay all E2E groups use (5 s), so the timing
  assertions in the tests line up with it.
- Delays are sent as ``HH:MM:SS`` strings, the format Developer Tools sends.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any

import aiohttp
import pytest_asyncio
import websockets
from aiohttp import ClientResponse, ClientSession, TCPConnector
from homeassistant.util import slugify

HA_BASE_URL = os.environ.get("HA_BASE_URL", "http://homeassistant:8123").rstrip("/")
HASS_TOKEN = os.environ.get("HASS_LONG_LIVED_TOKEN", "")

DELAY = "00:00:05"
DELAY_SECONDS = 5

MOTION = "binary_sensor.test_motion"
MOTION_TOGGLE = "input_boolean.test_motion_state"
LIGHT = "light.test_light"
LIGHT_TOGGLE = "input_boolean.test_light_state"
LIGHT_2 = "light.test_light_2"
LIGHT_2_TOGGLE = "input_boolean.test_light_2_state"
LIGHT_GROUP = "light.test_group"
SWITCH = "switch.test_switch"
SWITCH_TOGGLE = "input_boolean.test_switch_state"


class HAInstance:
    """Thin REST/websocket API wrapper for E2E tests. Token is provided by ha-test-kit."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url
        self._token = token
        self._headers = {"Authorization": f"Bearer {token}"}

    @contextlib.asynccontextmanager
    async def request(self, method: str, path: str, **kwargs: Any) -> AsyncIterator[ClientResponse]:
        """Yield the response of one request made on its own session.

        A session per request keeps the helper independent of the event loop:
        pytest-asyncio runs session fixtures and tests in different loops, and an
        aiohttp session is bound to the loop that created it. ThreadedResolver works
        around aiohttp+aiodns issues with c-ares in the Docker E2E environment.
        """
        async with (
            ClientSession(
                connector=TCPConnector(resolver=aiohttp.resolver.ThreadedResolver()), headers=self._headers
            ) as s,
            s.request(method, f"{self.base_url}{path}", **kwargs) as response,
        ):
            yield response

    # -- low-level helpers ---------------------------------------------------

    async def get(self, path: str) -> Any:
        """GET and return the decoded JSON body; raises on any error status."""
        async with self.request("GET", path) as r:
            r.raise_for_status()
            return await r.json()

    async def post(self, path: str, json: dict | None = None) -> Any:
        """POST and return the decoded JSON body; raises on any error status."""
        async with self.request("POST", path, json=json or {}) as r:
            r.raise_for_status()
            return await r.json()

    # -- polling -------------------------------------------------------------

    async def wait_state(self, entity_id: str, expected: str, *, timeout: float = 30) -> dict:
        """Return the state once ``entity_id`` reports ``expected``; fail after ``timeout`` s.

        Polls every 100 ms. ``expected`` may be a callable on the state string.
        """
        check: Callable[[str], bool] = expected if callable(expected) else lambda s: s == expected
        deadline = asyncio.get_running_loop().time() + timeout
        last = "<missing>"
        while asyncio.get_running_loop().time() < deadline:
            async with self.request("GET", f"/api/states/{entity_id}") as r:
                if r.status == 200:
                    state = await r.json()
                    last = state["state"]
                    if check(last):
                        return state
            await asyncio.sleep(0.1)
        msg = f"{entity_id} did not reach {expected!r} within {timeout}s (last: {last})"
        raise AssertionError(msg)

    async def wait_gone(self, entity_id: str, *, timeout: float = 30) -> None:
        """Fail unless ``entity_id`` disappears from the state machine within ``timeout`` s."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            async with self.request("GET", f"/api/states/{entity_id}") as r:
                if r.status == 404:
                    return
            await asyncio.sleep(0.1)
        msg = f"{entity_id} still exists after {timeout}s"
        raise AssertionError(msg)

    async def wait_api(self, *, timeout: float = 240) -> None:
        """Block until the REST API answers (used after a restart)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with self.request("GET", "/api/", timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status == 200:
                        return
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(1)
        msg = f"HA API at {self.base_url} not reachable within {timeout}s"
        raise AssertionError(msg)

    async def state_of(self, entity_id: str) -> str:
        """Return the current state string of ``entity_id``."""
        return (await self.get(f"/api/states/{entity_id}"))["state"]

    async def wait_off_after(self, entity_id: str, not_before: float, *, timeout: float = 30) -> float:
        """Wait for ``off`` and return how long after ``not_before`` (loop time) it happened."""
        await self.wait_state(entity_id, "off", timeout=timeout)
        return asyncio.get_running_loop().time() - not_before

    # -- domain helpers ------------------------------------------------------

    async def call_service(self, domain: str, service: str, data: dict | None = None) -> None:
        """Call a service; raises ``aiohttp.ClientResponseError`` on an error status (400 for a bad payload)."""
        async with self.request("POST", f"/api/services/{domain}/{service}", json=data or {}) as r:
            r.raise_for_status()

    async def call_service_response(self, domain: str, service: str, data: dict | None = None) -> Any:
        """Call a response-only service and return its ``service_response`` payload."""
        result = await self.post(f"/api/services/{domain}/{service}?return_response", data)
        return result["service_response"]

    async def turn_on(self, entity_id: str) -> None:
        await self.call_service("homeassistant", "turn_on", {"entity_id": entity_id})

    async def turn_off(self, entity_id: str) -> None:
        await self.call_service("homeassistant", "turn_off", {"entity_id": entity_id})

    async def ping(self, entity_id: str) -> None:
        """Extend a running countdown via the entity service ``occupancy_fusion.ping``."""
        await self.call_service("occupancy_fusion", "ping", {"entity_id": entity_id})

    async def get_config_entries(self, domain: str) -> list[dict]:
        entries = await self.get("/api/config/config_entries/entry")
        return [e for e in entries if e.get("domain") == domain]

    async def entry_id(self, domain: str = "occupancy_fusion") -> str:
        """Return the single config entry id of ``domain``."""
        entries = await self.get_config_entries(domain)
        assert len(entries) == 1, f"expected one {domain} entry, got {entries}"
        return entries[0]["entry_id"]

    # -- websocket (the only API that exposes subentries) ----------------------

    async def ws_command(self, message: dict) -> Any:
        """Send one websocket command with a fresh connection; return its ``result``."""
        ws_url = "ws://" + self.base_url.removeprefix("http://") + "/api/websocket"
        async with websockets.connect(ws_url) as ws:
            hello = json.loads(await ws.recv())
            assert hello["type"] == "auth_required", hello
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            auth = json.loads(await ws.recv())
            assert auth["type"] == "auth_ok", auth
            await ws.send(json.dumps({"id": 1, **message}))
            reply = json.loads(await ws.recv())
            assert reply.get("success"), reply
            return reply["result"]

    async def subentries(self, domain: str = "occupancy_fusion") -> list[dict]:
        """Return the subentries (``subentry_id``, ``subentry_type``, ``title``, ``unique_id``) of ``domain``."""
        return await self.ws_command(
            {"type": "config_entries/subentries/list", "entry_id": await self.entry_id(domain)}
        )

    async def add_integration(self, domain: str, user_input: dict | None = None) -> dict:
        """Add an integration via its (empty) user config flow step."""
        flow = await self.post("/api/config/config_entries/flow", {"handler": domain})
        if flow.get("type") == "abort":
            return flow
        flow_id = flow["flow_id"]
        return await self.post(f"/api/config/config_entries/flow/{flow_id}", user_input or {})

    # -- occupancy_fusion group storage ---------------------------------------------

    async def set_group(
        self,
        group_name: str,
        *,
        presence: Any,
        activity_lights: Any = None,
        activity_switches: Any = None,
        delay: str = DELAY,
    ) -> dict:
        """Create or update a group through ``occupancy_fusion.set_group``; return nothing useful."""
        data = {"group_name": group_name, "presence": presence, "delay": delay}
        if activity_lights is not None:
            data["activity_lights"] = activity_lights
        if activity_switches is not None:
            data["activity_switches"] = activity_switches
        return await self.call_service("occupancy_fusion", "set_group", data)

    async def delete_group(self, group_name: str) -> None:
        await self.call_service("occupancy_fusion", "delete_group", {"group_name": group_name})

    async def dump_group(self, group_name: str) -> dict:
        """Return the ``set_group`` action block that recreates ``group_name``."""
        return await self.call_service_response("occupancy_fusion", "dump_group", {"group_name": group_name})

    async def subentry_id(self, group_name: str) -> str:
        """Return the ``group`` subentry id whose title is ``group_name``."""
        subs = [s for s in await self.subentries() if s["title"] == group_name]
        assert len(subs) == 1, f"expected one subentry titled {group_name!r}, got {await self.subentries()}"
        return subs[0]["subentry_id"]

    # -- subentry flow (same API the frontend uses) --------------------------

    async def start_subentry_flow(self, *, subentry_id: str | None = None) -> dict:
        """Start a ``group`` subentry flow: add, or reconfigure when ``subentry_id`` is given."""
        return await self.post(
            "/api/config/config_entries/subentries/flow",
            {"handler": [await self.entry_id(), "group"], "subentry_id": subentry_id},
        )

    @staticmethod
    def field_suggestions(form: dict) -> dict[str, Any]:
        """Return ``{field: suggested value}`` for every field of a flow form.

        HA 2026.12 serializes a suggested value as ``field["description"]["suggested_value"]``.
        """
        suggestions = {}
        for field in form["data_schema"]:
            if "description" in field:
                suggestions[field["name"]] = field["description"]["suggested_value"]
        return suggestions

    async def submit_flow(self, flow_id: str, user_input: dict) -> dict:
        """Submit one step of a subentry flow."""
        return await self.post(f"/api/config/config_entries/subentries/flow/{flow_id}", user_input)

    # -- lifecycle -----------------------------------------------------------

    async def restart(self) -> None:
        """Restart Home Assistant in place (``homeassistant.restart``) and wait for it to be back.

        The stock container's init restarts the ``hass`` process when it exits
        with the restart exit code, so state is reloaded from disk exactly as
        after a supervisor restart. HA answers 500 and keeps running when it
        refuses the restart (invalid config, recorder migration), which fails
        the test; only the connection loss of the shutting-down server is
        tolerated. The API must be observed down, so a quick answer cannot be
        the never-restarted instance.
        """
        # Only the connection loss of the shutting-down server is tolerated; an HTTP
        # error (HA refuses the restart: invalid config, recorder migration) fails.
        with contextlib.suppress(aiohttp.ClientConnectionError):
            await self.call_service("homeassistant", "restart")
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with self.request("GET", "/api/", timeout=aiohttp.ClientTimeout(total=1)) as r:
                    if r.status != 200:
                        break
            except aiohttp.ClientError:
                break
            await asyncio.sleep(0.2)
        else:
            raise AssertionError(f"HA at {self.base_url} never went down within 30s of homeassistant.restart")
        await self.wait_api()


def occupancy_entity(group_name: str) -> str:
    """Return the occupancy entity id for ``group_name`` (slug of the group name)."""
    return f"binary_sensor.{slugify(group_name)}_lingering_occupancy"


def until_entity(group_name: str) -> str:
    """Return the timestamp entity id for ``group_name``."""
    return f"sensor.{slugify(group_name)}_lingering_until"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="session")
async def ha_instance() -> AsyncIterator[HAInstance]:
    """Return an authenticated HAInstance (token from ha-test-kit)."""
    assert HASS_TOKEN, (
        "HASS_LONG_LIVED_TOKEN is not set. "
        "Run tests via ha-test-kit (./ha-test-kit/run_e2e.sh) or set the env var manually."
    )
    ha = HAInstance(HA_BASE_URL, HASS_TOKEN)
    await ha.wait_api()
    yield ha


@pytest_asyncio.fixture(scope="session")
async def ha_with_integration(ha_instance: HAInstance) -> AsyncIterator[HAInstance]:
    """Ensure the occupancy_fusion integration is installed exactly once."""
    if not await ha_instance.get_config_entries("occupancy_fusion"):
        result = await ha_instance.add_integration("occupancy_fusion")
        assert result["type"] == "create_entry", result
    # Wait for the integration setup (services registered) and for the template
    # entities from the HA package to exist.
    await ha_instance.wait_state(MOTION, "off")
    await ha_instance.wait_state(LIGHT, "off")
    await ha_instance.wait_state(LIGHT_2, "off")
    yield ha_instance


@pytest_asyncio.fixture
async def ha(ha_with_integration: HAInstance) -> AsyncIterator[HAInstance]:
    """Reset the test entities and delete every occupancy_fusion group before each test."""
    for toggle in (MOTION_TOGGLE, LIGHT_TOGGLE, LIGHT_2_TOGGLE, SWITCH_TOGGLE):
        await ha_with_integration.turn_off(toggle)
    for sub in await ha_with_integration.subentries():
        name = sub["title"]
        await ha_with_integration.delete_group(name)
        # Wait for the old entities to disappear and for the entry to finish reloading.
        async with asyncio.timeout(30):
            await ha_with_integration.wait_gone(occupancy_entity(name))
            await ha_with_integration.wait_gone(until_entity(name))
            while not any(
                e["state"] == "loaded" for e in await ha_with_integration.get_config_entries("occupancy_fusion")
            ):
                await asyncio.sleep(0.1)
    # Wait for the templates to update, not just the toggles.
    await ha_with_integration.wait_state(MOTION, "off")
    await ha_with_integration.wait_state(LIGHT, "off")
    await ha_with_integration.wait_state(LIGHT_2, "off")
    await ha_with_integration.wait_state(SWITCH, "off")
    yield ha_with_integration
