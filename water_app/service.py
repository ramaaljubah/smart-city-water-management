"""Wires the database, world, shared adapter, transport and the five agents together."""
from __future__ import annotations

import threading

from . import contracts as K
from .agents.w1_pressure_flow import PressureFlowAgent
from .agents.w2_water_quality import WaterQualityAgent
from .agents.w3_distribution_load import DistributionLoadAgent
from .agents.w4_maintenance_dispatch import MaintenanceDispatchAgent
from .agents.w5_citizen_support import CitizenSupportAgent
from .clock import clock
from .config import settings
from .db import Database
from .integration.adapter import IntegrationAdapter
from .integration.mock_partners import MockPartners
from .integration.transports import HubTransport, MockTransport
from .world import World


class WaterService:
    def __init__(self, db_path: str | None = None, mode: str | None = None, hub_client=None) -> None:
        self.lock = threading.RLock()
        self.db = Database(db_path or settings.db_path)
        self.world = World(self.db)
        self.adapter = IntegrationAdapter(self.db)
        self.partners = MockPartners(self.adapter, self.world.fx)
        self.mode = mode or settings.integration_mode
        if self.mode == "hub":
            if not settings.hub_url and hub_client is None:
                raise RuntimeError("INTEGRATION_MODE=hub requires HUB_URL")
            self.transport = HubTransport(self.adapter, settings.hub_url or "http://hub.test", settings.hub_api_key,
                                          settings.hub_poll_seconds, client=hub_client)
        else:
            self.transport = MockTransport(self.adapter, self.partners)
        self.adapter.transport = self.transport
        self.w1 = PressureFlowAgent(self.adapter, self.world)
        self.w2 = WaterQualityAgent(self.adapter, self.world)
        self.w3 = DistributionLoadAgent(self.adapter, self.world)
        self.w4 = MaintenanceDispatchAgent(self.adapter, self.world)
        self.w5 = CitizenSupportAgent(self.adapter, self.world)
        self.agents = {"W1": self.w1, "W2": self.w2, "W3": self.w3, "W4": self.w4, "W5": self.w5}
        if self.db.scalar("SELECT COUNT(*) FROM zones") == 0:
            self.world.seed()

    def start(self) -> None:
        if isinstance(self.transport, HubTransport):
            self.transport.start()

    def reset(self) -> None:
        with self.lock:
            self.db.reset()
            self.partners.reset()
            self.adapter.scenario_id = None
            self.adapter.queue.clear()
            for a in self.agents.values():
                a.state, a.last_action, a.last_active_at, a.errors = "idle", None, None, 0
            self.world.seed()

    # ---------------------------------------------------------------- read models
    def health(self) -> dict:
        db_ok = self.db.scalar("SELECT 1") == 1
        return {"status": "ok" if db_ok else "degraded", "module_id": K.MODULE, "schema_version": K.SCHEMA_VERSION,
                "time": clock.iso(), "integration_mode": self.mode, "transport": self.transport.status(),
                "agents": [{"agent_id": a.wire_id, "registered": True, "state": a.state, "healthy": a.state != "error"}
                           for a in self.agents.values()],
                "enabled_links": settings.enabled_links, "counters": self.adapter.health, "database": db_ok}

    def integration_links(self) -> list[dict]:
        out = []
        for link in K.LINKS:
            if not link.relationship_id:
                continue
            msgs = self.db.all("SELECT * FROM messages WHERE relationship_id=? AND msg_key=? ORDER BY seq DESC LIMIT 200",
                               (link.relationship_id, link.key))
            sender_wire = K.wire_of(link.sender)
            relevant = [m for m in msgs if (m["source_agent_id"] == sender_wire) or
                        (m["message_type"] in ("task_ack", "task_status") and link.kind == "task")]
            tasks = self.db.all("SELECT state, COUNT(*) n FROM tasks WHERE relationship_id=? AND task_type=? GROUP BY state",
                                (link.relationship_id, link.key)) if link.kind == "task" else []
            rejected = sum(1 for m in relevant if not m["accepted"])
            ids = [m["message_id"] for m in relevant] or ["-"]
            consumed = self.db.all(f"SELECT outcome, COUNT(*) n FROM partner_inbox WHERE message_id IN ({','.join('?' * len(ids))}) "
                                   "AND outcome NOT LIKE 'task_%' AND outcome NOT LIKE 'request:%' GROUP BY outcome", ids)
            last = relevant[0] if relevant else None
            out.append({"relationship_id": link.relationship_id, "key": link.key, "kind": link.kind.upper(),
                        "phase": link.phase, "sender": link.sender, "sender_id": sender_wire,
                        "receiver": link.receiver, "receiver_id": K.wire_of(link.receiver),
                        "direction": "outbound" if link.sender in K.WATER_AGENTS else "inbound",
                        "enabled": link.relationship_id in settings.enabled_links,
                        "partner": K.RELATIONSHIPS[link.relationship_id]["partner"],
                        "messages": len(relevant), "rejected": rejected,
                        "task_states": {t["state"]: t["n"] for t in tasks},
                        "partner_outcomes": {c["outcome"]: c["n"] for c in consumed},
                        "last_activity": last["created_at"] if last else None,
                        "last_status": (last["status"] or ("accepted" if last["accepted"] else "rejected")) if last else None,
                        "evidence": "local-mock" if self.mode == "mock" else "hub",
                        "joint_test": "not yet run with partner team" if self.mode == "mock" else "hub mode"})
        return out

    def snapshot(self) -> dict:
        zones = self.world.zones()
        pipes = self.world.pipes()
        for p in pipes:
            r = self.world.latest_reading("pressure_flow", p["asset_id"])
            p["reading"] = r["values_json"] if r else None
            p["reading_fresh"] = self.world.is_fresh(r)
        quality = {}
        for q in self.world.fx["quality_sensors"]:
            r = self.world.latest_reading("quality", q["asset_id"])
            quality[q["zone_id"]] = {"asset_id": q["asset_id"], "values": r["values_json"] if r else None,
                                     "observed_at": r["observed_at"] if r else None, "fresh": self.world.is_fresh(r)}
        hydrants = self.world.hydrants()
        for h in hydrants:
            r = self.world.latest_reading("hydrant", h["hydrant_id"])
            h["pressure_kpa"] = r["values_json"]["pressure_kpa"] if r else None
            h["fresh"] = self.world.is_fresh(r)
        tanks = self.world.tanks()
        incidents = self.db.all("SELECT * FROM incidents ORDER BY created_at DESC")
        active = [i for i in incidents if i["status"] not in ("resolved", "closed")]
        status = "critical" if any(i["severity"] == "critical" for i in active) else "alert" if active else "normal"
        return {"time": clock.iso(), "mode": self.mode, "network_status": status, "zones": zones, "pipes": pipes,
                "quality": quality, "hydrants": hydrants, "tanks": tanks, "pumps": self.db.all("SELECT * FROM pumps"),
                "segments": self.db.all("SELECT * FROM road_segments"), "depot": self.world.fx["depot"],
                "incidents": incidents, "active_incidents": len(active),
                "maintenance": self.w4.requests(), "energy": self.db.all("SELECT * FROM energy_status"),
                "agents": [a.describe() for a in self.agents.values()]}
