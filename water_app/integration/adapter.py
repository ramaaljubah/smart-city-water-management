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

import uuid
from collections import deque
from datetime import timedelta
from typing import Any, Callable

from .. import contracts as K
from ..clock import clock, parse_time
from ..config import settings
from ..db import Database


class Rejection(Exception):
    def __init__(self, reason_code: str, detail: str, http_status: int = 400) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail
        self.http_status = http_status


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
                 incident_id: str | None = None, location: dict | None = None) -> dict:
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
        if self.scenario_id:
            env["scenario_id"] = self.scenario_id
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
        try:
            self.db.insert("messages", {
                "message_id": env.get("message_id"), "direction": direction, "channel": channel,
                "relationship_id": env.get("relationship_id", ""), "msg_key": K.message_key(env) or (env.get("payload") or {}).get("action"),
                "message_type": env.get("message_type"), "status": env.get("status"),
                "source_agent_id": env.get("source_agent_id"), "target": env.get("target_module"),
                "correlation_id": env.get("correlation_id"), "task_id": env.get("task_id"),
                "incident_id": env.get("incident_id"), "origin": origin, "accepted": 1 if accepted else 0,
                "errors": errors or [], "envelope": env, "created_at": clock.iso()})
        except Exception:  # duplicate (message_id, direction) - the original row is kept
            self.db.insert("messages", {
                "message_id": env.get("message_id"), "direction": direction + ":dup", "channel": channel,
                "relationship_id": env.get("relationship_id", ""), "msg_key": K.message_key(env),
                "message_type": env.get("message_type"), "status": env.get("status"),
                "source_agent_id": env.get("source_agent_id"), "target": env.get("target_module"),
                "correlation_id": env.get("correlation_id"), "task_id": env.get("task_id"),
                "incident_id": env.get("incident_id"), "origin": origin, "accepted": 0,
                "errors": errors or ["DUPLICATE message_id"], "envelope": env, "created_at": clock.iso()})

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
        env = self.envelope(message_type="agent_activity", source=src, target_module="platform",
                            payload={"action": "local_handoff", "summary": summary,
                                     "counterpart_agent_id": K.WATER_AGENTS[dst]},
                            correlation_id=correlation_id, status=status, incident_id=incident_id)
        self.db.insert("agent_activity", {"agent_id": K.WATER_AGENTS[src], "counterpart": K.WATER_AGENTS[dst],
                                          "action": "local_handoff", "summary": summary, "status": status,
                                          "correlation_id": correlation_id, "incident_id": incident_id,
                                          "message_id": env["message_id"], "created_at": clock.iso()})
        self._publish_platform(env, channel="internal")
        handler = self.handoff_handlers.get(dst)
        if handler:
            self.queue.append(("handoff", handler, env, context))
            self.drain()
        return env

    def local_decision(self, agent: str, summary: str, correlation_id: str, incident_id: str | None = None,
                       status: str = "waiting") -> dict:
        env = self.envelope(message_type="agent_activity", source=agent, target_module="platform",
                            payload={"action": "local_decision", "summary": summary},
                            correlation_id=correlation_id, status=status, incident_id=incident_id)
        self.db.insert("agent_activity", {"agent_id": K.WATER_AGENTS[agent], "counterpart": None,
                                          "action": "local_decision", "summary": summary, "status": status,
                                          "correlation_id": correlation_id, "incident_id": incident_id,
                                          "message_id": env["message_id"], "created_at": clock.iso()})
        self._publish_platform(env, channel="internal")
        return env

    def _publish_platform(self, env: dict, channel: str = "platform") -> None:
        errors = K.validate_envelope(env)
        self._log(env, "out", channel, "water", not errors, errors)
        if errors:
            raise Rejection("INVALID_INPUT", "; ".join(errors))
        self.health["outbound"] += 1
        if self.transport:
            self.transport.to_platform(env)

    def create_incident(self, *, agent: str, category: str, location: dict, correlation_id: str) -> None:
        """POST /v1/incidents record (initiating sector creates one incident record)."""
        record = {"message_id": new_id(), "correlation_id": correlation_id, "source_module": K.MODULE,
                  "source_agent_id": K.WATER_AGENTS[agent], "timestamp": clock.iso(), "location": location,
                  "category": category, "simulated": True}
        if self.scenario_id:
            record["scenario_id"] = self.scenario_id
        self.db.insert("messages", {"message_id": record["message_id"], "direction": "out", "channel": "incident",
                                    "relationship_id": "", "msg_key": "POST /v1/incidents", "message_type": "incident",
                                    "status": None, "source_agent_id": record["source_agent_id"], "target": "platform",
                                    "correlation_id": correlation_id, "task_id": None, "incident_id": None,
                                    "origin": "water", "accepted": 1, "errors": [], "envelope": record,
                                    "created_at": clock.iso()})
        if self.transport:
            self.transport.create_incident(record)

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
        errs = K.validate_payload(key, payload)
        target_module = "platform" if target_short == "platform" else K.module_of(target_short)
        env = self.envelope(message_type="event", source=source, target_module=target_module, payload=payload,
                            correlation_id=correlation_id, relationship_id=rid or None, event_type=key,
                            incident_id=incident_id, location=location)
        errs += K.validate_envelope(env)
        if errs:
            self._log(env, "out", "external", "water", False, errs)
            raise Rejection("INVALID_INPUT", "; ".join(errs))
        if target_short == "platform":
            self._publish_platform(env, channel="platform")
            return env
        self._log(env, "out", "external", "water", True)
        self.health["outbound"] += 1
        self.transport.deliver(env)
        self.drain()
        return env

    def send_task(self, *, source: str, key: str, payload: dict, correlation_id: str,
                  incident_id: str | None = None, context: dict | None = None) -> dict:
        link = K.find_link(key, source)
        if not link or link.kind != "task":
            raise Rejection("REJECTED", f"{source} may not request {key}", 403)
        if link.relationship_id not in settings.enabled_links:
            raise Rejection("REJECTED", f"{link.relationship_id} is not enabled", 403)
        body = {"task_type": key, **payload}
        errs = K.validate_payload(key, payload)
        task_id = new_id()
        env = self.envelope(message_type="task_request", source=source, target_module=K.module_of(link.receiver),
                            payload=body, correlation_id=correlation_id, relationship_id=link.relationship_id,
                            task_id=task_id, incident_id=incident_id)
        errs += K.validate_envelope(env)
        if errs:
            self._log(env, "out", "external", "water", False, errs)
            raise Rejection("INVALID_INPUT", "; ".join(errs))
        now = clock.iso()
        self.db.insert("tasks", {"task_id": task_id, "relationship_id": link.relationship_id, "task_type": key,
                                 "role": "requester", "water_agent": K.WATER_AGENTS[source],
                                 "counterpart": K.wire_of(link.receiver), "state": "requested", "reason_code": None,
                                 "correlation_id": correlation_id, "incident_id": incident_id, "request": env,
                                 "ack": None, "result": None, "context": context or {}, "created_at": now, "updated_at": now})
        self._log(env, "out", "external", "water", True)
        self.health["outbound"] += 1
        receipt = self.transport.deliver(env)
        if receipt.get("http_status") != 202:
            self.db.update("tasks", "task_id", task_id, {"state": "failed", "reason_code": receipt.get("error", "REJECTED"),
                                                          "updated_at": clock.iso()})
        self.drain()
        return env

    # ------------------------------------------------------------------ inbound
    def enqueue_inbound(self, env: dict, origin: str) -> None:
        self.queue.append(("inbound", None, env, origin))

    def receive(self, env: dict, origin: str = "hub") -> dict:
        """Validate and accept one inbound envelope. Returns an HTTP-style receipt.
        HTTP 202 means stored for processing, not that a task succeeded."""
        self.health["inbound"] += 1
        try:
            link, task = self._validate_inbound(env)
        except Rejection as r:
            self.health["rejected"] += 1
            self._log(env if isinstance(env, dict) else {"raw": str(env)}, "in", "external", origin, False,
                      [f"{r.reason_code}: {r.detail}"])
            # Provider responsibility: answer an invalid TASK request with a rejected ACK.
            if isinstance(env, dict) and env.get("message_type") == "task_request" and r.reason_code != "DUPLICATE" \
                    and r.http_status in (400, 422) and env.get("task_id"):
                self._reject_task(env, r.reason_code if r.reason_code in K.REASON_CODES else "INVALID_INPUT", origin)
            return {"http_status": r.http_status, "accepted": False, "error": r.reason_code, "detail": r.detail}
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
        errs = K.validate_envelope(env)
        if errs:
            raise Rejection("INVALID_INPUT", "; ".join(errs), 400)
        if self.db.scalar("SELECT COUNT(*) FROM messages WHERE message_id=? AND direction='in' AND accepted=1",
                          (env["message_id"],)):
            raise Rejection("DUPLICATE", "message_id already processed (idempotent: ignored)", 409)
        if env["target_module"] != K.MODULE:
            raise Rejection("REJECTED", "target_module is not water", 403)
        sender = K.WIRE_TO_SHORT.get(env["source_agent_id"])
        if not sender or sender in K.WATER_AGENTS or K.module_of(sender) != env["source_module"]:
            raise Rejection("UNAUTHORIZED", f"unknown or mismatched source agent {env['source_agent_id']}", 403)
        mt, key = env["message_type"], K.message_key(env)
        if mt in ("task_ack", "task_status"):
            task = self.db.one("SELECT * FROM tasks WHERE task_id=? AND role='requester'", (env["task_id"],))
            if not task:
                raise Rejection("UNAUTHORIZED", "unknown task_id for this module", 403)
            if task["counterpart"] != env["source_agent_id"] or task["task_type"] != key \
                    or task["relationship_id"] != env.get("relationship_id"):
                raise Rejection("UNAUTHORIZED", "response does not come from the task's provider", 403)
            if mt == "task_status":
                if task["state"] != "accepted":
                    raise Rejection("CONFLICT", f"result received in state '{task['state']}'", 409)
                errs = K.validate_payload(key, env["payload"], "result_required", "result_optional")
                if errs:
                    raise Rejection("INVALID_INPUT", "; ".join(errs), 422)
            elif task["state"] != "requested":
                raise Rejection("CONFLICT", f"ack received in state '{task['state']}'", 409)
            return None, task
        link = K.find_link(key, sender)
        if not link or link.receiver not in K.WATER_AGENTS or \
                (mt == "event" and link.kind != "event") or (mt == "task_request" and link.kind != "task"):
            raise Rejection("UNAUTHORIZED", f"{sender} -> water '{key}' is not an assigned contract direction", 403)
        if (env.get("relationship_id") or "") != link.relationship_id:
            raise Rejection("UNAUTHORIZED", f"relationship_id must be {link.relationship_id}", 403)
        if link.relationship_id not in settings.enabled_links:
            raise Rejection("UNAUTHORIZED", f"{link.relationship_id} not enabled", 403)
        payload = {k: v for k, v in env["payload"].items() if k != "task_type"}
        errs = K.validate_payload(key, payload)
        if errs:
            raise Rejection("INVALID_INPUT", "; ".join(errs), 422)
        if mt == "task_request" and self.db.scalar("SELECT COUNT(*) FROM tasks WHERE task_id=?", (env["task_id"],)):
            raise Rejection("DUPLICATE", "task_id already used", 409)
        vu = payload.get("valid_until")
        if vu and parse_time(vu) <= clock.now():
            raise Rejection("STALE_DATA", "valid_until has passed", 422)
        return link, None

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
                            task_id=req.get("task_id") or new_id(), status="rejected", incident_id=req.get("incident_id"))
        if not provider:
            ack["source_agent_id"] = "water.unknown"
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
                            incident_id=req.get("incident_id"))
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
        return self._reject_task(req, reason_code)

    def provider_result(self, req: dict, provider: str, result: dict) -> dict:
        key = K.message_key(req)
        errs = K.validate_payload(key, result, "result_required", "result_optional")
        if errs:
            raise Rejection("INVALID_INPUT", "provider produced invalid result: " + "; ".join(errs))
        env = self.envelope(message_type="task_status", source=provider, target_module=req["source_module"],
                            payload={"task_type": key, **result}, correlation_id=req["correlation_id"],
                            relationship_id=req["relationship_id"], task_id=req["task_id"], status="completed",
                            incident_id=req.get("incident_id"))
        self.db.update("tasks", "task_id", req["task_id"], {"state": "completed", "result": env, "updated_at": clock.iso()})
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
                stale = bool(vu) and parse_time(vu) <= clock.now()
                changes["state"] = "stale_result" if stale else "completed"
                if stale:
                    changes["reason_code"] = "STALE_DATA"
            self.db.update("tasks", "task_id", task["task_id"], changes)
            task = self.db.one("SELECT * FROM tasks WHERE task_id=?", (task["task_id"],))
            cb = self.task_callbacks.get(key)
            if cb:
                cb(task, env)
            return
        handler = self.handlers.get((mt, key))
        if handler is None:
            return
        handler(env)

    # ------------------------------------------------------------------ lifecycle maintenance
    def sweep_timeouts(self) -> list[dict]:
        cutoff = clock.now() - timedelta(seconds=settings.task_timeout_seconds)
        timed_out = []
        for t in self.db.all("SELECT * FROM tasks WHERE role='requester' AND state IN ('requested','accepted')"):
            if parse_time(t["created_at"]) <= cutoff:
                self.db.update("tasks", "task_id", t["task_id"], {"state": "timeout", "reason_code": "TIMEOUT",
                                                                    "updated_at": clock.iso()})
                t["state"] = "timeout"
                timed_out.append(t)
                cb = self.task_callbacks.get(t["task_type"])
                if cb:
                    cb(t, None)
        return timed_out
