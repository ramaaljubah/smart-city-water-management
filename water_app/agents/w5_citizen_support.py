"""W5 - Citizen Support Agent (water.citizen-support). Never collects personal data."""
from __future__ import annotations

from datetime import timedelta

from .. import contracts as K
from ..clock import clock, parse_time
from .base import Agent
from .w2_water_quality import classify_parameter

CITIZEN_CATEGORIES = {"leak", "burst_pipe", "low_pressure", "no_water", "discolored_water", "taste_odor", "other"}
WASTE_CATEGORIES = {"drainage", "blocked_drain", "waste_near_water"}
SENSOR_CATEGORIES = {"leak", "burst_pipe", "low_pressure", "no_water"}
QUALITY_CATEGORIES = {"discolored_water", "taste_odor"}


class CitizenSupportAgent(Agent):
    short = "W5"
    name = "Citizen Support"
    responsibilities = [
        "Receive synthetic citizen reports (no personal data) and classify them",
        "Ask W1 to match reports against sensor records",
        "Publish public service status, interruptions and restoration estimates",
        "Review waste-related reports from B2 (R21 water.report.review) without inferring contamination",
    ]
    REPORT_MAX_AGE_H = 24

    def __init__(self, adapter, world) -> None:
        super().__init__(adapter, world)
        adapter.on("task_request", "water.report.review", self.on_report_review)

    # ---------------------------------------------------------------- citizen reports
    def submit_report(self, data: dict) -> dict:
        pii = K.PII_FIELD_NAMES.intersection(k.lower() for k in data)
        if pii:
            raise ValueError(f"personal data fields are not accepted: {sorted(pii)}")
        category = data.get("category")
        if not isinstance(category, str) or category not in CITIZEN_CATEGORIES:
            raise ValueError(f"category must be one of {sorted(CITIZEN_CATEGORIES)}")
        zone_id = data.get("zone_id")
        zone = self.world.zone(zone_id) if isinstance(zone_id, str) else None
        if not zone:
            raise ValueError("unknown zone_id")
        desc = data.get("description")
        if desc is not None and not isinstance(desc, str):
            raise ValueError("description must be text")
        desc = "" if desc is None else desc[:500]
        if K.contains_pii(desc):
            raise ValueError("description appears to contain personal contact data; please remove it")
        asset_id = data.get("asset_id")
        if asset_id is not None:
            pipe = self.world.pipe(asset_id) if isinstance(asset_id, str) else None
            if not pipe or pipe["zone_id"] != zone["zone_id"]:
                raise ValueError("asset_id must identify a pipe in the reported zone")
        n = (self.db.scalar("SELECT COUNT(*) FROM reports") or 0) + 1
        report = {"report_id": f"RPT-{clock.now():%Y%m%d}-{n:04d}", "origin": "citizen", "category": category,
                  "zone_id": zone["zone_id"], "asset_id": asset_id, "description": desc, "status": "received",
                  "classification": None, "reason_code": None, "evidence": [], "source_ref": None, "task_id": None,
                  "created_at": clock.iso(), "updated_at": clock.iso()}
        self.db.insert("reports", report)
        self.mark("active", f"report {report['report_id']} received")
        return self.process_report(report["report_id"])

    def process_report(self, report_id: str) -> dict:
        report = self.db.one("SELECT * FROM reports WHERE report_id=?", (report_id,))
        cid = self.new_correlation()
        if report["category"] in SENSOR_CATEGORIES:
            self.db.update("reports", "report_id", report_id, {"status": "verifying", "updated_at": clock.iso()})
            outcome: dict = {}
            self.handoff("W1", f"Verify citizen report {report_id}",
                         {"type": "verify_report", "report": report, "reply": outcome.update}, cid)
            self.adapter.drain()
            self._apply_outcome(report, outcome or {"outcome": "unverified", "reason": "no response from W1", "evidence": []})
        elif report["category"] in QUALITY_CATEGORIES:
            zone = self.world.zone(report["zone_id"])
            inc = self.world.open_incident("quality", zone_id=report["zone_id"])
            values = (self.world.quality_values(self.world.quality_samples(inc["asset_id"]))
                      if inc and inc["asset_id"] else {})
            if zone["quality_state"] == "unsafe" and inc and any(
                classify_parameter(key, value) in ("major", "critical") for key, value in values.items()
            ):
                self._apply_outcome(report, {"outcome": "verified", "reason": f"matches W2 alert {inc['incident_id']}",
                                             "evidence": [{"incident_id": inc["incident_id"]}]})
            else:
                self._apply_outcome(report, {"outcome": "unverified",
                                             "reason": "no verified W2 quality alert for zone; kept for review", "evidence": []})
        else:
            self._apply_outcome(report, {"outcome": "unverified", "reason": "manual review", "evidence": []})
        return self.db.one("SELECT * FROM reports WHERE report_id=?", (report_id,))

    def _apply_outcome(self, report: dict, outcome: dict) -> None:
        status = {"verified": "verified", "not_confirmed": "not_confirmed", "unverified": "under_review"}[outcome["outcome"]]
        classification = ("pressure_flow" if report["category"] in SENSOR_CATEGORIES else
                          "quality" if report["category"] in QUALITY_CATEGORIES else "general")
        self.db.update("reports", "report_id", report["report_id"], {
            "status": status, "classification": classification, "reason_code": outcome["reason"],
            "evidence": outcome.get("evidence", []), "updated_at": clock.iso()})
        self.decide("REPORT_" + status.upper(), f"{report['report_id']}: {outcome['reason']}")

    def reports(self, origin: str | None = None) -> list[dict]:
        if origin:
            return self.db.all("SELECT * FROM reports WHERE origin LIKE ? ORDER BY created_at DESC", (origin + "%",))
        return self.db.all("SELECT * FROM reports ORDER BY created_at DESC")

    # ---------------------------------------------------------------- service status
    def on_handoff(self, env: dict, context: dict) -> None:
        zone_id = context.get("zone_id")
        if not zone_id:
            return
        state = context.get("service_state") or ("advisory" if context.get("quality_state") == "unsafe" else None)
        if context.get("quality_state") == "safe" and not state:
            state = "normal"
        changes = {}
        if state:
            changes["service_state"] = state
        if "restoration_eta" in context:
            changes["restoration_eta"] = context["restoration_eta"]
        if changes:
            self.world.update_zone(zone_id, **changes)
        kind = {"water.water-quality": "quality", "water.distribution-load": "distribution",
                "water.maintenance-dispatch": "maintenance"}.get(env["source_agent_id"], "info")
        self.db.insert("service_notices", {"zone_id": zone_id, "kind": kind, "message": env["payload"]["summary"],
                                           "service_state": state, "restoration_eta": context.get("restoration_eta"),
                                           "incident_id": env.get("incident_id"), "source_agent": env["source_agent_id"],
                                           "created_at": clock.iso()})

    def public_status(self) -> dict:
        zones = []
        for z in self.world.zones():
            zones.append({"zone_id": z["zone_id"], "name": z["name"], "service_state": z["service_state"],
                          "quality_state": self.world.zone_quality_state(z), "restoration_eta": z["restoration_eta"]})
        notices = self.db.all("SELECT * FROM service_notices ORDER BY seq DESC LIMIT 30")
        return {"zones": zones, "interruptions": [z for z in zones if z["service_state"] != "normal"], "notices": notices}

    # ---------------------------------------------------------------- R21 water.report.review (provider)
    def on_report_review(self, req: dict) -> None:
        p = req["payload"]
        obs = parse_time(p["observed_at"])
        now = clock.now()
        if p["category"] not in WASTE_CATEGORIES or not self.world.zone(p["zone_id"]) \
                or p["source_ref"] not in self.world.known_source_refs() or obs > now + timedelta(minutes=5):
            self.adapter.provider_reject(req, "INVALID_INPUT")
            self.decide("REJECTED", f"report review {p['report_id']}: invalid category/zone/source_ref",
                        correlation_id=req["correlation_id"])
            return
        if (now - obs) > timedelta(hours=self.REPORT_MAX_AGE_H):
            self.adapter.provider_reject(req, "STALE_DATA")
            self.decide("STALE_DATA", f"report review {p['report_id']}: report older than {self.REPORT_MAX_AGE_H} h",
                        correlation_id=req["correlation_id"])
            return
        self.adapter.provider_ack(req, "W5")
        evidence = next((record for record in self.world.fx["waste_report_evidence"]
                         if all(record[key] == p[key] for key in ("report_id", "source_ref", "zone_id", "category"))),
                        None)
        pipe = self.world.pipe(evidence["asset_id"]) if evidence else None
        verified = pipe is not None and pipe["zone_id"] == p["zone_id"]
        report_state, reason = ("verified", "OK") if verified else ("rejected", "REJECTED")
        self.db.insert("reports", {"report_id": p["report_id"], "origin": "waste:B2", "category": p["category"],
                                   "zone_id": p["zone_id"], "asset_id": None, "description": "referred by Waste B2",
                                   "status": report_state,
                                   "classification": "drainage_near_water_infrastructure" if verified else None,
                                   "reason_code": reason, "evidence": [pipe["asset_id"]] if verified else [],
                                   "source_ref": p["source_ref"], "task_id": req["task_id"],
                                   "created_at": clock.iso(), "updated_at": clock.iso()}, replace=True)
        self.adapter.provider_result(req, "W5", {"report_id": p["report_id"], "report_state": report_state,
                                                 "reason_code": reason})
        self.decide("REPORT_REVIEWED", f"{p['report_id']} {report_state}; no water contamination inferred",
                    correlation_id=req["correlation_id"])
        # Match against sensor records for operations (does NOT change quality state).
        outcome: dict = {}
        self.handoff("W1", "Match waste report with sensor readings",
                     {"type": "verify_report", "report": {"report_id": p["report_id"], "zone_id": p["zone_id"],
                                                          "asset_id": None, "category": p["category"]},
                      "reply": outcome.update}, req["correlation_id"], req.get("incident_id"))
