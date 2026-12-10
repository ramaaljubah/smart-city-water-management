"""W2 - Water Quality Agent (water.water-quality)."""
from __future__ import annotations

from ..clock import clock, parse_time
from .base import Agent

SEVERITY_ORDER = {"normal": 0, "minor": 1, "major": 2, "critical": 3}
PARAMS = {  # parameter -> (unit, physical range)
    "chlorine_mg_l": ("mg/L", (0, 20)),
    "turbidity_ntu": ("NTU", (0, 1000)),
    "ph": ("pH", (0, 14)),
}
WIRE_PARAMETER = {"chlorine_mg_l": "chlorine", "turbidity_ntu": "turbidity", "ph": "ph"}


def classify_parameter(name: str, value: float) -> str:
    if name == "turbidity_ntu":
        return "normal" if value <= 1 else "minor" if value <= 4 else "major" if value <= 10 else "critical"
    if name == "chlorine_mg_l":
        if 0.2 <= value <= 5:
            return "normal"
        if 0.1 <= value < 0.2:
            return "minor"
        return "major"
    if name == "ph":
        if 6.5 <= value <= 8.5:
            return "normal"
        if 6.0 <= value < 6.5 or 8.5 < value <= 9.0:
            return "minor"
        return "critical" if value < 5 or value > 10 else "major"
    raise ValueError(name)


class WaterQualityAgent(Agent):
    short = "W2"
    name = "Water Quality"
    responsibilities = [
        "Monitor simulated chlorine, turbidity and pH readings",
        "Verify readings (known sensor, fresh, physically valid) and classify severity",
        "Publish water.quality.alert and water.incident.verified to Emergency C1 (R20) for major/critical alerts",
        "Notify W3 (hold unsafe allocations) and W5 (public advisory)",
    ]

    def ingest(self, asset_id: str, values: dict, observed_at: str | None = None) -> dict:
        sensors = {q["asset_id"]: q["zone_id"] for q in self.world.fx["quality_sensors"]}
        if asset_id not in sensors:
            raise ValueError(f"unknown quality sensor {asset_id}")
        clean = {}
        for k, v in values.items():
            if k not in PARAMS:
                raise ValueError(f"unknown parameter {k}")
            lo, hi = PARAMS[k][1]
            if not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"{k}={v} outside physical range")
            clean[k] = float(v)
        prev = self.world.latest_reading("quality", asset_id)
        merged = {**(prev["values_json"] if prev else {}), **clean}
        obs = parse_time(observed_at) if observed_at else clock.now()
        self.world.add_reading("quality", asset_id, sensors[asset_id], merged, obs)
        return self.evaluate(asset_id)

    def evaluate(self, asset_id: str) -> dict:
        reading = self.world.latest_reading("quality", asset_id)
        if not self.world.is_fresh(reading):
            self.decide("NOT_VERIFIED", f"{asset_id}: quality reading stale")
            return {"asset_id": asset_id, "status": "stale_reading"}
        zone_id = reading["zone_id"]
        findings = {k: classify_parameter(k, v) for k, v in reading["values_json"].items()}
        severity = max(findings.values(), key=lambda s: SEVERITY_ORDER[s])
        zone = self.world.zone(zone_id)
        open_inc = self.world.open_incident("quality", zone_id=zone_id)
        if severity == "normal":
            if open_inc:
                prev = self.world.recent_readings("quality", asset_id, 2)
                if len(prev) == 2 and all(self.world.is_fresh(r) and all(
                        classify_parameter(k, v) == "normal" for k, v in r["values_json"].items()) for r in prev):
                    self.world.set_incident_status(open_inc["incident_id"], "resolved")
                    self.world.update_zone(zone_id, quality_state="safe")
                    cid = open_inc["correlation_id"]
                    ctx = {"zone_id": zone_id, "quality_state": "safe", "incident": open_inc}
                    self.decide("QUALITY_RESTORED", f"{zone_id}: two consecutive normal readings", correlation_id=cid)
                    self.handoff("W3", "Quality restored - allocations may resume", ctx, cid, open_inc["incident_id"])
                    self.handoff("W5", "Quality restored - update public status", ctx, cid, open_inc["incident_id"])
                    return {"asset_id": asset_id, "status": "restored"}
            self.mark("idle", f"{asset_id} quality normal")
            return {"asset_id": asset_id, "status": "normal"}
        if severity == "minor":
            self.decide("MONITOR", f"{zone_id}: minor deviation {findings}")
            return {"asset_id": asset_id, "status": "minor", "findings": findings}
        if open_inc:
            return {"asset_id": asset_id, "status": "already_alerted", "incident_id": open_inc["incident_id"]}
        return self._raise_alert(asset_id, zone, reading, findings, severity)

    def _raise_alert(self, asset_id: str, zone: dict, reading: dict, findings: dict, severity: str) -> dict:
        cid = self.new_correlation()
        location = zone["center"]
        incident = self.world.new_incident(kind="quality", asset_id=asset_id, zone_id=zone["zone_id"], severity=severity,
                                           detected_by=self.wire_id, correlation_id=cid, location=location,
                                           detail={"findings": findings, "values": reading["values_json"]})
        iid = incident["incident_id"]
        self.world.update_zone(zone["zone_id"], quality_state="unsafe")
        self.decide("QUALITY_ALERT", f"{zone['zone_id']} {severity}: {findings}", correlation_id=cid)
        self.adapter.create_incident(agent="W2", category="water-quality", location=location, correlation_id=cid)
        ctx = {"zone_id": zone["zone_id"], "quality_state": "unsafe", "incident": incident, "findings": findings}
        self.handoff("W3", "Unsafe quality - hold allocations", ctx, cid, iid)
        for param, sev in findings.items():
            if SEVERITY_ORDER[sev] >= SEVERITY_ORDER["major"]:
                self.adapter.publish_event(
                    source="W2", key="water.quality.alert", correlation_id=cid, incident_id=iid, location=location,
                    payload={"zone_id": zone["zone_id"], "parameter": WIRE_PARAMETER[param],
                             "measured_value": reading["values_json"][param], "unit": PARAMS[param][0],
                             "severity": sev, "observed_at": reading["observed_at"], "source_ref": reading["source_ref"]})
        self.adapter.publish_event(
            source="W2", key="water.incident.verified", correlation_id=cid, incident_id=iid, location=location,
            payload={"asset_id": asset_id, "zone_id": zone["zone_id"], "category": "water_quality",
                     "observed_at": reading["observed_at"], "severity": severity, "source_ref": reading["source_ref"]})
        self.handoff("W5", "Quality advisory for affected zone", ctx, cid, iid)
        return {"asset_id": asset_id, "status": "alert", "severity": severity, "incident_id": iid, "correlation_id": cid}
