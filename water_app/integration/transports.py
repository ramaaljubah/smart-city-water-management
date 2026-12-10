"""Transports used by the shared adapter.

* ``MockTransport`` delivers to in-process partner mocks (``mock_partners.py``).
  Everything it produces is logged with origin ``local-mock`` and is NOT evidence
  of a successful joint integration.
* ``HubTransport`` talks to the real Integration Hub:
  ``POST {HUB_URL}/v1/events`` and ``POST {HUB_URL}/v1/incidents`` with ``X-API-Key``,
  and polls ``GET {HUB_URL}/v1/events?since=<cursor>`` for messages addressed to water.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:  # pragma: no cover
    from .adapter import IntegrationAdapter
    from .mock_partners import MockPartners

log = logging.getLogger("water.transport")


class MockTransport:
    name = "mock"

    def __init__(self, adapter: "IntegrationAdapter", partners: "MockPartners") -> None:
        self.adapter = adapter
        self.partners = partners
        self.platform_events: list[dict] = []
        self.incidents: list[dict] = []

    def deliver(self, env: dict) -> dict:
        return self.partners.handle(env)

    def to_platform(self, env: dict) -> None:
        self.platform_events.append(env)
        del self.platform_events[:-500]

    def create_incident(self, record: dict) -> None:
        self.incidents.append(record)

    def status(self) -> dict:
        return {"mode": "mock", "hub_url": None, "reachable": None,
                "note": "Local mock partners - not a joint test with partner teams"}


class HubTransport:
    name = "hub"

    def __init__(self, adapter: "IntegrationAdapter", hub_url: str, api_key: str, poll_seconds: float = 2.0,
                 client: httpx.Client | None = None) -> None:
        self.adapter = adapter
        self.hub_url = hub_url.rstrip("/")
        self.client = client or httpx.Client(timeout=10.0, headers={"X-API-Key": api_key})
        self.poll_seconds = poll_seconds
        self.cursor: int | str = 0
        self.last_error: str | None = None
        self.last_ok: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _post(self, path: str, body: dict) -> dict:
        try:
            r = self.client.post(f"{self.hub_url}{path}", json=body)
            self.last_ok = time.time()
            if r.status_code == 202 or r.status_code == 201 or r.status_code == 200:
                return {"http_status": 202}
            self.last_error = f"{path} -> HTTP {r.status_code}: {r.text[:200]}"
            return {"http_status": r.status_code, "error": "REJECTED", "detail": r.text[:200]}
        except httpx.HTTPError as e:
            self.last_error = f"{path} -> {e!r}"
            return {"http_status": 503, "error": "HUB_UNREACHABLE", "detail": str(e)}

    def deliver(self, env: dict) -> dict:
        return self._post("/v1/events", env)

    def to_platform(self, env: dict) -> None:
        self._post("/v1/events", env)

    def create_incident(self, record: dict) -> None:
        self._post("/v1/incidents", record)

    def poll_once(self) -> int:
        try:
            r = self.client.get(f"{self.hub_url}/v1/events", params={"since": self.cursor})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            self.last_error = f"poll -> {e!r}"
            return 0
        if isinstance(data, dict) and "items" in data:
            events, cursor = data["items"], data.get("next_cursor")
            if not isinstance(events, list) or not isinstance(cursor, str):
                self.last_error = "poll -> invalid items or next_cursor"
                return 0
            count = self._receive_batch(events)
            self.cursor = cursor
            self.last_ok = time.time()
            self.last_error = None
            return count

        # Keep compatibility with the numeric cursors used by earlier adapters.
        if not isinstance(data, (list, dict)) or not isinstance(self.cursor, int):
            self.last_error = "poll -> invalid response for current cursor"
            return 0
        events = data if isinstance(data, list) else data.get("events", [])
        if not isinstance(events, list):
            self.last_error = "poll -> invalid legacy events list"
            return 0
        count = self._receive_batch(events)
        sequences = [item["seq"] for item in events if isinstance(item, dict) and isinstance(item.get("seq"), int)]
        self.cursor = max([self.cursor, *sequences])
        if isinstance(data, dict):
            nxt = data.get("next", data.get("cursor"))
            if isinstance(nxt, int):
                self.cursor = max(self.cursor, nxt)
        elif not sequences:
            self.cursor += len(events)
        self.last_ok = time.time()
        self.last_error = None
        return count

    def _receive_batch(self, events: list) -> int:
        count = 0
        for item in events:
            env = item.get("envelope", item) if isinstance(item, dict) else None
            if isinstance(env, dict) and env.get("target_module") == "water":
                self.adapter.receive(env, origin="hub")
                count += 1
        return count

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                self.poll_once()
                self._stop.wait(self.poll_seconds)
        self._thread = threading.Thread(target=loop, daemon=True, name="hub-poller")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        return {"mode": "hub", "hub_url": self.hub_url, "cursor": self.cursor,
                "last_ok": self.last_ok, "last_error": self.last_error}
