"""Wires the database, world, shared adapter, transport and the five agents together."""
from __future__ import annotations

import sqlite3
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
from .integration.adapter import IntegrationAdapter, Rejection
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
            self.transport = HubTransport(self.adapter, settings.hub_url, settings.hub_api_key,
                                          settings.hub_poll_seconds, service_lock=self.lock, client=hub_client,
                                          on_poll=self._reconcile_road_states)
        else:
            self.transport = MockTransport(self.adapter, self.partners)
        self.adapter.transport = self.transport
        self.w1 = PressureFlowAgent(self.adapter, self.world)
        self.w2 = WaterQualityAgent(self.adapter, self.world)
        self.w3 = DistributionLoadAgent(self.adapter, self.world)
        self.w4 = MaintenanceDispatchAgent(self.adapter, self.world)
        self.w5 = CitizenSupportAgent(self.adapter, self.world)
        self.agents = {"W1": self.w1, "W2": self.w2, "W3": self.w3, "W4": self.w4, "W5": self.w5}
        self.world.initialize()
        self._record_startup_activity()
        self.adapter.work.bind(self.world, {"W1": self.w1.confirm_leak, "W2": self.w2.confirm_alert},
                               self.w5._apply_outcome)
        self.adapter.work.resume(startup=True)

    def _record_startup_activity(self) -> None:
        with self.db.transaction():
            for agent in self.agents.values():
                prior = self.db.one("SELECT m.envelope FROM agent_activity a JOIN messages m ON m.message_id=a.message_id "
                                    "WHERE a.agent_id=? AND a.action='startup' AND m.direction='out'", (agent.wire_id,))
                if prior is None:
                    self.adapter.activity(agent.short, "startup", "Agent initialized locally", "idle")
                elif isinstance(self.transport, HubTransport) and not self.db.scalar(
                    "SELECT 1 FROM hub_event_outbox WHERE message_id=?", (prior["envelope"]["message_id"],)
                ):
                    self.transport.to_platform(prior["envelope"])

    def start(self) -> None:
        if isinstance(self.transport, HubTransport):
            self.transport.start([
                {"agent_id": agent.wire_id, "module_id": K.MODULE, "display_name": agent.name,
                 "role": agent.responsibilities[0]}
                for agent in self.agents.values()
            ])

    def reset(self) -> None:
        if self.mode != "mock":
            raise Rejection("CONFLICT", "Simulation reset requires local mock mode.", 409)
        with self.lock:
            self.db.reset()
            self.partners.reset()
            self.adapter.scenario_id = None
            self.adapter.queue.clear()
            for a in self.agents.values():
                a.state, a.last_action, a.last_active_at, a.errors = "idle", None, None, 0
            self.world.seed()
            self._record_startup_activity()

    # ---------------------------------------------------------------- read models
    def health(self) -> dict:
        try:
            db_ok = self.db.scalar("SELECT 1") == 1
        except sqlite3.Error:
            db_ok = False
        agents = [{"agent_id": a.wire_id, "state": a.state, "healthy": a.state != "error", **a.registration()}
                  for a in self.agents.values()]
        transport = self.transport.status()
        ready = db_ok and (self.mode == "mock" or
                           (transport["polling_ready"] and all(agent["hub_registered"] for agent in agents)))
        return {"status": "ok" if ready else "degraded", "module_id": K.MODULE, "version": K.SCHEMA_VERSION,
                "schema_version": K.SCHEMA_VERSION,
                "time": clock.iso(), "integration_mode": self.mode, "transport": transport,
                "agents": agents,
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
            last_status = (last["status"] or ("accepted" if last["accepted"] else "rejected")) if last else None
            if (isinstance(self.transport, HubTransport) and last and last["accepted"]
                    and last["direction"] == "out" and last["message_type"] == "event"):
                self.transport.add_event_delivery_status([last])
                delivery = last["delivery"]
                last_status = f"hub_{delivery['status']}" if delivery else "validated_locally"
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
                        "last_status": last_status,
                        "evidence": "local-mock" if self.mode == "mock" else "hub",
                        "joint_test": "not yet run with partner team" if self.mode == "mock" else "hub mode"})
        return out

    def _reconcile_road_states(self) -> None:
        self.w4.apply_due_road_states()

    def snapshot(self) -> dict:
        maintenance = self.w4.requests()
        zones = self.world.zones()
        for zone in zones:
            zone["quality_state"] = self.world.zone_quality_state(zone)
            zone["availability_fresh"] = self.w3._allocation_fresh(zone)
        pipes = self.world.pipes()
        for p in pipes:
            r = self.world.latest_reading("pressure_flow", p["asset_id"])
            raw = r["values_json"] if r and isinstance(r["values_json"], dict) else {}
            readings = {key: raw[key] for key in ("pressure_kpa", "flow_lps")
                        if K._is_num(raw.get(key)) and raw[key] >= 0}
            p["reading"] = readings or None
            p["reading_fresh"] = bool(readings) and self.world.is_fresh(r)
            p["reading_complete"] = len(readings) == 2
        quality = {}
        for q in self.world.fx["quality_sensors"]:
            samples = self.world.quality_samples(q["asset_id"])
            values = self.world.quality_values(samples)
            r = samples[0] if samples else self.world.latest_reading("quality", q["asset_id"])
            quality[q["zone_id"]] = {"asset_id": q["asset_id"], "values": values or None,
                                     "observed_at": r["observed_at"] if r else None, "fresh": bool(values)}
        hydrants = self.world.hydrants()
        for h in hydrants:
            observation = self.world.hydrant_observation(h)
            h["pressure_kpa"] = observation["pressure_kpa"] if observation else None
            h["fresh"] = self.world.is_hydrant_fresh(observation)
        tanks = self.world.tanks()
        incidents = self.db.all("SELECT * FROM incidents ORDER BY created_at DESC")
        active = [i for i in incidents if i["status"] not in ("resolved", "closed")]
        disrupted = any(z["service_state"] != "normal" for z in zones)
        status = "critical" if any(i["severity"] == "critical" for i in active) else "alert" if active or disrupted else "normal"
        energy = [{**row, "fresh": self.world.is_fresh(row)} for row in self.db.all("SELECT * FROM energy_status")]
        return {"time": clock.iso(), "mode": self.mode, "network_status": status, "zones": zones, "pipes": pipes,
                "quality": quality, "hydrants": hydrants, "tanks": tanks, "pumps": self.db.all("SELECT * FROM pumps"),
                "segments": self.db.all("SELECT * FROM road_segments"), "depot": self.world.fx["depot"],
                "incidents": incidents, "active_incidents": len(active),
                "maintenance": maintenance, "energy": energy,
                "agents": [a.describe() for a in self.agents.values()]}
