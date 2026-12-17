"""Shared integration adapter.

Every message - internal agent hand-offs, platform events and cross-sector
TASK/EVENT traffic - goes through this class.  It builds V3.0 envelopes,
validates outgoing and incoming messages, enforces direction/authorisation,
idempotency and freshness rules, tracks the TASK lifecycle and logs everything.

Transports are pluggable (``MockTransport`` for local partner mocks,
``HubTransport`` for the real Integration Hub) so partner teams' real services
can be connected without changing agent code.
"""
from __future__ import annotations

import json
import math
import re
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import Any, Callable

from .. import contracts as K
from ..clock import clock, parse_time
from ..config import settings
from ..db import Database

ACKNOWLEDGED_STATES = {"accepted"} | K.PROGRESS_STATUSES
TERMINAL_STATES = {"rejected", "completed", "timeout", "stale_result"} | K.FAILURE_STATUSES


class Rejection(Exception):
    def __init__(self, reason_code: str, detail: str, http_status: int = 400, *,
                 awaiting_ack: bool = False, late: bool = False) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail
        self.http_status = http_status
        self.awaiting_ack = awaiting_ack
        self.late = late


def _audit_json(value: Any) -> Any:
    # Python's decoder can receive non-JSON numbers. Keep rejected traces readable by the API.
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _audit_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_audit_json(item) for item in value]
    return value


def new_id() -> str:
    return str(uuid.uuid4())


