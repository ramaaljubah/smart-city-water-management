"""W2 - Water Quality Agent (water.water-quality)."""
from __future__ import annotations

from contextlib import nullcontext

from .. import contracts as K
from ..clock import clock, parse_time
from ..world import QUALITY_RANGES
from .base import Agent

SEVERITY_ORDER = {"normal": 0, "minor": 1, "major": 2, "critical": 3}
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

    def ingest(self, asset_id: str, values: dict, observed_at: str | None = None,
               observation_id: str | None = None) -> dict:
        sensors = {q["asset_id"]: q["zone_id"] for q in self.world.fx["quality_sensors"]}
        if asset_id not in sensors:
            raise ValueError(f"unknown quality sensor {asset_id}")
        if not values:
            raise ValueError("at least one quality measurement is required")
        clean = {}
        for k, v in values.items():
            if k not in QUALITY_RANGES:
                raise ValueError(f"unknown parameter {k}")
            lo, hi = QUALITY_RANGES[k]
            if not K._is_num(v) or not lo <= v <= hi:
                raise ValueError(f"{k}={v} outside physical range")
            clean[k] = float(v)
        zone_id = sensors[asset_id]
        # Once the incident exists, claim the sample and stage the escalation
        # outbox together. Initial creation must commit before the Hub POST.
        existing = self.world.open_incident("quality", zone_id=zone_id)
        with self.db.transaction() if existing else nullcontext():
            reading, status = self.world.observe("quality", asset_id, zone_id, clean, observed_at, observation_id)
            if status:
                outcome = {"asset_id": asset_id, "status": status}
            else:
                outcome = self.evaluate(asset_id, reading)
        if status == "duplicate":
            self.adapter.work.resume()
            return outcome
        incident_id = outcome.get("incident_id")
        incident = self.db.one("SELECT correlation_id FROM incidents WHERE incident_id=?", (incident_id,)) if incident_id else None
        self.adapter.activity(self.short, "sensor_sample", f"Quality sample {asset_id}: {outcome['status']}",
                              "waiting" if outcome["status"] == "stale_reading" else "active",
                              correlation_id=incident["correlation_id"] if incident else None, incident_id=incident_id)
        return outcome

    def evaluate(self, asset_id: str, reading: dict | None = None) -> dict:
        samples = self.world.quality_samples(asset_id)
        if reading is None:
            reading = samples[0] if samples else None
        else:
            # Use the eligible fields even if the caller passed a raw historical row.
            reading = next((s for s in samples if s["id"] == reading["id"]), None)
        if not self.world.is_fresh(reading):
            self.decide("NOT_VERIFIED", f"{asset_id}: quality reading stale")
            return {"asset_id": asset_id, "status": "stale_reading"}
        zone_id = reading["zone_id"]
        current = self.world.quality_values([reading])
        findings = {k: classify_parameter(k, v) for k, v in current.items()}
        severity = max(findings.values(), key=lambda s: SEVERITY_ORDER[s], default="normal")
        zone = self.world.zone(zone_id)
        self.adapter.work.resume(local=True)
        open_inc = self.world.open_incident("quality", zone_id=zone_id)
        if severity == "normal":
            values = self.world.quality_values(samples)
            if values.keys() != QUALITY_RANGES.keys():
                self.decide("NOT_VERIFIED", f"{zone_id}: incomplete fresh quality evidence")
                return {"asset_id": asset_id, "status": "incomplete_reading"}
            if open_inc:
                affected = [parameter for parameter, finding in (open_inc["detail"] or {}).get("findings", {}).items()
                            if parameter in QUALITY_RANGES and finding != "normal"]
                if (open_inc["asset_id"] == asset_id and affected
                        and all(classify_parameter(k, v) == "normal" for k, v in values.items())
                        and all(self._two_normal_samples(samples, key, open_inc) for key in affected)):
                    with self.adapter.work.stage():
                        self.world.set_incident_status(open_inc["incident_id"], "resolved")
                        self.world.update_zone(zone_id, quality_state="safe")
                        cid = open_inc["correlation_id"]
                        ctx = {"zone_id": zone_id, "quality_state": "safe", "incident": open_inc}
                        self.decide("QUALITY_RESTORED", f"{zone_id}: two consecutive normal readings", correlation_id=cid)
                        self.handoff("W3", "Quality restored - allocations may resume", ctx, cid, open_inc["incident_id"])
                        self.handoff("W5", "Quality restored - update public status", ctx, cid, open_inc["incident_id"])
                        self.world.refresh_service(zone_id)
                    return {"asset_id": asset_id, "status": "restored"}
            elif all(classify_parameter(k, v) == "normal" for k, v in values.items()):
                if zone["quality_state"] == "unknown":
                    self.world.update_zone(zone_id, quality_state="safe")
            else:
                self.decide("NOT_VERIFIED", f"{zone_id}: other fresh parameters are outside normal limits")
                return {"asset_id": asset_id, "status": "unconfirmed_quality"}
            self.mark("idle", f"{asset_id} quality normal")
            return {"asset_id": asset_id, "status": "normal"}
        if severity == "minor":
            self.decide("MONITOR", f"{zone_id}: minor deviation {findings}")
            return {"asset_id": asset_id, "status": "minor", "findings": findings}
        if open_inc:
            with self.adapter.work.stage():
                return self._escalate(open_inc, reading, findings)
        pending = self.adapter.work.pending_incident("W2", asset_id)
        if pending:
            # Preserve new evidence behind an unconfirmed POST. Never change its
            # envelope or generate another incident while awaiting the Hub ID.
            with self.db.transaction():
                ctx = self.db.one("SELECT context FROM workflow_jobs WHERE message_id=?", (pending,))["context"]
                peaks = ctx.get("peaks", ctx["findings"])
                changes = self._changes(peaks, findings)
                if changes:
                    ctx.setdefault("escalations", []).append({"reading": reading, "findings": changes})
                    ctx["peaks"] = {**peaks, **changes}
                    self.db.update("workflow_jobs", "message_id", pending, {"context": ctx})
            return self.adapter.work.finish_incident(pending)
        return self._raise_alert(asset_id, zone, reading, findings, severity)

    @staticmethod
    def _changes(previous, findings):
        return {key: level for key, level in findings.items()
                if level in ("major", "critical")
                and SEVERITY_ORDER[level] > SEVERITY_ORDER[previous.get(key, "normal")]}

    def _two_normal_samples(self, samples: list[dict], key: str, incident: dict) -> bool:
        boundary = incident["detail"].get("alert_readings", {}).get(key)
        recent = [row for row in samples if key in row["values_json"]][:2]
        return len(recent) == 2 and all(
            (row["id"] > boundary if boundary else parse_time(row["observed_at"]) >= parse_time(incident["created_at"]))
            and key in self.world.quality_values([row])
            and classify_parameter(key, row["values_json"][key]) == "normal" for row in recent)

    def _escalate(self, incident, reading, findings):
        detail = incident["detail"]
        changes = self._changes(detail["findings"], findings)
        if not changes:
            return {"asset_id": incident["asset_id"], "status": "already_alerted",
                    "incident_id": incident["incident_id"]}
        detail["findings"].update(changes)
        for key in changes:
            detail["values"][key] = reading["values_json"][key]
            detail.setdefault("alert_readings", {})[key] = reading["id"]
        incident["severity"] = max(detail["findings"].values(), key=SEVERITY_ORDER.get)
        self.db.update("incidents", "incident_id", incident["incident_id"],
                       {"severity": incident["severity"], "detail": detail, "updated_at": clock.iso()})
        return self._notify(incident, reading, changes, escalated=True)

    def _raise_alert(self, asset_id: str, zone: dict, reading: dict, findings: dict, severity: str) -> dict:
        cid = self.new_correlation()
        location = zone["center"]
        return self.adapter.create_incident(
            agent="W2", category="water-quality", location=location, correlation_id=cid, scenario_id="SCN-water-quality",
            context={"reading": reading, "findings": findings, "severity": severity})

    def confirm_alert(self, record: dict, context: dict, hub_incident_id: str | None) -> dict:
        reading, findings, severity = context["reading"], context["findings"], context["severity"]
        asset_id, zone = reading["asset_id"], self.world.zone(reading["zone_id"])
        cid, location = record["correlation_id"], record["location"]
        findings = self._changes({}, findings)
        incident = self.world.new_incident(kind="quality", asset_id=asset_id, zone_id=zone["zone_id"], severity=severity,
                                           detected_by=self.wire_id, correlation_id=cid, location=location,
                                           detail={"findings": findings, "values": reading["values_json"],
                                                   "alert_readings": {k: reading["id"] for k in findings}},
                                           incident_id=hub_incident_id)
        result = self._notify(incident, reading, findings)
        for change in context.get("escalations", []):
            result = self._escalate(incident, change["reading"], change["findings"])
        return result

    def _notify(self, incident, reading, findings, escalated=False):
        iid, cid = incident["incident_id"], incident["correlation_id"]
        severity, location = incident["severity"], incident["location"]
        asset_id, zone = incident["asset_id"], self.world.zone(incident["zone_id"])
        self.world.update_zone(zone["zone_id"], quality_state="unsafe")
        self.decide("QUALITY_ESCALATED" if escalated else "QUALITY_ALERT",
                    f"{zone['zone_id']} {severity}: {findings}", correlation_id=cid)
        ctx = {"zone_id": zone["zone_id"], "quality_state": "unsafe", "incident": incident, "findings": findings}
        self.handoff("W3", "Unsafe quality - hold allocations", ctx, cid, iid)
        for param, sev in findings.items():
            if SEVERITY_ORDER[sev] >= SEVERITY_ORDER["major"]:
                self.adapter.publish_event(
                    source="W2", key="water.quality.alert", correlation_id=cid, incident_id=iid, location=location,
                    payload={"zone_id": zone["zone_id"], "parameter": WIRE_PARAMETER[param],
                             "measured_value": reading["values_json"][param], "unit": K.QUALITY_UNITS[WIRE_PARAMETER[param]],
                             "severity": sev, "observed_at": reading["observed_at"], "source_ref": reading["source_ref"]})
        self.adapter.publish_event(
            source="W2", key="water.incident.verified", correlation_id=cid, incident_id=iid, location=location,
            payload={"asset_id": asset_id, "zone_id": zone["zone_id"], "category": "water_quality",
                     "observed_at": reading["observed_at"], "severity": severity, "source_ref": reading["source_ref"]})
        summary = "Quality advisory for affected zone"
        if escalated:
            summary = f"Quality escalation ({severity}): {', '.join(sorted(findings))}"
        self.handoff("W5", summary, ctx, cid, iid)
        return {"asset_id": asset_id, "status": "escalated" if escalated else "alert",
                "severity": severity, "incident_id": iid, "correlation_id": cid}
