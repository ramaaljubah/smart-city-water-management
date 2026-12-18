"""Transports used by the shared adapter.

* ``MockTransport`` delivers to in-process partner mocks (``mock_partners.py``).
  Everything it produces is logged with origin ``local-mock`` and is NOT evidence
  of a successful joint integration.
* ``HubTransport`` registers agents, creates incidents, publishes envelopes and polls
  the configured Integration Hub with a scoped ``X-API-Key``.
"""
from __future__ import annotations

from collections.abc import Callable
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

import httpx

from ..contracts import valid_incident_id
from .adapter import Rejection
from ..clock import clock, parse_time

if TYPE_CHECKING:  # pragma: no cover
    from .adapter import IntegrationAdapter
    from .mock_partners import MockPartners

log = logging.getLogger("water.transport")
RETRY_DELAYS = (2, 10, 30)
EVENT_DELIVERY_FIELDS = ("message_id, status, attempts, queued_at, last_attempt_at, next_attempt_at, accepted_at, "
                         "http_status, last_failure_reason, last_failure_at, resolution_status")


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
                 *, service_lock, client: httpx.Client | None = None,
                 on_poll: Callable[[], None] | None = None) -> None:
        self.adapter = adapter
        self.db = adapter.db
        self.hub_url = hub_url.rstrip("/")
        self.client = client if client is not None else httpx.Client(timeout=10.0)
        self.api_key = api_key or self.client.headers.get("X-API-Key", "")
        self.configured = bool(self.hub_url and self.api_key)
        self.service_lock = service_lock
        self.on_poll = on_poll
        self.poll_seconds = poll_seconds
        state = self.db.one("SELECT cursor, protocol FROM hub_poll_state WHERE hub_url=?", (self.hub_url,))
        self.cursor = state["cursor"] if state else "0"
        self.protocol = state["protocol"] if state else None
        self.registered_agents: set[str] = set()
        self.last_error = None if self.configured else "Hub URL and module API key are required."
        self.last_ok: float | None = None
        self.polling_ready = False
        self._receiving = False
        self._poll_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _request(self, method: str, path: str, expected: tuple[int, ...], **kwargs) -> httpx.Response | None:
        if not self.configured:
            return None
        try:
            response = self.client.request(method, f"{self.hub_url}{path}",
                                           headers={"X-API-Key": self.api_key}, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL):
            self.last_error = f"{method} {path}: Hub request failed."
            return None
        if response.status_code not in expected:
            self.last_error = f"{method} {path}: Hub returned HTTP {response.status_code}."
        return response

    @staticmethod
    def _object(response: httpx.Response) -> dict:
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def register_agents(self, records: list[dict]) -> bool:
        for record in records:
            if self._stop.is_set():
                return False
            agent_id = record["agent_id"]
            if agent_id in self.registered_agents:
                continue
            response = self._request("POST", "/v1/agents", (200,), json=record)
            if response is None or response.status_code != 200:
                continue
            body = self._object(response)
            if body.get("agent_id") == agent_id and body.get("registered") is True:
                self.registered_agents.add(agent_id)
            else:
                self.last_error = f"POST /v1/agents: Hub did not confirm {agent_id}."
        return all(record["agent_id"] in self.registered_agents for record in records)

    def _submit_event(self, env: dict) -> tuple[int | None, bool, str | None, str | None]:
        if not self.configured:
            return None, True, "Hub URL and module API key are required.", None
        try:
            response = self.client.post(f"{self.hub_url}/v1/events", headers={"X-API-Key": self.api_key}, json=env)
        except httpx.TimeoutException:
            return None, True, "POST /v1/events timed out.", None
        except (httpx.HTTPError, httpx.InvalidURL):
            return None, True, "POST /v1/events connection failed.", None
        status = response.status_code
        if status == 202:
            body = self._object(response)
            if body.get("accepted") is True and body.get("message_id") == env["message_id"]:
                return status, False, None, None
        if 200 <= status < 300:
            return status, True, f"HTTP {status} did not confirm the message ID and acceptance.", None
        if status == 409:
            return status, False, "Hub reported a duplicate/conflicting message ID without confirming delivery.", None
        transient = status in (408, 429) or 500 <= status < 600
        return status, transient, f"POST /v1/events returned HTTP {status}.", response.headers.get("Retry-After")

    def _post_event(self, env: dict) -> dict:
        status, _, failure, _ = self._submit_event(env)
        if failure is None:
            return {"http_status": 202}
        self.last_error = failure
        if status is not None and 400 <= status < 500 and status not in (408, 429):
            return {"http_status": status, "error": "CONFLICT" if status == 409 else "REJECTED"}
        return {"http_status": 503, "error": "SERVICE_UNAVAILABLE"}

    def deliver(self, env: dict) -> dict:
        if env["message_type"] in ("event", "agent_activity"):
            with self.db.transaction():
                row = self.db.one("SELECT hub_url, envelope FROM hub_event_outbox WHERE message_id=?", (env["message_id"],))
                if row:
                    if (row["hub_url"] != self.hub_url
                            or json.dumps(row["envelope"], sort_keys=True) != json.dumps(env, sort_keys=True)):
                        raise Rejection("CONFLICT", "Event message_id already exists with different content or Hub.", 409)
                else:
                    self.db.insert("hub_event_outbox", {"message_id": env["message_id"], "hub_url": self.hub_url,
                                   "envelope": env, "status": "queued", "queued_at": clock.iso()})
            return {"delivery_status": "queued_locally"}
        if self._receiving or self.db.conn.in_transaction or env["message_type"].startswith("task_"):
            # Commit replies with inbound effects, then send them outside the transaction.
            self.db.insert("hub_outbox", {"hub_url": self.hub_url, "message_id": env["message_id"], "envelope": env})
            return {"http_status": 202}
        return self._post_event(env)

    def to_platform(self, env: dict) -> None:
        self.deliver(env)

    def create_incident(self, record: dict) -> str:
        response = self._request("POST", "/v1/incidents", (201, 200), json=record)
        if response is not None and response.status_code in (201, 200):
            incident_id = self._object(response).get("incident_id")
            if valid_incident_id(incident_id):
                return incident_id
            self.last_error = "POST /v1/incidents: Hub did not return a valid incident ID."
        elif response is not None and response.status_code == 409:
            raise Rejection("CONFLICT", "Hub reported a duplicate/conflicting incident message ID.", 409)
        elif (response is not None and 400 <= response.status_code < 500
              and response.status_code not in (408, 429)):
            raise Rejection("REJECTED", f"POST /v1/incidents returned HTTP {response.status_code}.",
                            response.status_code)
        raise Rejection("SERVICE_UNAVAILABLE", self.last_error or "Hub incident creation failed.", 503)

    def poll_once(self) -> int:
        with self._poll_lock:
            with self.service_lock:
                self.adapter.work.resume()
                self.adapter.sweep_timeouts()
            self._flush_outbox()
            self.flush_events()
            batch = self._poll_batch()
            if batch is None:
                self.polling_ready = False
                return 0
            events, cursor, protocol = batch
            if events:
                # Receipts commit individually. Keep W4 gated even if the batch fails or the process stops.
                with self.service_lock:
                    self.db.insert("hub_road_batch_pending", {"hub_url": self.hub_url}, replace=True)
            count = 0
            deferred: dict[str, list[dict]] = {}
            for position, env in enumerate(events, 1):
                receipt = self.receive(env, origin="hub")
                if receipt.get("awaiting_ack"):
                    deferred.setdefault(env["task_id"], []).append(env)
                    continue
                if not receipt["accepted"]:
                    self.polling_ready = False
                    # A validation rejection can itself queue an official rejected ACK.
                    if self._flush_outbox():
                        self.last_error = f"GET /v1/events: batch item {position} failed ({receipt['error']})."
                    return count
                count += 1
                if env["message_type"] == "task_ack":
                    for pending in deferred.pop(env["task_id"], []):
                        replay = self.receive(pending, origin="hub")
                        if not replay["accepted"]:
                            self.polling_ready = False
                            self.last_error = f"GET /v1/events: deferred task status failed ({replay['error']})."
                            return count
                        count += 1
            if deferred:
                self.polling_ready = False
                self.last_error = "GET /v1/events: task status is waiting for its acknowledgement."
                return count
            with self.service_lock, self.db.transaction():
                self.db.conn.execute("DELETE FROM hub_road_batch_pending WHERE hub_url=?", (self.hub_url,))
                if self.on_poll:
                    self.on_poll()
            self.flush_events()
            if not self._flush_outbox():
                self.polling_ready = False
                return count
            self.db.insert("hub_poll_state", {"hub_url": self.hub_url, "cursor": cursor, "protocol": protocol},
                           replace=True)
            self.cursor, self.protocol = cursor, protocol
            self.last_ok = time.time()
            self.last_error = None
            self.polling_ready = True
            return count

    @property
    def road_reconciliation_blocked(self) -> bool:
        return bool(self.db.scalar("SELECT 1 FROM hub_road_batch_pending WHERE hub_url=?", (self.hub_url,)))

    def _poll_batch(self) -> tuple[list, str, str] | None:
        response = self._request("GET", "/v1/events", (200,), params={"since": self.cursor})
        if response is None or response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and "items" in data:
            if isinstance(data["items"], list) and isinstance(data.get("next_cursor"), str):
                return data["items"], data["next_cursor"], "v3"
        elif self.protocol != "v3" and isinstance(data, (dict, list)):
            legacy = self._legacy_batch(data)
            if legacy is not None:
                return legacy
        self.last_error = "GET /v1/events: invalid events or next_cursor."
        return None

    def _legacy_batch(self, data: dict | list) -> tuple[list, str, str] | None:
        # Older adapters sometimes return numeric positions and wrapped envelopes.
        events = data if isinstance(data, list) else data.get("events", [])
        if not isinstance(events, list):
            return None
        sequences = [item["seq"] for item in events if isinstance(item, dict) and type(item.get("seq")) is int]
        cursor = max([int(self.cursor), *sequences])
        if isinstance(data, dict):
            if "events" not in data:
                return None
            nxt = data.get("next", data.get("cursor"))
            if type(nxt) is int:
                cursor = max(cursor, nxt)
        elif not sequences:
            cursor += len(events)
        return [item.get("envelope", item) if isinstance(item, dict) else item for item in events], str(cursor), "legacy"

    def receive(self, env: dict, *, origin: str) -> dict:
        with self.service_lock:
            queued = self.adapter.queue.copy()
            failures = []
            self.adapter.processing_failures = failures
            self._receiving = True
            try:
                with self.db.transaction():
                    return self.adapter.receive(env, origin=origin, hub_delivery=True)
            except Exception:
                self.adapter.queue.clear()
                self.adapter.queue.extend(queued)
                for agent, original, action in failures:
                    self.adapter.record_receiving_activity(agent, original, action, "error")
                log.error("Could not process an incoming Hub envelope")
                return {"http_status": 500, "accepted": False, "error": "INTERNAL_ERROR",
                        "detail": "The incoming message could not be processed."}
            finally:
                self.adapter.processing_failures = None
                self._receiving = False

    def flush_events(self, message_id: str | None = None) -> None:
        with self.service_lock:
            if not self.configured or self.db.conn.in_transaction:
                return
            sql = "SELECT * FROM hub_event_outbox WHERE hub_url=? AND status IN ('queued', 'retry', 'sending')"
            params = [self.hub_url]
            if message_id is not None:
                sql += " AND message_id=?"
                params.append(message_id)
            for row in self.db.all(sql + " ORDER BY rowid", params):
                if row["next_attempt_at"] and clock.instant() < parse_time(row["next_attempt_at"]):
                    continue
                self._send_queued_event(row)

    def _send_queued_event(self, row: dict) -> None:
        message_id = row["message_id"]
        # An interrupted send can be replayed in the same retry slot. The Hub deduplicates by message_id.
        slot = row["retry_slot"] + (row["status"] != "sending")
        self.db.update("hub_event_outbox", "message_id", message_id, {
            "status": "sending", "attempts": row["attempts"] + 1, "retry_slot": slot,
            "last_attempt_at": clock.iso(clock.instant()), "next_attempt_at": None,
            "resolution_status": "reconciliation_required"})
        status, transient, failure, retry_after = self._submit_event(row["envelope"])
        now = clock.instant()
        changes: dict = {"http_status": status}
        if failure is None:
            changes.update(status="accepted", accepted_at=clock.iso(now), resolution_status="confirmed")
        else:
            changes.update(status="failed", last_failure_reason=failure, last_failure_at=clock.iso(now))
            if transient and slot <= len(RETRY_DELAYS):
                due = now + timedelta(seconds=RETRY_DELAYS[slot - 1])
                retry_at = self._retry_after_time(retry_after, now)
                changes.update(status="retry", next_attempt_at=clock.iso(max(due, retry_at or now)),
                               resolution_status="pending")
            elif transient:
                changes["resolution_status"] = "reconciliation_required"
            elif status == 409:
                changes["resolution_status"] = "reconciliation_required"
            else:
                changes["resolution_status"] = "failed"
            if (transient and slot > len(RETRY_DELAYS)) or status == 409:
                log.warning("Hub event delivery requires reconciliation for message %s (%s)", message_id, failure)
        self.db.update("hub_event_outbox", "message_id", message_id, changes)

    @staticmethod
    def _retry_after_time(value: str | None, now: datetime) -> datetime | None:
        if not value:
            return None
        try:
            if value.isascii() and value.isdecimal():
                return now + timedelta(seconds=int(value))
            date = parsedate_to_datetime(value)
            return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            return None

    def requeue_event(self, message_id: str) -> None:
        """Reconcile a failed event after resolving its delivery problem."""
        with self.service_lock, self.db.transaction():
            status = self.db.scalar("SELECT status FROM hub_event_outbox WHERE hub_url=? AND message_id=?",
                                    (self.hub_url, message_id))
            if status is None:
                raise Rejection("NOT_FOUND", "No event delivery for this Hub and message ID.", 404)
            if status != "failed":
                raise Rejection("CONFLICT", "Only failed event deliveries can be requeued.", 409)
            self.db.update("hub_event_outbox", "message_id", message_id,
                           {"status": "queued", "retry_slot": 0, "next_attempt_at": None,
                            "resolution_status": "pending"})

    def requeue_task(self, message_id: str) -> None:
        """Retry an unresolved queued TASK envelope with its original IDs."""
        with self.service_lock, self.db.transaction():
            row = self.db.one("SELECT envelope FROM hub_outbox WHERE hub_url=? AND message_id=?",
                              (self.hub_url, message_id))
            if not row or not row["envelope"].get("message_type", "").startswith("task_"):
                raise Rejection("CONFLICT", "Only an unresolved queued TASK message can be retried.", 409)
            task = (self.db.one("SELECT state FROM tasks WHERE task_id=? AND role='requester'",
                                (row["envelope"].get("task_id"),))
                    if row["envelope"]["message_type"] == "task_request" else None)
            delivery = self.db.one("SELECT resolution_status FROM hub_delivery_attempts WHERE message_id=?",
                                   (message_id,))
            if ((row["envelope"]["message_type"] == "task_request" and
                 (not task or task["state"] != "requested")) or not delivery or
                    delivery["resolution_status"] not in ("failed", "reconciliation_required")):
                raise Rejection("CONFLICT", "Task delivery is not eligible for operator reconciliation.", 409)
            self.db.update("hub_delivery_attempts", "message_id", message_id,
                           {"outcome": "retry", "resolution_status": "pending", "retry_slot": 0,
                            "next_attempt_at": None})

    def retry_delivery(self, message_id: str) -> None:
        event = self.db.one("SELECT 1 FROM hub_event_outbox WHERE hub_url=? AND message_id=?",
                            (self.hub_url, message_id))
        if event:
            self.requeue_event(message_id)
        else:
            self.requeue_task(message_id)

    def add_event_delivery_status(self, messages: list[dict]) -> None:
        events = [row for row in messages if row["direction"] == "out"
                  and row["message_type"] in ("event", "agent_activity")]
        if not events:
            return
        placeholders = ",".join("?" for _ in events)
        deliveries = self.db.all(f"SELECT {EVENT_DELIVERY_FIELDS} FROM hub_event_outbox WHERE hub_url=? "
                                 f"AND message_id IN ({placeholders})", [self.hub_url, *(row["message_id"] for row in events)])
        by_id = {row["message_id"]: row for row in deliveries}
        for event in events:
            event["delivery"] = by_id.get(event["message_id"])

    def _flush_outbox(self) -> bool:
        with self.service_lock:
            rows = self.db.all(
                "SELECT o.seq, o.envelope, a.attempts, a.retry_slot, a.next_attempt_at, a.outcome "
                "FROM hub_outbox o LEFT JOIN hub_delivery_attempts a USING(message_id) "
                "WHERE o.hub_url=? ORDER BY o.seq", (self.hub_url,))
            blocked_tasks = set()
            pending_replies = False
            for row in rows:
                env = row["envelope"]
                task_id = env.get("task_id")
                if not env["message_type"].startswith("task_"):
                    if self._post_event(env)["http_status"] != 202:
                        pending_replies = True
                    else:
                        self.db.delete_hub_outbox_entry(row["seq"])
                    continue
                if env["message_type"] == "task_request" and self.db.scalar(
                    "SELECT state FROM tasks WHERE task_id=?", (task_id,)
                ) != "requested":
                    # An ACK or a timeout resolved delivery uncertainty. Preserve its attempt record.
                    with self.db.transaction():
                        self.db.update("hub_delivery_attempts", "message_id", env["message_id"],
                                       {"next_attempt_at": None})
                        self.db.delete_hub_outbox_entry(row["seq"])
                    continue
                if task_id in blocked_tasks or not self._send_queued_task(row, env):
                    blocked_tasks.add(task_id)
                    pending_replies |= env["message_type"] != "task_request"
            return not pending_replies

    def _send_queued_task(self, row: dict, env: dict) -> bool:
        if row["outcome"] == "failed":
            self.last_error = "A Hub task delivery requires reconciliation."
            return False
        now = clock.now()
        if row["next_attempt_at"] and now < parse_time(row["next_attempt_at"]):
            return False
        attempts = (row["attempts"] or 0) + 1
        retry_slot = (row["retry_slot"] or 0) + (row["outcome"] != "sending")
        task_id = env.get("task_id")
        self.db.insert("hub_delivery_attempts", {"message_id": env["message_id"], "attempts": attempts,
                       "retry_slot": retry_slot, "last_attempt_at": clock.iso(), "next_attempt_at": None,
                       "outcome": "sending", "resolution_status": "reconciliation_required"}, replace=True)
        receipt = self._post_event(env)
        status = receipt["http_status"]
        next_attempt = None
        if status == 202:
            outcome = "sent"
            resolution = "confirmed"
        elif status == 503 and retry_slot <= len(RETRY_DELAYS):
            outcome = "retry"
            resolution = "pending"
            next_attempt = clock.iso(clock.now() + timedelta(seconds=RETRY_DELAYS[retry_slot - 1]))
        elif status == 409:
            outcome = "failed"
            resolution = "reconciliation_required"
        else:
            outcome = "failed"
            resolution = "reconciliation_required" if status == 503 else "failed"
        with self.db.transaction():
            self.db.insert("hub_delivery_attempts", {"message_id": env["message_id"], "attempts": attempts,
                           "last_attempt_at": clock.iso(), "next_attempt_at": next_attempt,
                           "http_status": status, "outcome": outcome,
                           "resolution_status": resolution, "retry_slot": retry_slot}, replace=True)
            if outcome == "sent":
                self.db.delete_hub_outbox_entry(row["seq"])
                if env["message_type"] == "task_request":
                    self.db.update("tasks", "task_id", task_id, {"resolution_status": "confirmed"})
            elif (400 <= status < 500 and status != 409
                  and env["message_type"] == "task_request"):
                self.adapter.task_delivery_rejected(env["task_id"], receipt["error"])
        return outcome == "sent"

    def start(self, registrations: list[dict]) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.polling_ready = False
        self.registered_agents.clear()
        if not self.configured:
            return

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    if self.register_agents(registrations) and not self._stop.is_set():
                        self.poll_once()
                except Exception:
                    self.polling_ready = False
                    self.last_error = "Hub synchronization failed while processing local state."
                    log.error("Hub synchronization failed while processing local state")
                self._stop.wait(self.poll_seconds)

        self._thread = threading.Thread(target=loop, daemon=True, name="hub-poller")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=11)
        self.polling_ready = False

    def status(self) -> dict:
        status = {"mode": "hub", "hub_url": self.hub_url, "cursor": self.cursor,
                  "last_ok": self.last_ok, "last_error": self.last_error, "polling_ready": self.polling_ready}
        try:
            counts = self.db.all("SELECT status, COUNT(*) AS count FROM hub_event_outbox WHERE hub_url=? GROUP BY status",
                                 (self.hub_url,))
        except sqlite3.Error:
            status["event_delivery"] = None
        else:
            status["event_delivery"] = {row["status"]: row["count"] for row in counts}
        status["delivery_resolution"] = self.db.all(
            "SELECT resolution_status, COUNT(*) AS count FROM hub_event_outbox WHERE hub_url=? "
            "GROUP BY resolution_status", (self.hub_url,))
        status["task_delivery_resolution"] = self.db.all(
            "SELECT resolution_status, COUNT(*) AS count FROM hub_delivery_attempts "
            "WHERE resolution_status!='confirmed' GROUP BY resolution_status")
        status["reply_delivery_resolution"] = self.db.all(
            "SELECT a.resolution_status, COUNT(*) AS count FROM hub_delivery_attempts a "
            "JOIN hub_outbox o USING(message_id) WHERE o.hub_url=? AND a.resolution_status!='confirmed' "
            "GROUP BY a.resolution_status", (self.hub_url,))
        status["unresolved_tasks"] = self.db.all(
            "SELECT task_id, task_type, state, resolution_status, reason_code, correlation_id, incident_id "
            "FROM tasks WHERE role='requester' AND resolution_status IN ('failed','reconciliation_required') "
            "ORDER BY created_at")
        status["unresolved_workflows"] = self.adapter.work.unresolved()
        attention_states = {"failed", "reconciliation_required"}
        status["delivery_attention"] = (
            any(row["resolution_status"] in attention_states for row in status["delivery_resolution"])
            or any(row["resolution_status"] in attention_states for row in status["task_delivery_resolution"])
            or any(row["resolution_status"] in attention_states for row in status["unresolved_workflows"])
            or any(row["resolution_status"] in attention_states for row in status["unresolved_tasks"])
        )
        return status
