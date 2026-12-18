"""Durable local work. The deque is only a scheduling hint, never the source of truth."""
from collections import deque
from contextlib import contextmanager
from datetime import timedelta

from ..clock import clock, parse_time
from ..contracts import valid_incident_id


class WorkflowRecovery:
    def __init__(self, adapter):
        self.adapter = adapter
        self.db = adapter.db
        self.children = None

    def bind(self, world, confirmations, report_result):
        self.world = world
        self.confirmations = confirmations
        self.report_result = report_result
        self.transport = self.adapter.transport
        self.scope = getattr(self.transport, "hub_url", "mock")

    def enqueue(self, kind, agent, envelope, context):
        reading = context.get("reading", {})
        self.db.insert("workflow_jobs", {
            "message_id": envelope["message_id"], "scope": self.scope, "kind": kind, "agent": agent,
            "zone_id": reading.get("zone_id", context.get("zone_id")), "asset_id": reading.get("asset_id"),
            "envelope": envelope, "context": context, "state": "pending",
            "resolution_status": "pending"})

    def schedule(self, mid):
        if self.children is not None:
            self.children.append(mid)
        else:
            self.adapter.queue.append(("handoff", mid, None, None))
            self.adapter.drain()

    def unresolved(self):
        return self.db.all(
            "SELECT w.message_id, w.kind, w.agent, w.zone_id, w.asset_id, w.state, w.attempts, "
            "w.next_attempt_at, w.last_error, m.correlation_id, m.incident_id, m.status AS message_status, "
            "w.resolution_status FROM workflow_jobs w JOIN messages m ON m.message_id=w.message_id AND m.direction='out' "
            "WHERE w.state!='completed' ORDER BY w.rowid")

    def pending_incident(self, agent, asset):
        return self.db.scalar("SELECT message_id FROM workflow_jobs WHERE kind='incident' AND agent=? "
                              "AND asset_id=? AND state!='completed'", (agent, asset))

    def finish_incident(self, mid):
        from .adapter import Rejection
        result = self.execute(mid)
        if not result:
            raise Rejection("SERVICE_UNAVAILABLE", "Verified locally. Incident workflow unresolved: " + mid, 503)
        return result

    def create(self, agent, record, context):
        reading = context["reading"]
        zone, asset = reading["zone_id"], reading["asset_id"]
        mid = record["message_id"]
        with self.db.transaction():
            self.enqueue("incident", agent, record, context)
            self.db.insert("messages", {
                "message_id": mid, "direction": "out", "channel": "incident", "relationship_id": "",
                "msg_key": "POST /v1/incidents", "message_type": "incident", "status": "pending",
                "source_agent_id": record["source_agent_id"], "target": "platform",
                "correlation_id": record["correlation_id"], "origin": "water", "accepted": 0,
                "errors": [], "envelope": record, "created_at": clock.iso()})
            if agent == "W1":
                self.db.update("pipes", "asset_id", asset, {"status": "leak"})
            else:
                self.world.update_zone(zone, quality_state="unsafe")
            self.world.refresh_service(zone)
        return self.finish_incident(mid)

    def resume(self, *, startup=False, local=False):
        if self.children is not None:
            return
        for row in self.db.all("SELECT message_id, kind FROM workflow_jobs WHERE scope=? AND state!='completed' "
                               "ORDER BY rowid", (self.scope,)):
            if row["kind"] == "handoff":
                self.execute(row["message_id"], retry_local=startup or local)
            elif not local:
                self.execute(row["message_id"])

    def retry_failed(self, mid):
        """Explicit operator retry after exhaustion, preserving the original identity."""
        with self.db.transaction():
            changed = self.db.conn.execute(
                "UPDATE workflow_jobs SET attempts=0, state='pending', resolution_status='pending' WHERE message_id=? AND scope=? "
                "AND state='failed' AND next_attempt_at IS NULL", (mid, self.scope))
        if changed.rowcount:
            self.execute(mid)

    def _sync(self, row):
        mid = row["message_id"]
        message = self.db.one("SELECT accepted, incident_id FROM messages WHERE channel='incident' AND message_id=?",
                              (mid,))
        if message["accepted"]:
            return message["incident_id"]
        # No open transaction across the POST. A crash here replays the original body.
        self.db.update("workflow_jobs", "message_id", mid, {"resolution_status": "reconciliation_required"})
        iid = self.transport.create_incident(row["envelope"])
        if self.transport.name == "hub":
            if not valid_incident_id(iid):
                raise ValueError("Missing authoritative Hub incident ID")
            if self.db.scalar("SELECT 1 FROM incidents WHERE incident_id=?", (iid,)):
                raise ValueError("Hub incident ID already belongs to another workflow")
        self.db.update("messages", "message_id", mid, {"status": "confirmed" if iid else "local_mock",
                                                       "accepted": 1, "incident_id": iid, "errors": []})
        self.db.update("workflow_jobs", "message_id", mid, {"resolution_status": "confirmed"})
        return iid

    @contextmanager
    def stage(self):
        """Commit a local state transition and all its outgoing handoffs together."""
        if self.children is not None:
            yield
            return
        with self._effects() as children:
            yield
        for child in children:
            self.schedule(child)

    @contextmanager
    def _effects(self):
        # An inbound Hub receipt may already own a transaction. A savepoint lets a
        # failed child roll back without undoing its sender or committed siblings.
        bus = self.adapter
        queue, draining = bus.queue, bus._draining
        bus.queue, bus._draining = deque(), True
        self.children = []
        if self.transport.name == "mock":
            partner = self.transport.partners
            snapshot = (partner.road_versions.copy(), partner.approved_closures.copy(), partner.counter,
                        self.transport.platform_events.copy())
        try:
            with self.db.transaction():
                self.db.conn.execute("SAVEPOINT workflow_effects")
                try:
                    yield self.children
                    # Consume simulated task replies atomically with their requests.
                    bus._consume()
                except BaseException:
                    self.db.conn.execute("ROLLBACK TO workflow_effects")
                    raise
                finally:
                    self.db.conn.execute("RELEASE workflow_effects")
        except BaseException:
            if self.transport.name == "mock":
                (partner.road_versions, partner.approved_closures, partner.counter,
                 self.transport.platform_events) = snapshot
            raise
        finally:
            bus.queue, bus._draining = queue, draining
            self.children = None

    def execute(self, mid, *, retry_local=False):
        from .transports import RETRY_DELAYS
        row = self.db.one("SELECT * FROM workflow_jobs WHERE message_id=? AND scope=? AND state!='completed'",
                          (mid, self.scope))
        if not row:
            return
        if row["attempts"] > len(RETRY_DELAYS):
            if row["state"] == "processing":
                self.db.update("workflow_jobs", "message_id", mid, {
                    "state": "failed", "last_error": "Interrupted final attempt. Reconciliation required."})
            return
        if not retry_local and row["next_attempt_at"] and parse_time(row["next_attempt_at"]) > clock.instant():
            return
        interrupted = row["state"] == "processing"
        attempt = row["attempts"] + 1
        agent, env, ctx = row["agent"], row["envelope"], row["context"]
        incident = row["kind"] == "incident"
        self.db.update("workflow_jobs", "message_id", mid, {
            "state": "processing", "attempts": attempt, "next_attempt_at": None,
            "resolution_status": ("reconciliation_required" if interrupted and incident
                                  and self.transport.name == "hub" else row["resolution_status"])})
        result = None
        try:
            if incident:
                iid = self._sync(row)
            with self._effects() as children:
                if incident:
                    result = self.confirmations[agent](env, ctx, iid)
                else:
                    self.adapter.handoff_handlers[agent](env, ctx)
                    if agent == "W1" and ctx.get("report", {}).get("origin") == "citizen":
                        self.report_result(ctx["report"], ctx["outcome"])
                    self.adapter.record_receiving_activity(agent, env, "handoff_received", "active")
                self.db.update("workflow_jobs", "message_id", mid, {"state": "completed", "last_error": None,
                                                                     "resolution_status": "confirmed"})
                if incident:
                    self.world.refresh_service(row["zone_id"])
        except Exception as exc:
            delay = RETRY_DELAYS[attempt - 1] if attempt <= len(RETRY_DELAYS) else None
            retry = clock.iso(clock.instant() + timedelta(seconds=delay)) if delay else None
            error = type(exc).__name__ + ": " + str(exc)[:240]
            from .adapter import Rejection
            incident_confirmed = bool(incident and self.db.scalar(
                "SELECT accepted FROM messages WHERE message_id=? AND channel='incident'", (mid,)))
            hub_uncertain = incident and self.transport.name == "hub" and not incident_confirmed and (
                not isinstance(exc, Rejection) or exc.reason_code in ("SERVICE_UNAVAILABLE", "CONFLICT")
            )
            resolution = ("confirmed" if incident_confirmed else
                          "reconciliation_required" if delay is None and hub_uncertain else
                          "failed" if delay is None else "pending")
            with self.db.transaction():
                self.db.update("workflow_jobs", "message_id", mid, {"state": "failed", "last_error": error,
                                                                    "next_attempt_at": retry,
                                                                    "resolution_status": resolution})
                if incident:
                    self.db.conn.execute("UPDATE messages SET status=?, errors=json_array(?) "
                                         "WHERE message_id=? AND channel='incident' AND accepted=0",
                                         ("pending" if retry else "failed", error, mid))
                else:
                    self.adapter.record_receiving_activity(agent, env, "handoff_received", "error")
            return
        # Keep W1's documented sender trace (repair then distribution), but
        # apply the distribution hold before attempting crew coordination.
        if incident and agent == "W1":
            children.reverse()
        for child in children:
            self.schedule(child)
        if incident and self.transport.name == "hub":
            for event in self.db.all("SELECT message_id FROM messages WHERE correlation_id=? AND message_type='event' "
                                     "AND direction='out'", (env["correlation_id"],)):
                self.transport.flush_events(event["message_id"])
        return result