class IntegrationAdapter:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.transport = None                      # set by app wiring
        self.handlers: dict[tuple[str, str], Callable] = {}
        self.task_callbacks: dict[str, Callable] = {}
        self.handoff_handlers: dict[str, Callable] = {}
        self.queue: deque = deque()
        self._draining = False
        self.processing_failures: list[tuple[str, dict, str]] | None = None
        self.scenario_id: str | None = None
        self.health = {"started_at": clock.iso(), "inbound": 0, "outbound": 0, "rejected": 0}

    # ------------------------------------------------------------------ registration
    def on(self, message_type: str, key: str, handler: Callable) -> None:
        self.handlers[(message_type, key)] = handler

    def on_task_update(self, task_type: str, handler: Callable) -> None:
        """Requester-side callback for task_ack / task_status of a task type Water sent."""
        self.task_callbacks[task_type] = handler

    def on_handoff(self, agent_short: str, handler: Callable) -> None:
        self.handoff_handlers[agent_short] = handler

    # ------------------------------------------------------------------ envelopes
    def envelope(self, *, message_type: str, source: str, target_module: str, payload: dict,
                 correlation_id: str | None = None, relationship_id: str | None = None,
                 event_type: str | None = None, task_id: str | None = None, status: str | None = None,
                 incident_id: str | None = None, location: dict | None = None, scenario_id: str | None = None) -> dict:
        env: dict[str, Any] = {
            "schema_version": K.SCHEMA_VERSION,
            "message_id": new_id(),
            "message_type": message_type,
            "source_module": K.module_of(source) if source in K.WATER_AGENTS or source in K.PARTNER_AGENTS else source,
            "source_agent_id": K.wire_of(source),
            "target_module": target_module,
            "correlation_id": correlation_id or new_id(),
            "timestamp": clock.iso(),
            "simulated": True,
        }
        scenario_id = scenario_id or self.scenario_id
        if not scenario_id and incident_id and getattr(self.transport, "name", None) == "hub":
            created = self.db.one("SELECT envelope FROM messages WHERE channel='incident' AND incident_id=?",
                                  (incident_id,))
            if created:
                scenario_id = created["envelope"].get("scenario_id")
        if scenario_id:
            env["scenario_id"] = scenario_id
        env["payload"] = payload
        if relationship_id:
            env["relationship_id"] = relationship_id
        if event_type:
            env["event_type"] = event_type
        if task_id:
            env["task_id"] = task_id
        if status:
            env["status"] = status
        if incident_id:
            env["incident_id"] = incident_id
        if location:
            env["location"] = location
        return env

    # ------------------------------------------------------------------ logging
    def _log(self, env: dict, direction: str, channel: str, origin: str, accepted: bool,
             errors: list[str] | None = None) -> None:
        fields = {key: env.get(key) if isinstance(env.get(key), str) else None
                  for key in ("message_id", "message_type", "status", "source_agent_id",
                              "correlation_id", "task_id", "incident_id", "relationship_id")}
        payload = env.get("payload")
        key = (K.message_key(env) or payload.get("action")) if isinstance(payload, dict) else None
        target = env.get("target_module")
        self.db.insert("messages", {
            **fields, "direction": direction, "channel": channel, "origin": origin,
            "relationship_id": fields["relationship_id"] or "", "msg_key": key if isinstance(key, str) else None,
            "target": target if isinstance(target, str) else None, "accepted": int(accepted),
            "errors": errors or [], "envelope": env if accepted else _audit_json(env), "created_at": clock.iso()})

    def decision(self, agent_short: str, decision: str, reason: str, context: dict | None = None,
                 correlation_id: str | None = None) -> None:
        self.db.insert("decisions", {"agent_id": K.WATER_AGENTS.get(agent_short, agent_short), "decision": decision,
                                     "reason": reason, "context": context or {}, "correlation_id": correlation_id,
                                     "created_at": clock.iso()})

    # ------------------------------------------------------------------ internal collaboration
    def handoff(self, src: str, dst: str, summary: str, context: dict, correlation_id: str,
                incident_id: str | None = None, status: str = "sending") -> dict:
        """Agent-to-agent message inside Water. Published as agent_activity through the adapter,
        then delivered to the counterpart agent's handler with the local context."""
        env = self.activity(src, "local_handoff", summary, status, correlation_id=correlation_id,
                            incident_id=incident_id, counterpart=K.WATER_AGENTS[dst])
        handler = self.handoff_handlers.get(dst)
        if handler:
            self.queue.append(("handoff", handler, env, context))
            self.drain()
        return env

    def local_decision(self, agent: str, summary: str, correlation_id: str, incident_id: str | None = None,
                       status: str = "waiting") -> dict:
        return self.activity(agent, "local_decision", summary, status, correlation_id=correlation_id,
                             incident_id=incident_id)

    def activity(self, agent: str, action: str, summary: str, status: str, *, correlation_id: str | None = None,
                 incident_id: str | None = None, counterpart: str | None = None, original: dict | None = None) -> dict:
        payload = {"action": action, "summary": summary}
        if counterpart:
            payload["counterpart_agent_id"] = counterpart
        if original:
            payload["related_message_id"] = original["message_id"]
            if "task_id" in original:
                payload["task_id"] = original["task_id"]
        env = self.envelope(message_type="agent_activity", source=agent, target_module="platform", payload=payload,
                            correlation_id=correlation_id, status=status, incident_id=incident_id,
                            scenario_id=original.get("scenario_id") if original else None)
        with self.db.transaction():
            self.db.insert("agent_activity", {"agent_id": K.WATER_AGENTS[agent], "counterpart": counterpart,
                                              "action": action, "summary": summary, "status": status,
                                              "correlation_id": env["correlation_id"], "incident_id": incident_id,
                                              "message_id": env["message_id"], "created_at": env["timestamp"],
                                              "related_message_id": payload.get("related_message_id"),
                                              "task_id": payload.get("task_id")})
            self._publish_platform(env, channel="internal")
        return env

    @contextmanager
    def receiving_activity(self, agent: str, original: dict, action: str):
        try:
            yield
        except Exception:
            if self.processing_failures is None:
                self.record_receiving_activity(agent, original, action, "error")
            else:
                self.processing_failures.append((agent, original, action))
            raise
        self.record_receiving_activity(agent, original, action, "active")

    def record_receiving_activity(self, agent: str, original: dict, action: str, status: str) -> None:
        with self.db.transaction():
            if action == "handoff_received" and not self.db.scalar(
                "SELECT 1 FROM agent_activity WHERE message_id=?", (original["message_id"],)
            ):
                # A rolled-back handoff has no durable sender activity to reference.
                return
            if self.db.scalar("SELECT 1 FROM agent_activity WHERE agent_id=? AND related_message_id=? AND status=?",
                              (K.WATER_AGENTS[agent], original["message_id"], status)):
                return
            subject = K.message_key(original) or original["payload"].get("summary") or original["message_type"]
            outcome = "Processing failed for" if status == "error" else "Handled"
            self.activity(agent, action, f"{outcome} {original['message_type']} {subject}", status,
                          correlation_id=original["correlation_id"], incident_id=original.get("incident_id"),
                          counterpart=original["source_agent_id"], original=original)

    def _publish_platform(self, env: dict, channel: str = "platform") -> None:
        errors = self._outbound_errors(env)
        self._log(env, "out", channel, "water", not errors, errors)
        if errors:
            raise Rejection("INVALID_INPUT", "; ".join(errors))
        self.health["outbound"] += 1
        if self.transport:
            self.transport.to_platform(env)

    def create_incident(self, *, agent: str, category: str, location: dict, correlation_id: str,
                        scenario_id: str) -> str | None:
        """POST /v1/incidents record (initiating sector creates one incident record)."""
        record = {"message_id": new_id(), "correlation_id": correlation_id, "source_module": K.MODULE,
                  "source_agent_id": K.WATER_AGENTS[agent], "timestamp": clock.iso(), "location": location,
                  "category": category, "simulated": True}
        scope = self.scenario_id or (scenario_id if getattr(self.transport, "name", None) == "hub" else None)
        if scope:
            record["scenario_id"] = scope
        if (not K._is_uuid(correlation_id) or K._check_point(location) or not category.strip()
                or (scope and not re.fullmatch(K.SCENARIO_PATTERN, scope))):
            raise Rejection("INVALID_INPUT", "Invalid incident identifier, category, scenario or location.")
        incident_id = None
        failure = None
        try:
            if self.transport:
                incident_id = self.transport.create_incident(record)
        except Rejection as exc:
            failure = exc
            raise
        finally:
            self.db.insert("messages", {"message_id": record["message_id"], "direction": "out", "channel": "incident",
                                        "relationship_id": "", "msg_key": "POST /v1/incidents", "message_type": "incident",
                                        "status": None, "source_agent_id": record["source_agent_id"], "target": "platform",
                                        "correlation_id": correlation_id, "task_id": None, "incident_id": incident_id,
                                        "origin": "water", "accepted": int(failure is None),
                                        "errors": [str(failure)] if failure else [], "envelope": record,
                                        "created_at": clock.iso()})
        return incident_id

    # ------------------------------------------------------------------ outbound cross-sector
    def publish_event(self, *, source: str, key: str, payload: dict, correlation_id: str,
                      incident_id: str | None = None, location: dict | None = None) -> dict:
        target_short = None
        for link in K.LINKS:
            if link.key == key and link.sender == source and link.kind == "event":
                target_short = link.receiver
                rid = link.relationship_id
                break
        if target_short is None:
            raise Rejection("REJECTED", f"{source} is not an authorised publisher of {key}", 403)
        if rid and rid not in settings.enabled_links:
            raise Rejection("REJECTED", f"{rid} is not enabled", 403)
        errs = K.validate_payload(key, payload, now=clock.now())
        target_module = "platform" if target_short == "platform" else K.module_of(target_short)
        env = self.envelope(message_type="event", source=source, target_module=target_module, payload=payload,
                            correlation_id=correlation_id, relationship_id=rid or None, event_type=key,
                            incident_id=incident_id, location=location)
        errs += self._outbound_errors(env)
        if errs:
            self._log(env, "out", "external", "water", False, errs)
            raise Rejection("INVALID_INPUT", "; ".join(errs))
        if getattr(self.transport, "name", None) == "hub":
            # Make the local acceptance log and durable delivery record atomic.
            channel = "platform" if target_short == "platform" else "external"
            with self.db.transaction():
                self.transport.deliver(env)
                self._log(env, "out", channel, "water", True)
            self.health["outbound"] += 1
            if not self.db.conn.in_transaction:
                self.transport.flush_events(env["message_id"])
            self.drain()
            return env
        if target_short == "platform":
            self._publish_platform(env, channel="platform")
            return env
        self._log(env, "out", "external", "water", True)
        self.health["outbound"] += 1
        self.transport.deliver(env)
        self.drain()
        return env

    def send_task(self, *, source: str, key: str, payload: dict, correlation_id: str,
                  incident_id: str | None = None, context: dict | None = None, priority: str | None = None) -> dict:
        link = K.find_link(key, source)
        if not link or link.kind != "task":
            raise Rejection("SERVICE_UNAVAILABLE", f"{source} may not request {key}", 503)
        if link.relationship_id not in settings.enabled_links:
            raise Rejection("SERVICE_UNAVAILABLE", f"{link.relationship_id} is not enabled", 503)
        body = {**payload, "task_type": key}
        errs = K.validate_payload(key, payload, now=clock.now())
        task_id = new_id()
        env = self.envelope(message_type="task_request", source=source, target_module=K.module_of(link.receiver),
                            payload=body, correlation_id=correlation_id, relationship_id=link.relationship_id,
                            task_id=task_id, incident_id=incident_id)
        if priority is not None:
            env["priority"] = priority
        errs += self._outbound_errors(env)
        if errs:
            self._log(env, "out", "external", "water", False, errs)
            raise Rejection("INVALID_INPUT", "; ".join(errs))
        now = clock.iso()
        transaction = self.db.transaction() if getattr(self.transport, "name", None) == "hub" else nullcontext()
        with transaction:
            self.db.insert("tasks", {"task_id": task_id, "relationship_id": link.relationship_id, "task_type": key,
                                 "role": "requester", "water_agent": K.WATER_AGENTS[source],
                                 "counterpart": K.wire_of(link.receiver), "state": "requested", "reason_code": None,
                                 "correlation_id": env["correlation_id"], "incident_id": incident_id, "request": env,
                                 "ack": None, "result": None, "context": context or {}, "created_at": now, "updated_at": now})
            self._log(env, "out", "external", "water", True)
            self.health["outbound"] += 1
            receipt = self.transport.deliver(env)
        if receipt.get("http_status") != 202:
            self.task_delivery_rejected(task_id, receipt.get("error", "REJECTED"))
        self.drain()
        return env

    # ------------------------------------------------------------------ inbound
    def enqueue_inbound(self, env: dict, origin: str) -> None:
        self.queue.append(("inbound", None, env, origin))

    def receive(self, env: dict, origin: str = "hub", *, hub_delivery: bool = False) -> dict:
        """Validate and accept one inbound envelope. Returns an HTTP-style receipt.
        HTTP 202 means stored for processing, not that a task succeeded."""
        self.health["inbound"] += 1
        if hub_delivery:
            text_fields = ("schema_version", "message_id", "message_type", "source_module", "source_agent_id",
                           "target_module", "correlation_id", "timestamp", "relationship_id", "task_id",
                           "event_type", "status", "incident_id", "scenario_id")
            if not isinstance(env, dict) or any(
                field in env and not isinstance(env[field], str) for field in text_fields
            ) or not isinstance(env.get("payload"), dict):
                self.health["rejected"] += 1
                return {"http_status": 400, "accepted": False, "error": "INVALID_INPUT",
                        "detail": "Invalid Hub envelope fields."}
        if isinstance(env, dict) and isinstance(env.get("message_id"), str):
            previous = self.db.one("SELECT envelope FROM messages WHERE message_id=? AND accepted=1",
                                   (env.get("message_id"),))
            if previous:
                replay = json.dumps(previous["envelope"], sort_keys=True) == json.dumps(env, sort_keys=True)
                if replay and hub_delivery:
                    return {"http_status": 202, "accepted": True, "message_id": env["message_id"]}
                code = "DUPLICATE" if replay else "CONFLICT"
                self.health["rejected"] += 1
                self._log(env, "in", "external", origin, False, [f"{code}: message ID already used"])
                return {"http_status": 409, "accepted": False, "error": code, "detail": "Message ID already used."}
        try:
            link, task = self._validate_inbound(env)
        except Rejection as r:
            if hub_delivery and r.late:
                self._log(env, "in", "external", origin, True, [f"Ignored: {r.detail}"])
                return {"http_status": 202, "accepted": True, "message_id": env["message_id"]}
            self.health["rejected"] += 1
            self._log(env if isinstance(env, dict) else {"raw": str(env)}, "in", "external", origin, False,
                      [f"{r.reason_code}: {r.detail}"])
            # Provider responsibility: answer an invalid TASK request with a rejected ACK.
            if isinstance(env, dict) and env.get("message_type") == "task_request" and r.reason_code != "DUPLICATE" \
                    and r.http_status == 422 and not self.db.scalar("SELECT 1 FROM tasks WHERE task_id=?",
                                                                    (env["task_id"],)):
                self._reject_task(env, r.reason_code if r.reason_code in K.REASON_CODES else "INVALID_INPUT", origin)
            receipt = {"http_status": r.http_status, "accepted": False, "error": r.reason_code, "detail": r.detail}
            if hub_delivery and r.awaiting_ack:
                receipt["awaiting_ack"] = True
            return receipt
        self._log(env, "in", "external", origin, True)
        # Dispatch in arrival order (an ACK must be applied before its result is validated).
        was_draining, self._draining = self._draining, True
        try:
            self._dispatch((link, task), env)
        finally:
            self._draining = was_draining
        self.drain()
        return {"http_status": 202, "accepted": True, "message_id": env["message_id"]}

    def _validate_inbound(self, env: dict) -> tuple[K.Link | None, dict | None]:
        errs = self._envelope_errors(env)
        if errs:
            raise Rejection("INVALID_INPUT", "; ".join(errs), 400)
        if env["target_module"] != K.MODULE:
            raise Rejection("REJECTED", "target_module is not water", 403)
        sender = K.WIRE_TO_SHORT.get(env["source_agent_id"])
        if not sender or sender in K.WATER_AGENTS or K.module_of(sender) != env["source_module"]:
            raise Rejection("UNAUTHORIZED", f"unknown or mismatched source agent {env['source_agent_id']}", 403)
        if not K.authorized_direction(env):
            raise Rejection("UNAUTHORIZED", "Contract, relationship, direction or message type is not authorized.", 403)
        if env["relationship_id"] not in settings.enabled_links:
            raise Rejection("UNAUTHORIZED", "Relationship is not enabled.", 403)
        mt, key = env["message_type"], K.message_key(env)
        if mt in ("task_ack", "task_status"):
            task = self.db.one("SELECT * FROM tasks WHERE task_id=? AND role='requester'", (env["task_id"],))
            if not task:
                raise Rejection("UNAUTHORIZED", "unknown task_id for this module", 403)
            if task["counterpart"] != env["source_agent_id"] or task["task_type"] != key \
                    or task["relationship_id"] != env.get("relationship_id"):
                raise Rejection("UNAUTHORIZED", "response does not come from the task's provider", 403)
            if any(task[field] != env.get(field) for field in ("correlation_id", "incident_id")):
                raise Rejection("CONFLICT", "Response correlation or incident differs from the request.", 409)
            if mt == "task_status":
                self._validate_task_result(key, env)
                if env["status"] == "completed" and "segment_id" in env["payload"] \
                        and env["payload"]["segment_id"] != task["request"]["payload"].get("segment_id"):
                    raise Rejection("INVALID_INPUT", "Result segment differs from the request.", 422)
                request_payload = task["request"]["payload"]
                if env["status"] == "completed" and key == "transportation.route.plan" \
                        and request_payload["mode"] == "collection":
                    expected = sorted(stop["stop_id"] for stop in request_payload["stops"])
                    if sorted(env["payload"].get("ordered_stop_ids", [])) != expected:
                        raise Rejection("INVALID_INPUT", "Collection route must return each requested stop once.", 422)
            if task["state"] == "requested" and self.ack_expired(task):
                self._timeout(task)
                task["state"] = "timeout"
            if task["state"] in TERMINAL_STATES:
                raise Rejection("CONFLICT", f"Response arrived after task became {task['state']}.", 409, late=True)
            if mt == "task_status":
                if task["state"] not in ACKNOWLEDGED_STATES:
                    raise Rejection("CONFLICT", "Status arrived before acceptance.", 409, awaiting_ack=True)
                previous = task["result"] or task["ack"]
                if parse_time(env["timestamp"]) < parse_time(previous["timestamp"]):
                    raise Rejection("CONFLICT", "Status predates the last task update.", 409, late=True)
            elif task["state"] != "requested":
                if env["status"] == task["ack"]["status"]:
                    raise Rejection("CONFLICT", "Task already acknowledged.", 409, late=True)
                raise Rejection("CONFLICT", "Acknowledgement conflicts with the accepted task.", 409)
            return None, task
        link = K.find_link(key, sender)
        payload = {k: v for k, v in env["payload"].items() if k != "task_type"}
        errs = K.validate_payload(key, payload, now=clock.now())
        if errs:
            raise Rejection("INVALID_INPUT", "; ".join(errs), 422)
        if mt == "task_request" and self.db.scalar("SELECT COUNT(*) FROM tasks WHERE task_id=?", (env["task_id"],)):
            raise Rejection("DUPLICATE", "task_id already used", 409)
        vu = payload.get("valid_until")
        if vu and parse_time(vu) <= clock.now():
            raise Rejection("STALE_DATA", "valid_until has passed", 422)
        if mt == "event" and "segment_id" in payload and not self.db.scalar(
            "SELECT 1 FROM road_segments WHERE segment_id=?", (payload["segment_id"],)
        ):
            raise Rejection("INVALID_INPUT", "Unknown road segment.", 422)
        return link, None

    def _envelope_errors(self, env: dict) -> list[str]:
        errors = K.validate_envelope(env, now=clock.now(),
                                     allow_local_incidents=getattr(self.transport, "name", None) != "hub")
        if not errors and self.scenario_id and env.get("scenario_id") != self.scenario_id:
            errors.append("scenario_id must identify the active demo")
        return errors

    def _outbound_errors(self, env: dict) -> list[str]:
        errors = self._envelope_errors(env)
        if not errors and not K.authorized_direction(env):
            errors.append("Envelope direction is not in the Water catalog")
        return errors

    @staticmethod
    def _validate_task_result(key: str, env: dict) -> None:
        if env["status"] == "completed":
            errors = K.validate_payload(key, env["payload"], "result_required", "result_optional", now=clock.now())
            if errors:
                raise Rejection("INVALID_INPUT", "; ".join(errors), 422)

    # ------------------------------------------------------------------ provider-side task replies
    def _reject_task(self, req: dict, reason_code: str, origin: str = "water") -> dict:
        sender_short = K.WIRE_TO_SHORT.get(req.get("source_agent_id"))
        link = K.find_link(K.message_key(req), sender_short) if sender_short else None
        provider = link.receiver if link else None
        ack = self.envelope(message_type="task_ack", source=provider or "W5",
                            target_module=req.get("source_module", "platform"),
                            payload={"task_type": K.message_key(req), "reason_code": reason_code},
                            correlation_id=req.get("correlation_id") or new_id(),
                            relationship_id=req.get("relationship_id") or (link.relationship_id if link else "R00"),
                            task_id=req.get("task_id") or new_id(), status="rejected", incident_id=req.get("incident_id"),
                            scenario_id=req.get("scenario_id"))
        if not provider:
            ack["source_agent_id"] = "water.unknown"
        errors = self._outbound_errors(ack)
        if errors:
            raise Rejection("INVALID_INPUT", "; ".join(errors), 422)
        self._log(ack, "out", "external", "water", True)
        if self.db.scalar("SELECT COUNT(*) FROM tasks WHERE task_id=?", (req.get("task_id"),)) == 0:
            now = clock.iso()
            self.db.insert("tasks", {"task_id": req.get("task_id"), "relationship_id": req.get("relationship_id"),
                                     "task_type": K.message_key(req), "role": "provider",
                                     "water_agent": K.WATER_AGENTS.get(provider, ""), "counterpart": req.get("source_agent_id"),
                                     "state": "rejected", "reason_code": reason_code, "correlation_id": req.get("correlation_id"),
                                     "incident_id": req.get("incident_id"), "request": req, "ack": ack, "result": None,
                                     "context": {}, "created_at": now, "updated_at": now})
        if self.transport:
            self.transport.deliver(ack)
        return ack

    def provider_ack(self, req: dict, provider: str) -> dict:
        ack = self.envelope(message_type="task_ack", source=provider, target_module=req["source_module"],
                            payload={"task_type": K.message_key(req)}, correlation_id=req["correlation_id"],
                            relationship_id=req["relationship_id"], task_id=req["task_id"], status="accepted",
                            incident_id=req.get("incident_id"), scenario_id=req.get("scenario_id"))
        errors = self._outbound_errors(ack)
        if errors:
            raise Rejection("INVALID_INPUT", "; ".join(errors), 422)
        now = clock.iso()
        self.db.insert("tasks", {"task_id": req["task_id"], "relationship_id": req["relationship_id"],
                                 "task_type": K.message_key(req), "role": "provider", "water_agent": K.WATER_AGENTS[provider],
                                 "counterpart": req["source_agent_id"], "state": "accepted", "reason_code": None,
                                 "correlation_id": req["correlation_id"], "incident_id": req.get("incident_id"),
                                 "request": req, "ack": ack, "result": None, "context": {}, "created_at": now, "updated_at": now})
        self._log(ack, "out", "external", "water", True)
        self.transport.deliver(ack)
        return ack

    def provider_reject(self, req: dict, reason_code: str) -> dict:
        if reason_code not in K.REASON_CODES:
            raise Rejection("INVALID_INPUT", "Provider rejection requires a standard reason code.", 422)
        if self.db.scalar("SELECT 1 FROM tasks WHERE task_id=?", (req["task_id"],)):
            raise Rejection("CONFLICT", "A previously acknowledged task cannot be rejected again.", 409)
        return self._reject_task(req, reason_code)

    def provider_result(self, req: dict, provider: str, result: dict) -> dict:
        return self.provider_status(req, provider, "completed", result)

    def provider_status(self, req: dict, provider: str, status: str, result: dict) -> dict:
        key = K.message_key(req)
        task = self.db.one("SELECT * FROM tasks WHERE task_id=? AND role='provider'", (req["task_id"],))
        if (not task or task["request"] != req or task["water_agent"] != K.wire_of(provider)
                or task["state"] not in ACKNOWLEDGED_STATES):
            raise Rejection("CONFLICT", "Provider can only update its accepted task.", 409)
        env = self.envelope(message_type="task_status", source=provider, target_module=req["source_module"],
                            payload={**result, "task_type": key}, correlation_id=req["correlation_id"],
                            relationship_id=req["relationship_id"], task_id=req["task_id"], status=status,
                            incident_id=req.get("incident_id"), scenario_id=req.get("scenario_id"))
        errors = self._outbound_errors(env)
        if errors:
            raise Rejection("INVALID_INPUT", "; ".join(errors), 422)
        self._validate_task_result(key, env)
        self.db.update("tasks", "task_id", req["task_id"], {"state": status, "result": env,
                       "reason_code": result.get("reason_code"), "updated_at": clock.iso()})
        self._log(env, "out", "external", "water", True)
        self.transport.deliver(env)
        return env

    # ------------------------------------------------------------------ dispatching
    def drain(self) -> None:
        if self._draining:
            return
        self._draining = True
        try:
            while self.queue:
                kind, meta, env, extra = self.queue.popleft()
                if kind == "handoff":
                    receiver = K.WIRE_TO_SHORT[env["payload"]["counterpart_agent_id"]]
                    with self.receiving_activity(receiver, env, "handoff_received"):
                        meta(env, extra)
                elif kind == "inbound":
                    self.receive(env, origin=extra)
                elif kind == "dispatch":
                    self._dispatch(meta, env)
        finally:
            self._draining = False

    def _dispatch(self, meta: tuple, env: dict) -> None:
        link, task = meta
        mt, key = env["message_type"], K.message_key(env)
        if task is not None:  # response to a task Water requested
            changes: dict[str, Any] = {"updated_at": clock.iso()}
            if mt == "task_ack":
                changes["ack"] = env
                changes["state"] = "accepted" if env["status"] == "accepted" else "rejected"
                if env["status"] == "rejected":
                    changes["reason_code"] = env["payload"].get("reason_code")
            else:
                changes["result"] = env
                vu = env["payload"].get("valid_until")
                stale = env["status"] == "completed" and bool(vu) and parse_time(vu) <= clock.now()
                changes["state"] = "stale_result" if stale else env["status"]
                changes["reason_code"] = "STALE_DATA" if stale else env["payload"].get("reason_code")
            with self.receiving_activity(K.WIRE_TO_SHORT[task["water_agent"]], env, "message_received"):
                self.db.update("tasks", "task_id", task["task_id"], changes)
                task = self.db.one("SELECT * FROM tasks WHERE task_id=?", (task["task_id"],))
                cb = self.task_callbacks.get(key)
                if cb:
                    cb(task, env)
            return
        handler = self.handlers.get((mt, key))
        if handler is None:
            return
        with self.receiving_activity(link.receiver, env, "message_received"):
            handler(env)

    # ------------------------------------------------------------------ lifecycle maintenance
    def sweep_timeouts(self) -> list[dict]:
        timed_out = []
        for task in self.db.all("SELECT * FROM tasks WHERE role='requester' AND state='requested'"):
            if self.ack_expired(task):
                self._timeout(task)
                timed_out.append(task)
        return timed_out

    @staticmethod
    def ack_expired(task: dict) -> bool:
        seconds = 30 if task["request"].get("priority") in ("P1", "P2") else settings.task_timeout_seconds
        return clock.now() >= parse_time(task["created_at"]) + timedelta(seconds=seconds)

    def _timeout(self, task: dict) -> None:
        self._end_request(task, "timeout", "TIMEOUT")

    def task_delivery_rejected(self, task_id: str, reason_code: str) -> None:
        task = self.db.one("SELECT * FROM tasks WHERE task_id=? AND role='requester' AND state='requested'", (task_id,))
        if task:
            self._end_request(task, "failed", reason_code)

    def _end_request(self, task: dict, state: str, reason_code: str) -> None:
        changes = {"state": state, "reason_code": reason_code, "updated_at": clock.iso()}
        self.db.update("tasks", "task_id", task["task_id"], changes)
        task.update(changes)
        callback = self.task_callbacks.get(task["task_type"])
        if callback:
            callback(task, None)
