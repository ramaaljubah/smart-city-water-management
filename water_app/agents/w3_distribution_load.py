"""W3 - Distribution and Load Agent (water.distribution-load)."""
from __future__ import annotations

import uuid
from datetime import timedelta

from ..clock import clock, parse_time
from ..config import settings
from .base import Agent


class DistributionLoadAgent(Agent):
    short = "W3"
    name = "Distribution and Load"
    responsibilities = [
        "Own simulated water distribution and zone availability",
        "Publish time-bounded water.irrigation.availability to A4 (R22, Phase 1)",
        "Answer water.irrigation.assess from A4 (R22, Phase 2) - assessment, not reservation",
        "Consume energy.supply.status (E1) and request energy.capacity.assess (E5) (R14)",
        "Publish zone-level water.consumption.summary to ED1 (R19)",
        "Plan simulated redistribution only - no physical pump control or power reservation",
    ]
    LEAK_AVAILABILITY_FACTOR = 0.4   # 20 m3 -> 8 m3 in the shared scenario
    REDISTRIBUTION_PUMP = "PUMP-DEMO-01"
    REDISTRIBUTION_KW = 12

    def __init__(self, adapter, world) -> None:
        super().__init__(adapter, world)
        adapter.on("task_request", "water.irrigation.assess", self.on_irrigation_assess)
        adapter.on("event", "energy.supply.status", self.on_supply_status)
        adapter.on_task_update("energy.capacity.assess", self.on_capacity_update)

    # ---------------------------------------------------------------- R22 availability (publisher)
    def publish_irrigation_availability(self, zone_id: str, correlation_id: str | None = None,
                                        window_minutes: int = 52, incident_id: str | None = None) -> dict:
        zone = self.world.zone(zone_id)
        if not zone:
            raise ValueError(f"unknown zone {zone_id}")
        now = clock.now()
        window_end = now + timedelta(minutes=window_minutes)
        valid_until = min(window_end, now + timedelta(seconds=settings.freshness_seconds))
        unsafe = zone["quality_state"] != "safe"
        payload = {"zone_id": zone_id, "available_m3": None if unsafe else zone["available_m3"],
                   "window_start": clock.iso(now), "window_end": clock.iso(window_end),
                   "quality_state": "unsafe" if unsafe else "safe", "observed_at": clock.iso(now),
                   "valid_until": clock.iso(valid_until)}
        self.world.update_zone(zone_id, availability_observed_at=clock.iso(now), availability_valid_until=clock.iso(valid_until))
        if unsafe:
            self.decide("HOLD", f"{zone_id}: unsafe quality - irrigation availability withheld (null)",
                        correlation_id=correlation_id)
        env = self.adapter.publish_event(source="W3", key="water.irrigation.availability", payload=payload,
                                         correlation_id=correlation_id or str(uuid.uuid4()), incident_id=incident_id)
        self.mark("active", f"availability {zone_id}: {payload['available_m3']} m3 ({payload['quality_state']})")
        return env

    def set_availability(self, zone_id: str, available_m3: float, correlation_id: str | None = None,
                         incident_id: str | None = None) -> dict:
        if available_m3 < 0:
            raise ValueError("available_m3 must be >= 0")
        self.world.update_zone(zone_id, available_m3=available_m3)
        return self.publish_irrigation_availability(zone_id, correlation_id, incident_id=incident_id)

    # ---------------------------------------------------------------- R22 assessment (provider)
    def on_irrigation_assess(self, req: dict) -> None:
        p = req["payload"]
        zone = self.world.zone(p["zone_id"])
        ws, we = parse_time(p["window_start"]), parse_time(p["window_end"])
        if not zone or we <= ws or p["required_m3"] <= 0:
            self.adapter.provider_reject(req, "INVALID_INPUT")
            self.decide("REJECTED", f"irrigation assess invalid input for {p['zone_id']}", correlation_id=req["correlation_id"])
            return
        if not zone["availability_valid_until"] or parse_time(zone["availability_valid_until"]) <= clock.now():
            self.adapter.provider_reject(req, "STALE_DATA")
            self.decide("STALE_DATA", f"{zone['zone_id']}: no valid availability record", correlation_id=req["correlation_id"])
            return
        self.adapter.provider_ack(req, "W3")
        unsafe = zone["quality_state"] != "safe"
        available = None if unsafe else zone["available_m3"]
        valid_until = min(parse_time(zone["availability_valid_until"]), we)
        if valid_until <= clock.now():
            valid_until = parse_time(zone["availability_valid_until"])
        result = {"zone_id": zone["zone_id"], "available_m3": available, "quality_state": "unsafe" if unsafe else "safe",
                  "window_start": p["window_start"], "window_end": p["window_end"], "valid_until": clock.iso(valid_until),
                  "source_ref": self.world.fx["source_refs"]["water_sensors"]}
        self.adapter.provider_result(req, "W3", result)
        if unsafe:
            note = "unsafe quality - requester must HOLD"
        elif available < p["required_m3"]:
            note = f"requested {p['required_m3']} m3 > available {available} m3 - limit to {available} or hold"
        else:
            note = f"requested {p['required_m3']} m3 within available {available} m3"
        self.decide("ASSESSED", note + " (assessment only, no reservation)", correlation_id=req["correlation_id"])

    # ---------------------------------------------------------------- R14 energy
    def on_supply_status(self, env: dict) -> None:
        p = env["payload"]
        self.db.insert("energy_status", {"facility_id": p["facility_id"], "asset_id": p.get("asset_id"),
                                         "supply_state": p["supply_state"], "backup_state": p["backup_state"],
                                         "available_kw": p["available_kw"], "observed_at": p["observed_at"],
                                         "valid_until": p["valid_until"], "source_ref": p["source_ref"],
                                         "message_id": env["message_id"]}, replace=True)
        self.mark("active", f"supply status {p['facility_id']}: {p['supply_state']} {p['available_kw']} kW")

    def energy_state(self, facility_id: str) -> tuple[str, dict | None]:
        row = self.db.one("SELECT * FROM energy_status WHERE facility_id=?", (facility_id,))
        if not row:
            return "unknown", None
        if parse_time(row["valid_until"]) <= clock.now():
            return "expired", row
        if row["supply_state"] not in ("available",) or row["available_kw"] is None:
            return "unknown" if row["supply_state"] == "unknown" or row["available_kw"] is None else "unavailable", row
        return "valid", row

    def request_pump_capacity(self, required_kw: float, correlation_id: str, incident_id: str | None = None,
                              asset_id: str | None = None, window_minutes: int = 52, purpose: str = "redistribution") -> dict:
        pump = self.world.pump(asset_id or self.REDISTRIBUTION_PUMP)
        now = clock.now()
        payload = {"facility_id": pump["facility_id"], "asset_id": pump["asset_id"], "required_kw": required_kw,
                   "window_start": clock.iso(now), "window_end": clock.iso(now + timedelta(minutes=window_minutes))}
        self.mark("waiting", f"E5 capacity request {required_kw} kW")
        return self.adapter.send_task(source="W3", key="energy.capacity.assess", payload=payload,
                                      correlation_id=correlation_id, incident_id=incident_id,
                                      context={"purpose": purpose, "required_kw": required_kw, "facility_id": pump["facility_id"]})

    def on_capacity_update(self, task: dict, env: dict | None) -> None:
        cid, iid = task["correlation_id"], task["incident_id"]
        ctx = task["context"] or {}
        if task["state"] == "accepted":
            self.mark("waiting", "E5 accepted - awaiting result")
            return
        if task["state"] in ("rejected", "timeout", "failed", "stale_result"):
            self._hold(f"E5 capacity task {task['state']} ({task['reason_code']})", cid, iid, ctx)
            return
        p = env["payload"]
        energy_state, _ = self.energy_state(ctx.get("facility_id", ""))
        if p["capacity_state"] != "available":
            self._hold(f"capacity {p['capacity_state']}: required {ctx.get('required_kw')} kW, available {p['available_kw']} kW",
                       cid, iid, ctx)
            return
        if energy_state != "valid":
            self._hold(f"E1 supply status is {energy_state}", cid, iid, ctx)
            return
        self.decide("PLAN_REDISTRIBUTION",
                    f"{ctx.get('required_kw')} kW <= {p['available_kw']} kW valid until {p['valid_until']} "
                    f"(simulated plan only; no pump control, no reservation)", ctx, cid, iid, publish=True)
        if ctx.get("zone_id"):
            self.world.update_zone(ctx["zone_id"], service_state="reduced",
                                   restoration_eta=clock.iso(clock.now() + timedelta(hours=3)))
            self.handoff("W5", "Distribution plan updated (simulated redistribution)",
                         {"zone_id": ctx["zone_id"], "service_state": "reduced",
                          "restoration_eta": clock.iso(clock.now() + timedelta(hours=3)),
                          "decision": "PLAN_REDISTRIBUTION"}, cid, iid)

    def _hold(self, reason: str, cid: str, iid: str | None, ctx: dict) -> None:
        self.decide("HOLD", reason, ctx, cid, iid, publish=True)
        if ctx.get("zone_id"):
            self.handoff("W5", "Redistribution on hold", {"zone_id": ctx["zone_id"], "service_state": "interrupted",
                                                          "restoration_eta": None, "decision": "HOLD", "reason": reason},
                         cid, iid)

    # ---------------------------------------------------------------- internal hand-offs
    def on_handoff(self, env: dict, context: dict) -> None:
        cid, iid = env["correlation_id"], env.get("incident_id")
        sender = env["source_agent_id"]
        if sender == "water.pressure-flow":            # W1 leak verified
            pipe = context["pipe"]
            zone = self.world.zone(pipe["zone_id"])
            self.world.update_zone(zone["zone_id"], service_state="interrupted")
            new_avail = round(zone["available_m3"] * self.LEAK_AVAILABILITY_FACTOR, 1)
            self.set_availability(zone["zone_id"], new_avail, cid, incident_id=iid)
            self.handoff("W5", "Distribution status: supply interrupted in zone",
                         {"zone_id": zone["zone_id"], "service_state": "interrupted", "restoration_eta": None}, cid, iid)
            self.request_pump_capacity(self.REDISTRIBUTION_KW, cid, iid, purpose="leak redistribution")
            task = self.db.one("SELECT * FROM tasks WHERE correlation_id=? AND task_type='energy.capacity.assess' ORDER BY created_at DESC LIMIT 1", (cid,))
            if task:
                ctx = {**task["context"], "zone_id": zone["zone_id"]}
                self.db.update("tasks", "task_id", task["task_id"], {"context": ctx})
                if task["state"] in ("completed", "rejected", "stale_result"):
                    # result already arrived synchronously (mock); re-run decision with zone context
                    task["context"] = ctx
                    self.on_capacity_update(task, task["result"])
        elif sender == "water.water-quality":          # W2 quality state change
            zone_id = context["zone_id"]
            self.publish_irrigation_availability(zone_id, cid, incident_id=iid)
            if context["quality_state"] == "unsafe":
                self.decide("HOLD", f"{zone_id}: unsafe quality - allocations held", correlation_id=cid,
                            incident_id=iid, publish=True)
                self.handoff("W5", "Distribution: allocations held for unsafe quality",
                             {"zone_id": zone_id, "service_state": "advisory", "restoration_eta": None}, cid, iid)

    # ---------------------------------------------------------------- R19 consumption summary
    def publish_consumption_summary(self, zone_id: str, correlation_id: str | None = None,
                                    provenance: dict | None = None) -> dict:
        rows = self.db.all("SELECT * FROM consumption WHERE zone_id=? ORDER BY window_start", (zone_id,))
        if not rows:
            raise ValueError(f"no consumption data for {zone_id}")
        prov = {"source_ref": rows[0]["source_ref"], "data_kind": rows[0]["data_kind"]}
        if provenance is not None:
            prov.update(provenance)
        if not prov.get("source_ref") or prov.get("data_kind") not in ("observed", "forecast"):
            self.decide("REJECTED", f"{zone_id}: consumption dataset has missing/invalid provenance - not published",
                        correlation_id=correlation_id)
            raise ValueError("missing or invalid data provenance")
        payload = {"dataset_id": f"DATA-WATER-{zone_id[-2:]}-{rows[0]['window_start'][:13].replace('-', '').replace('T', '')}",
                   "zone_id": zone_id, "volume_m3": round(sum(r["volume_m3"] for r in rows), 1),
                   "window_start": rows[0]["window_start"], "window_end": rows[-1]["window_end"],
                   "source_ref": prov["source_ref"], "data_kind": prov["data_kind"]}
        env = self.adapter.publish_event(source="W3", key="water.consumption.summary", payload=payload,
                                         correlation_id=correlation_id or str(uuid.uuid4()))
        self.mark("active", f"consumption summary {zone_id}: {payload['volume_m3']} m3")
        return env
