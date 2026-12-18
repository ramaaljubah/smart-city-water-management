"""W1 - Pressure and Flow Agent (water.pressure-flow)."""
from __future__ import annotations

from datetime import timedelta

from .. import contracts as K
from ..clock import clock, parse_time
from ..config import settings
from ..world import haversine_m
from .base import Agent


class PressureFlowAgent(Agent):
    short = "W1"
    name = "Pressure and Flow"
    responsibilities = [
        "Monitor simulated pipe pressure and flow; detect leaks and abnormal pressure drops",
        "Verify leak incidents using fresh, known sensor records (2 consecutive abnormal readings)",
        "Publish water.leak.detected (platform) and water.incident.verified (R20 -> C1)",
        "Answer water.hydrant.assess (R20, C3 -> W1) from dedicated hydrant fixtures only",
        "Verify citizen reports for W5 against sensor records",
    ]
    LEAK_PRESSURE_RATIO = 0.6     # pressure below 60% of baseline
    LEAK_FLOW_RATIO = 1.3         # flow above 130% of baseline
    CONSECUTIVE = 2

    def __init__(self, adapter, world) -> None:
        super().__init__(adapter, world)
        adapter.on("task_request", "water.hydrant.assess", self.on_hydrant_assess)

    # ---------------------------------------------------------------- sensor ingestion
    def ingest(self, asset_id: str, pressure_kpa: float, flow_lps: float, observed_at: str | None = None,
               observation_id: str | None = None) -> dict:
        pipe = self.world.pipe(asset_id)
        if not pipe:
            raise ValueError(f"unknown pipe asset {asset_id}")
        if not (K._is_num(pressure_kpa) and K._is_num(flow_lps)
                and 0 <= pressure_kpa <= 2000 and 0 <= flow_lps <= 1000):
            raise ValueError("reading outside physical sensor range")
        _, status = self.world.observe("pressure_flow", asset_id, pipe["zone_id"],
                                       {"pressure_kpa": pressure_kpa, "flow_lps": flow_lps},
                                       observed_at, observation_id)
        if status:
            if status == "duplicate":
                self.adapter.work.resume()
            return {"asset_id": asset_id, "status": status}
        return self.evaluate(asset_id)

    def classify(self, reading: dict, pipe: dict) -> str:
        v = reading["values_json"]
        low_p = v["pressure_kpa"] < pipe["baseline_kpa"] * self.LEAK_PRESSURE_RATIO
        high_f = v["flow_lps"] > pipe["baseline_lps"] * self.LEAK_FLOW_RATIO
        if low_p and high_f:
            return "leak_signature"
        if low_p:
            return "pressure_drop"
        return "normal"

    def evaluate(self, asset_id: str) -> dict:
        pipe = self.world.pipe(asset_id)
        recent = self.world.recent_readings("pressure_flow", asset_id, self.CONSECUTIVE)
        latest = recent[0] if recent else None
        if self.world.pressure_flow_values(latest) is None:
            self.decide("NOT_VERIFIED", f"{asset_id}: pressure or flow measurement missing")
            return {"asset_id": asset_id, "status": "incomplete_reading"}
        if not self.world.is_fresh(latest):
            self.decide("NOT_VERIFIED", f"{asset_id}: reading is stale or from the future")
            return {"asset_id": asset_id, "status": "stale_reading"}
        cls = self.classify(latest, pipe)
        if cls == "normal":
            if pipe["status"] == "suspected":
                self.db.update("pipes", "asset_id", asset_id, {"status": "normal"})
            self.mark("idle", f"{asset_id} normal")
            return {"asset_id": asset_id, "status": "normal"}
        consecutive = len(recent) == self.CONSECUTIVE and all(
            self.world.is_fresh(r) and self.world.pressure_flow_values(r) is not None
            and self.classify(r, pipe) != "normal" for r in recent)
        if not consecutive:
            self.db.update("pipes", "asset_id", asset_id, {"status": "suspected"})
            self.decide("SUSPECTED", f"{asset_id}: {cls}, awaiting confirming reading")
            return {"asset_id": asset_id, "status": "suspected", "signature": cls}
        self.adapter.work.resume(local=True)
        existing = self.world.open_incident("leak", asset_id=asset_id)
        if existing:
            return {"asset_id": asset_id, "status": "already_verified", "incident_id": existing["incident_id"]}
        pending = self.adapter.work.pending_incident("W1", asset_id)
        if pending:
            return self.adapter.work.finish_incident(pending)
        return self.verify_leak(pipe, latest, cls)

    def verify_leak(self, pipe: dict, reading: dict, signature: str) -> dict:
        v = reading["values_json"]
        cid = self.new_correlation()
        severity = "critical" if v["pressure_kpa"] < pipe["baseline_kpa"] * 0.4 else "major"
        location = self.world.pipe_midpoint(pipe["asset_id"])
        return self.adapter.create_incident(
            agent="W1", category="water-leak", location=location, correlation_id=cid, scenario_id="SCN-water-road-01",
            context={"pipe": pipe, "reading": reading, "signature": signature, "severity": severity})

    def confirm_leak(self, record: dict, context: dict, hub_incident_id: str | None) -> dict:
        pipe, reading = context["pipe"], context["reading"]
        signature, severity = context["signature"], context["severity"]
        cid, location, v = record["correlation_id"], record["location"], reading["values_json"]
        incident = self.world.new_incident(kind="leak", asset_id=pipe["asset_id"], zone_id=pipe["zone_id"],
                                           severity=severity, detected_by=self.wire_id, correlation_id=cid,
                                           location=location, detail={"signature": signature, **v},
                                           incident_id=hub_incident_id)
        iid = incident["incident_id"]
        self.db.update("pipes", "asset_id", pipe["asset_id"], {"status": "leak"})
        self.decide("LEAK_VERIFIED", f"{pipe['asset_id']} {signature} ({v['pressure_kpa']} kPa, {v['flow_lps']} L/s)",
                    correlation_id=cid)
        self.adapter.publish_event(source="W1", key="water.leak.detected", correlation_id=cid, incident_id=iid,
                                   location=location,
                                   payload={"asset_id": pipe["asset_id"], "zone_id": pipe["zone_id"],
                                            "pressure_kpa": v["pressure_kpa"], "flow_lps": v["flow_lps"],
                                            "observed_at": reading["observed_at"]})
        ctx = {"incident": incident, "pipe": pipe, "reading": reading}
        self.handoff("W4", "Leak verified - assess repair", ctx, cid, iid)
        self.handoff("W3", "Leak verified - assess distribution", ctx, cid, iid)
        self.adapter.publish_event(source="W1", key="water.incident.verified", correlation_id=cid, incident_id=iid,
                                   location=location,
                                   payload={"asset_id": pipe["asset_id"], "zone_id": pipe["zone_id"], "category": "leak",
                                            "observed_at": reading["observed_at"], "severity": severity,
                                            "source_ref": reading["source_ref"]})
        return {"asset_id": pipe["asset_id"], "status": "leak_verified", "incident_id": iid, "correlation_id": cid}

    # ---------------------------------------------------------------- W5 -> W1 report verification
    def on_handoff(self, env: dict, context: dict) -> None:
        if context.get("type") != "verify_report":
            return
        report = context["report"]
        result = self.verify_report(report)
        self.adapter.local_decision("W1", f"Report {report['report_id']}: {result['outcome']}",
                                    env["correlation_id"], status="completed")
        context["outcome"] = result

    def verify_report(self, report: dict) -> dict:
        pipes = [p for p in self.world.pipes()
                 if (report.get("asset_id") and p["asset_id"] == report["asset_id"]) or
                 (not report.get("asset_id") and p["zone_id"] == report["zone_id"])]
        evidence = []
        for p in pipes:
            r = self.world.latest_reading("pressure_flow", p["asset_id"])
            if self.world.is_fresh(r) and self.world.pressure_flow_values(r) is not None:
                evidence.append({"asset_id": p["asset_id"], "classification": self.classify(r, p),
                                 "observed_at": r["observed_at"], "reading_id": r["id"]})
        if not evidence:
            return {"outcome": "unverified", "reason": "no fresh sensor record for the reported location", "evidence": []}
        abnormal = [e for e in evidence if e["classification"] != "normal"]
        if report["category"] in ("leak", "low_pressure", "no_water", "burst_pipe"):
            if abnormal:
                return {"outcome": "verified", "reason": "matching abnormal sensor record", "evidence": abnormal}
            return {"outcome": "not_confirmed", "reason": "fresh sensor records are normal", "evidence": evidence}
        return {"outcome": "unverified", "reason": "category not measurable by pressure/flow sensors", "evidence": evidence}

    # ---------------------------------------------------------------- R20 water.hydrant.assess (provider)
    def on_hydrant_assess(self, req: dict) -> None:
        p = req["payload"]
        point, radius = p["incident_point"], p["radius_m"]
        nearby = []
        for h in self.world.hydrants():
            if not h["dedicated"] or h["status"] != "in_service" or K._check_point(h["location"]):
                continue
            d = haversine_m(point, h["location"])
            if d <= radius:
                nearby.append((d, self.world.hydrant_observation(h)))
        fresh = [(distance, observation) for distance, observation in nearby
                 if self.world.is_hydrant_fresh(observation)]
        if nearby and not fresh:
            self.adapter.provider_reject(req, "STALE_DATA")
            self.decide("STALE_DATA", f"{len(nearby)} hydrant(s) in radius, none with valid fresh pressure",
                        correlation_id=req["correlation_id"])
            return
        self.adapter.provider_ack(req, "W1")
        fresh.sort(key=lambda x: x[0])
        hydrants = [observation for _, observation in fresh]
        now = clock.now()
        observed_at = min((x["observed_at"] for x in hydrants), key=parse_time, default=clock.iso(now))
        valid_until = min((x["valid_until"] for x in hydrants), key=parse_time,
                          default=clock.iso(now + timedelta(seconds=settings.freshness_seconds)))
        self.adapter.provider_result(req, "W1", {"hydrants": hydrants, "observed_at": observed_at,
                                                 "valid_until": valid_until,
                                                 "source_ref": self.world.fx["source_refs"]["hydrants"]})
        self.decide("HYDRANTS_RETURNED", f"{len(hydrants)} dedicated hydrant(s) within {radius} m (advisory data only)",
                    correlation_id=req["correlation_id"])
