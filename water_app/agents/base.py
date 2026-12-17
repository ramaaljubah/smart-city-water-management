from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from .. import contracts as K
from ..clock import clock

if TYPE_CHECKING:  # pragma: no cover
    from ..integration.adapter import IntegrationAdapter
    from ..world import World


class Agent:
    short: str = ""
    name: str = ""
    responsibilities: list[str] = []

    def __init__(self, adapter: "IntegrationAdapter", world: "World") -> None:
        self.adapter = adapter
        self.world = world
        self.db = world.db
        self.wire_id = K.WATER_AGENTS[self.short]
        self.state = "idle"
        self.last_action: str | None = None
        self.last_active_at: str | None = None
        self.errors = 0
        adapter.on_handoff(self.short, self._on_handoff)

    # ---- helpers ---------------------------------------------------------------------
    def mark(self, state: str, action: str) -> None:
        self.state = state
        self.last_action = action
        self.last_active_at = clock.iso()

    def handoff(self, dst: str, summary: str, context: dict, correlation_id: str, incident_id: str | None = None):
        self.mark("active", f"→ {dst}: {summary}")
        return self.adapter.handoff(self.short, dst, summary, context, correlation_id, incident_id)

    def decide(self, decision: str, reason: str, context: dict | None = None, correlation_id: str | None = None,
               incident_id: str | None = None, publish: bool = False) -> None:
        self.adapter.decision(self.short, decision, reason, context, correlation_id)
        self.mark("waiting" if decision == "HOLD" else "active", f"{decision}: {reason}")
        if publish and correlation_id:
            self.adapter.local_decision(self.short, f"{decision}: {reason}", correlation_id, incident_id,
                                        status="waiting" if decision == "HOLD" else "completed")

    @staticmethod
    def new_correlation() -> str:
        return str(uuid.uuid4())

    def _on_handoff(self, env: dict, context: dict) -> None:
        self.mark("active", f"← {K.WIRE_TO_SHORT.get(env['source_agent_id'])}: {env['payload']['summary']}")
        try:
            self.on_handoff(env, context)
        except Exception as e:  # keep the bus alive, record the failure
            self.errors += 1
            self.state = "error"
            self.adapter.decision(self.short, "ERROR", repr(e), context, env.get("correlation_id"))
            raise

    def on_handoff(self, env: dict, context: dict) -> None:  # pragma: no cover - overridden
        pass

    def registration(self) -> dict[str, bool]:
        confirmed = self.wire_id in getattr(self.adapter.transport, "registered_agents", ())
        return {"local_initialized": True, "hub_registered": confirmed, "registered": confirmed}

    def describe(self) -> dict:
        sent = self.db.scalar("SELECT COUNT(*) FROM messages WHERE source_agent_id=? AND direction='out'", (self.wire_id,))
        keys = sorted({lk.key for lk in K.LINKS if lk.receiver == self.short}) or ["-"]
        qs = ",".join("?" for _ in keys)
        received_ext = self.db.scalar(
            f"SELECT COUNT(*) FROM messages m WHERE m.direction='in' AND m.accepted=1 AND ("
            f"(m.message_type IN ('event','task_request') AND m.msg_key IN ({qs})) OR "
            f"m.task_id IN (SELECT task_id FROM tasks WHERE water_agent=? AND role='requester'))",
            (*keys, self.wire_id))
        received_int = self.db.scalar("SELECT COUNT(*) FROM agent_activity WHERE action='local_handoff' AND counterpart=?",
                                      (self.wire_id,))
        pending = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE water_agent=? AND role='requester' "
                                 "AND state IN ('requested','accepted','in_progress','waiting')",
                                 (self.wire_id,))
        done = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE water_agent=? AND state='completed'", (self.wire_id,))
        failed = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE water_agent=? "
                                "AND state IN ('rejected','timeout','failed','cancelled','stale_result')",
                                (self.wire_id,))
        return {"short": self.short, "agent_id": self.wire_id, "name": self.name, "state": self.state,
                "last_action": self.last_action, "last_active_at": self.last_active_at,
                "responsibilities": self.responsibilities, **self.registration(), "healthy": self.state != "error",
                "counters": {"sent": sent, "received": (received_ext or 0) + (received_int or 0),
                             "tasks_pending": pending, "tasks_completed": done, "tasks_failed": failed,
                             "errors": self.errors}}
