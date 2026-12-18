"""Crisis simulation: the seven V3.0 §10 scenarios assigned to Water.

Each run drives the real agents through the shared adapter. In mock mode the
partner side is the LOCAL MOCK (``mock_partners.py``); results are therefore
"local mock evidence", not joint-test evidence.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Callable, Sequence

from .clock import clock
from .service import WaterService

SCENARIOS = {
    "SCN-water-road-01": {"title": "Pipe burst & road closure", "rids": ["R03", "R22", "R14"],
                          "accept": "Road version increases; valid alternative route; no powered action without valid power."},
    "SCN-irrigation": {"title": "Irrigation shortage", "rids": ["R22"],
                       "accept": "20 m3 falls to 8 m3; 12 m3 request limited to 8 or held; unsafe or expired input -> hold."},
    "SCN-building-fire": {"title": "Building fire - hydrant assessment", "rids": ["R20"],
                          "accept": "Fresh dedicated hydrant IDs, points and pressure; stale -> STALE_DATA; none -> empty list."},
    "SCN-water-quality": {"title": "Water quality alert", "rids": ["R20", "R22"],
                          "accept": "Alert to C1, no direct R09 healthcare message, unsafe allocation held."},
    "SCN-drain-report": {"title": "Drainage report review", "rids": ["R21"],
                         "accept": "Verified/rejected based on evidence; no contamination inferred."},
    "SCN-pump-capacity": {"title": "Pump capacity", "rids": ["R14"],
                          "accept": "12 vs 15 kW available; 20 vs 15 insufficient; expired source -> hold."},
    "SCN-city-learning": {"title": "City data learning lab", "rids": ["R19"],
                          "accept": "Aggregate zone data with labelled source; missing provenance rejected."},
    "SCN-water-emergency-01": {"title": "Combined water emergency", "rids": ["R03", "R14", "R20", "R22"],
                               "accept": "Leak and unsafe quality verified; distribution held; route and capacity determine repair; quality restores only after two fresh normal samples."},
}


class Run:
    def __init__(self, svc: WaterService, scenario_id: str, variant: str) -> None:
        self.svc, self.scenario_id, self.variant = svc, scenario_id, variant
        self.checks: list[dict] = []
        self.started = clock.iso()
        self.cid = str(uuid.uuid4())

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append({"name": name, "passed": bool(ok), "detail": detail})

    def task(self, task_type: str, **where) -> dict | None:
        sql = "SELECT * FROM tasks WHERE task_type=?"
        params = [task_type]
        for k, v in where.items():
            sql += f" AND {k}=?"
            params.append(v)
        return self.svc.db.one(sql + " ORDER BY created_at DESC, rowid DESC LIMIT 1", params)

    def events(self, key: str, direction: str = "out") -> list[dict]:
        return self.svc.db.all("SELECT * FROM messages WHERE msg_key=? AND direction=? AND message_type='event' ORDER BY seq",
                               (key, direction))

    def decisions(self, agent: str) -> list[dict]:
        return self.svc.db.all("SELECT * FROM decisions WHERE agent_id=? ORDER BY seq", (agent,))

    def execute(self, runner: Callable[[WaterService, Run], None]) -> dict:
        self.svc.adapter.scenario_id = self.scenario_id
        try:
            runner(self.svc, self)
        except Exception as e:  # report, don't crash the API
            self.check("scenario completed without error", False, repr(e))
        finally:
            self.svc.adapter.scenario_id = None
        return self.result()

    def result(self) -> dict:
        passed = all(c["passed"] for c in self.checks)
        row = {"run_id": str(uuid.uuid4()), "scenario_id": self.scenario_id, "variant": self.variant,
               "passed": 1 if passed else 0, "checks": self.checks, "correlation_id": self.cid,
               "started_at": self.started, "finished_at": clock.iso(), "mode": self.svc.mode}
        self.svc.db.insert("scenario_runs", row)
        row["passed"] = passed
        row["evidence"] = "local-mock (not a joint partner test)" if self.svc.mode == "mock" else "hub"
        row["messages"] = self.svc.db.all("SELECT seq, direction, channel, relationship_id, msg_key, message_type, status, "
                                          "source_agent_id, target, accepted, errors FROM messages ORDER BY seq")
        row["agent_activity"] = self.svc.db.all(
            "SELECT a.*, m.envelope FROM agent_activity a LEFT JOIN messages m ON m.message_id=a.message_id ORDER BY a.seq")
        row["decisions"] = self.svc.db.all("SELECT * FROM decisions ORDER BY seq")
        row["service_notices"] = self.svc.db.all(
            "SELECT zone_id, kind, message, service_state, restoration_eta, incident_id, source_agent, created_at "
            "FROM service_notices ORDER BY seq")
        return row


def simulate_repair(svc: WaterService, request_id: str) -> dict:
    """Simulation step: the crew finishes the repair and the pipe's synthetic sensor returns to baseline.
    W4 then requests reopening from T2 (it never reopens the road itself)."""
    mr = svc.w4._mr(request_id)
    out = svc.w4.complete_repair(request_id)
    if mr["status"] != "completed" and not svc.w4._repair_recorded(mr):
        pipe = svc.world.pipe(mr["asset_id"])
        svc.w1.ingest(pipe["asset_id"], pipe["baseline_kpa"], pipe["baseline_lps"])
    return out


# ------------------------------------------------------------------------------ scenarios
def water_road(svc: WaterService, r: Run, *,
               readings: Sequence[tuple[str, float, float]] = (("PIPE-DEMO-01", 200, 18), ("PIPE-DEMO-01", 195, 19)),
               expect_no_route: bool = False) -> None:
    P = svc.partners
    if r.variant == "negative":
        P.policy["T2.closure"] = "reject"
    P.e1_publish_supply(correlation_id=r.cid)
    svc.w3.publish_irrigation_availability("ZONE-DEMO-01", r.cid)
    first, second = readings
    svc.w1.ingest(*first)
    out = svc.w1.ingest(*second)
    r.check("W1 verified leak after 2 consecutive abnormal readings", out["status"] == "leak_verified", str(out))
    r.check("water.leak.detected published to platform", len(r.events("water.leak.detected")) == 1)
    r.check("water.incident.verified sent to C1 (R20)", len(r.events("water.incident.verified")) == 1)
    closure = r.task("transportation.road.closure.request")
    if r.variant == "negative":
        r.check("T2 rejected closure with APPROVAL_REQUIRED", closure and closure["state"] == "rejected"
                and closure["reason_code"] == "APPROVAL_REQUIRED", str(closure and closure["state"]))
        r.check("No route requested after rejected closure", r.task("transportation.route.plan") is None)
        mr = svc.w4.requests()[0]
        r.check("Maintenance request marked closure_rejected", mr["status"] == "closure_rejected", mr["status"])
        # invalid power: E1 data expires before the next capacity decision
        clock.advance(minutes=11)
        svc.w3.request_pump_capacity(12, r.cid, purpose="retry after expiry")
        last = r.decisions("water.distribution-load")[-1]
        r.check("W3 HOLD with expired E1 power data", last["decision"] == "HOLD", last["reason"])
        return
    r.check("Closure approved by T2 (task completed)", closure and closure["state"] == "completed")
    seg = svc.world.segment("SEG-DEMO-01")
    r.check("road.closed consumed; road version increased to 2", seg["state"] == "closed" and seg["road_state_version"] == 2,
            f"{seg['state']} v{seg['road_state_version']}")
    route = r.task("transportation.route.plan")
    avoids_closure = route and route["request"]["payload"].get("avoid_segment_ids") == ["SEG-DEMO-01"]
    if expect_no_route:
        r.check("T5 returned NO_ROUTE for the repair route request", avoids_closure and route["state"] == "rejected"
                and route["reason_code"] == "NO_ROUTE" and route["result"] is None)
    else:
        r.check("T5 route completed avoiding SEG-DEMO-01", avoids_closure and route["state"] == "completed")
    avail = [e["envelope"]["payload"]["available_m3"] for e in r.events("water.irrigation.availability")]
    r.check("A4 availability updated 20 -> 8 m3", avail[:2] == [20, 8], str(avail))
    cap = r.task("energy.capacity.assess")
    r.check("E5 capacity assessed (12 kW vs 15 kW available)", cap and cap["state"] == "completed"
            and cap["result"]["payload"]["capacity_state"] == "available")
    r.check("W3 planned simulated redistribution (no pump control)",
            any(d["decision"] == "PLAN_REDISTRIBUTION" for d in r.decisions("water.distribution-load")))
    requests = svc.w4.requests()
    if not requests:
        r.check("W4 created a maintenance request", False)
        return
    mr = requests[0]
    if expect_no_route:
        r.check("W4 left the maintenance request on hold without assigning a route",
                mr["status"] == "route_unavailable" and mr["route"] is None and mr["reason_code"] == "NO_ROUTE"
                and any(d["decision"] == "HOLD" for d in r.decisions("water.maintenance-dispatch")))
        r.check("Repair and road reopening were not started", r.task("transportation.road.reopen.request") is None
                and all(step["status"] not in ("crew_en_route", "repair_completed", "completed") for step in mr["timeline"]))
        return
    assigned = mr["status"] == "crew_en_route" and mr["route"] is not None
    r.check("Crew route assigned", assigned, mr["status"])
    if not assigned:
        return
    simulate_repair(svc, mr["request_id"])
    reopen = r.task("transportation.road.reopen.request")
    seg = svc.world.segment("SEG-DEMO-01")
    r.check("Reopen requested and approved by T2", reopen and reopen["state"] == "completed")
    r.check("road.reopened consumed; version 3; segment open", seg["state"] == "open" and seg["road_state_version"] == 3)
    r.check("Maintenance request completed", svc.w4.requests()[0]["status"] == "completed")
    r.check("W5 received maintenance/distribution status", svc.db.scalar("SELECT COUNT(*) FROM service_notices") >= 3)


def irrigation(svc: WaterService, r: Run) -> None:
    P = svc.partners
    svc.w3.publish_irrigation_availability("ZONE-DEMO-01", r.cid)
    svc.w3.set_availability("ZONE-DEMO-01", 8, r.cid)
    avail = [e["envelope"]["payload"]["available_m3"] for e in r.events("water.irrigation.availability")]
    r.check("Availability published 20 then 8 m3 (time-bounded)", avail == [20, 8], str(avail))
    consumed = svc.db.scalar("SELECT COUNT(*) FROM partner_inbox WHERE partner='A4' AND outcome='consumed'")
    r.check("A4 mock consumed availability events", consumed == 2)
    if r.variant == "negative":
        svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8})
        P.a4_irrigation_assess("ZONE-DEMO-01", 12, correlation_id=r.cid)
        t = r.task("water.irrigation.assess")
        res = t["result"]["payload"] if t and t["result"] else {}
        r.check("Unsafe quality -> available_m3 null, quality_state unsafe (HOLD)",
                res.get("available_m3") is None and res.get("quality_state") == "unsafe", str(res))
        clock.advance(minutes=15)
        P.a4_irrigation_assess("ZONE-DEMO-01", 12, correlation_id=r.cid)
        t = r.task("water.irrigation.assess")
        r.check("Expired availability -> rejected STALE_DATA", t["state"] == "rejected" and t["reason_code"] == "STALE_DATA",
                f"{t['state']} {t['reason_code']}")
        return
    P.a4_irrigation_assess("ZONE-DEMO-01", 12, correlation_id=r.cid)
    t = r.task("water.irrigation.assess")
    res = t["result"]["payload"]
    r.check("ACK then result returned to A4", t["state"] == "completed" and t["ack"]["status"] == "accepted")
    r.check("12 m3 request -> available_m3 = 8 (limit to 8 or hold)", res["available_m3"] == 8 and res["quality_state"] == "safe",
            str(res))
    r.check("No reservation: zone availability unchanged", svc.world.zone("ZONE-DEMO-01")["available_m3"] == 8)


def building_fire(svc: WaterService, r: Run) -> None:
    P = svc.partners
    point = {"lat": 31.53, "lon": 35.1}
    if r.variant == "negative":
        clock.advance(minutes=15)  # hydrant fixtures expire ...
        for p in svc.world.pipes():  # ... while ordinary pipe readings are fresh
            svc.world.add_reading("pressure_flow", p["asset_id"], p["zone_id"],
                                  {"pressure_kpa": p["baseline_kpa"], "flow_lps": p["baseline_lps"]})
        P.c3_hydrant_assess(point, 200, correlation_id=r.cid)
        t = r.task("water.hydrant.assess")
        r.check("Stale hydrant records -> STALE_DATA (pipe pressure NOT substituted)",
                t["state"] == "rejected" and t["reason_code"] == "STALE_DATA", f"{t['state']} {t['reason_code']}")
        P.c3_hydrant_assess({"lat": 31.515, "lon": 35.127}, 150, correlation_id=r.cid)
        t = r.task("water.hydrant.assess")
        r.check("No hydrant within radius -> completed with empty list",
                t["state"] == "completed" and t["result"]["payload"]["hydrants"] == [])
        P.c3_hydrant_assess(point, -5, correlation_id=r.cid)
        t = r.task("water.hydrant.assess")
        r.check("Invalid radius -> rejected INVALID_INPUT", t["state"] == "rejected" and t["reason_code"] == "INVALID_INPUT")
        return
    P.c3_hydrant_assess(point, 200, correlation_id=r.cid)
    t = r.task("water.hydrant.assess")
    res = t["result"]["payload"]
    ids = [h["hydrant_id"] for h in res["hydrants"]]
    r.check("ACK accepted then result completed", t["ack"]["status"] == "accepted" and t["state"] == "completed")
    r.check("Shared fixture returns HYD-DEMO-01 within 200 m", ids == ["HYD-DEMO-01"], str(ids))
    r.check("Shared hydrant reports the reference point and 200 kPa",
            any(h["location"] == point and h["pressure_kpa"] == 200 for h in res["hydrants"]))
    pipe_p = svc.world.latest_reading("pressure_flow", "PIPE-DEMO-01")["values_json"]["pressure_kpa"]
    r.check("Hydrant pressure comes from hydrant sensors, not pipe pressure",
            all(h["pressure_kpa"] != pipe_p for h in res["hydrants"]) and res["source_ref"] == "FIX-HYDRANT-01")
    r.check("Each hydrant has id, point and fresh pressure", all({"hydrant_id", "location", "pressure_kpa", "observed_at",
                                                                 "valid_until"} <= set(h) for h in res["hydrants"]))


def water_quality(svc: WaterService, r: Run) -> None:
    if r.variant == "negative":
        try:
            svc.w2.ingest("PIPE-DEMO-01", {"ph": 15})
            ok = False
        except ValueError:
            ok = True
        r.check("Physically invalid reading (pH 15) rejected", ok)
        old = clock.iso(clock.now() - timedelta(minutes=20))
        out = svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8}, observed_at=old)
        r.check("Stale reading not verified - no alert sent", out["status"] == "stale_reading"
                and not r.events("water.quality.alert"), str(out))
        r.check("Zone quality not changed by unverified data", svc.world.zone("ZONE-DEMO-01")["quality_state"] == "safe")
        return
    out = svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8})
    r.check("W2 classified turbidity 8 NTU as major alert", out.get("severity") == "major", str(out))
    alerts = r.events("water.quality.alert")
    r.check("water.quality.alert sent to C1 (R20)", len(alerts) == 1 and alerts[0]["target"] == "emergency"
            and alerts[0]["envelope"]["payload"]["parameter"] == "turbidity")
    r.check("water.incident.verified (water_quality) sent to C1", any(
        e["envelope"]["payload"]["category"] == "water_quality" for e in r.events("water.incident.verified")))
    r.check("No direct Water->Healthcare message (R09 indirect only)",
            svc.db.scalar("SELECT COUNT(*) FROM messages WHERE target='healthcare'") == 0)
    av = r.events("water.irrigation.availability")
    r.check("W3 withheld irrigation (available_m3 null, unsafe)", av and av[-1]["envelope"]["payload"]["available_m3"] is None
            and av[-1]["envelope"]["payload"]["quality_state"] == "unsafe")
    r.check("W5 published advisory for the zone", svc.world.zone("ZONE-DEMO-01")["service_state"] == "advisory")


def drain_report(svc: WaterService, r: Run) -> None:
    P = svc.partners
    if r.variant == "negative":
        P.b2_report_review("REPORT-DEMO-02", "ZONE-DEMO-01", "FIX-MAP-01", correlation_id=r.cid)
        t = r.task("water.report.review")
        r.check("Unrecognised source_ref -> rejected INVALID_INPUT", t["state"] == "rejected" and t["reason_code"] == "INVALID_INPUT")
        dup = P.b2_report_review("REPORT-DEMO-03", "ZONE-DEMO-01", "FIX-WATER-01", correlation_id=r.cid)
        again = svc.adapter.receive(dup["request"], origin="local-mock")
        r.check("Duplicate message rejected (idempotent)", again["http_status"] == 409 and again["error"] == "DUPLICATE")
        r.check("No contamination inferred", svc.world.zone("ZONE-DEMO-01")["quality_state"] == "safe")
        return
    P.b2_report_review("REPORT-DEMO-01", "ZONE-DEMO-01", "FIX-WATER-01", correlation_id=r.cid)
    t = r.task("water.report.review")
    res = t["result"]["payload"]
    r.check("ACK then result to B2", t["ack"]["status"] == "accepted" and t["state"] == "completed")
    r.check("Report verified with reason OK", res["report_state"] == "verified" and res["reason_code"] == "OK", str(res))
    r.check("W5 -> W1 sensor match hand-off recorded", svc.db.scalar(
        "SELECT COUNT(*) FROM agent_activity WHERE agent_id='water.citizen-support' AND counterpart='water.pressure-flow'") >= 1)
    r.check("No contamination inferred (quality state unchanged, no alert)",
            svc.world.zone("ZONE-DEMO-01")["quality_state"] == "safe" and not r.events("water.quality.alert"))


def pump_capacity(svc: WaterService, r: Run) -> None:
    P = svc.partners
    P.e1_publish_supply(correlation_id=r.cid)
    r.check("E1 energy.supply.status consumed by W3", svc.w3.energy_state("FAC-DEMO-03")[0] == "valid")
    if r.variant == "negative":
        svc.w3.request_pump_capacity(20, r.cid)
        t = r.task("energy.capacity.assess")
        r.check("20 kW vs 15 kW -> insufficient", t["result"]["payload"]["capacity_state"] == "insufficient")
        r.check("W3 HOLD on insufficient capacity", r.decisions("water.distribution-load")[-1]["decision"] == "HOLD")
        clock.advance(minutes=11)
        svc.w3.request_pump_capacity(12, r.cid)
        r.check("Expired E1 source -> HOLD", r.decisions("water.distribution-load")[-1]["decision"] == "HOLD",
                r.decisions("water.distribution-load")[-1]["reason"])
        P.policy["E5.source_state"] = "unknown"
        P.e1_publish_supply(correlation_id=r.cid)
        svc.w3.request_pump_capacity(12, r.cid)
        r.check("Unknown capacity -> HOLD", r.decisions("water.distribution-load")[-1]["decision"] == "HOLD")
        return
    svc.w3.request_pump_capacity(12, r.cid)
    t = r.task("energy.capacity.assess")
    r.check("ACK then completed result from E5", t["ack"]["status"] == "accepted" and t["state"] == "completed")
    r.check("12 kW vs 15 kW -> available", t["result"]["payload"]["capacity_state"] == "available")
    r.check("W3 plans simulated redistribution only",
            r.decisions("water.distribution-load")[-1]["decision"] == "PLAN_REDISTRIBUTION")


def city_learning(svc: WaterService, r: Run) -> None:
    if r.variant == "negative":
        try:
            svc.w3.publish_consumption_summary("ZONE-DEMO-01", r.cid, provenance={"source_ref": ""})
            ok = False
        except ValueError:
            ok = True
        r.check("Missing provenance -> not published", ok and not r.events("water.consumption.summary"))
        return
    env = svc.w3.publish_consumption_summary("ZONE-DEMO-01", r.cid)
    p = env["payload"]
    r.check("Zone-level aggregate published to ED1 (R19)", p["zone_id"] == "ZONE-DEMO-01" and p["volume_m3"] > 0)
    r.check("Provenance labelled (source_ref + data_kind)", bool(p["source_ref"]) and p["data_kind"] == "observed")
    r.check("ED1 mock consumed the dataset",
            svc.db.scalar("SELECT COUNT(*) FROM partner_inbox WHERE partner='ED1' AND outcome='consumed'") == 1)


def combined_water_emergency(svc: WaterService, r: Run) -> None:
    """Run the real five-agent leak, quality, distribution and dispatch workflows."""
    P = svc.partners
    fail = r.variant == "negative"
    if fail:
        P.policy["T5.route"] = "no_route"
        P.policy["E5.available_kw"] = 8
    P.e1_publish_supply(correlation_id=r.cid)
    svc.w3.publish_irrigation_availability("ZONE-DEMO-01", r.cid)
    leak = svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    leak = svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    r.check("W1 verified leak from two abnormal readings", leak["status"] == "leak_verified", str(leak))

    quality = svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8})
    r.check("W2 raised a major turbidity alert", quality.get("status") == "alert" and quality.get("severity") == "major", str(quality))
    zone = svc.world.zone("ZONE-DEMO-01")
    r.check("W3 withheld irrigation while quality is unsafe", zone["quality_state"] == "unsafe"
            and zone["available_m3"] == 8 and any(
                e["envelope"]["payload"]["available_m3"] is None
                for e in r.events("water.irrigation.availability")))
    cap = r.task("energy.capacity.assess")
    if fail:
        # W3's actual leak hand-off has already requested the 12 kW pump assessment.
        cap = r.task("energy.capacity.assess")
        r.check("E5 capacity is insufficient for redistribution", cap and cap["state"] == "completed"
                and cap["result"]["payload"]["capacity_state"] == "insufficient", str(cap and cap["state"]))
        r.check("W3 held redistribution because capacity is insufficient",
                any(d["decision"] == "HOLD" and "insufficient" in d["reason"].lower()
                    for d in r.decisions("water.distribution-load")))
    else:
        r.check("E5 capacity is sufficient for redistribution", cap and cap["state"] == "completed"
                and cap["result"]["payload"]["capacity_state"] == "available", str(cap and cap["state"]))
        r.check("W3 planned simulated redistribution", any(
            d["decision"] == "PLAN_REDISTRIBUTION" for d in r.decisions("water.distribution-load")))

    mr = svc.w4.requests()[0]
    route = r.task("transportation.route.plan")
    if fail:
        r.check("T5 rejected repair route with NO_ROUTE", route and route["state"] == "rejected"
                and route["reason_code"] == "NO_ROUTE")
        r.check("W4 preserved held repair and open leak", mr["status"] == "route_unavailable"
                and svc.world.open_incident("leak", asset_id="PIPE-DEMO-01") is not None)
        r.check("W2 advisory remains active and W5 warns citizens",
                svc.world.open_incident("quality", zone_id="ZONE-DEMO-01") is not None
                and svc.world.zone("ZONE-DEMO-01")["service_state"] == "advisory"
                and any(n["kind"] == "quality" for n in svc.w5.public_status()["notices"]))
        return

    r.check("T5 supplied a route avoiding the closed segment", route and route["state"] == "completed"
            and route["result"]["payload"].get("route_id"))
    r.check("W4 dispatched a crew on the approved route", mr["status"] == "crew_en_route" and mr["route"] is not None)
    if mr["status"] != "crew_en_route":
        return
    simulate_repair(svc, mr["request_id"])
    r.check("Repair closed out without clearing active quality advisory",
            svc.world.open_incident("leak", asset_id="PIPE-DEMO-01") is None
            and svc.world.open_incident("quality", zone_id="ZONE-DEMO-01") is not None
            and svc.world.zone("ZONE-DEMO-01")["quality_state"] == "unsafe"
            and svc.world.zone("ZONE-DEMO-01")["service_state"] == "advisory")
    # Restoration is based on two independent fresh, complete normal samples.
    baseline = {"turbidity_ntu": 0.4, "chlorine_mg_l": 0.8, "ph": 7.4}
    first = svc.w2.ingest("PIPE-DEMO-01", baseline)
    still_unsafe = svc.world.zone("ZONE-DEMO-01")["quality_state"] == "unsafe"
    second = svc.w2.ingest("PIPE-DEMO-01", baseline)
    r.check("One normal sample cannot clear the advisory", first["status"] != "restored" and still_unsafe)
    r.check("W2 restored quality only after two fresh normal samples", second["status"] == "restored"
            and svc.world.zone("ZONE-DEMO-01")["quality_state"] == "safe"
            and svc.world.open_incident("quality", zone_id="ZONE-DEMO-01") is None, str(second))
    r.check("W5 communicated the advisory and subsequent restoration",
            any(n["kind"] == "quality" for n in svc.w5.public_status()["notices"])
            and any("restored" in n["message"].lower() or "safe" in n["message"].lower()
                    for n in svc.w5.public_status()["notices"]))
    r.check("T2 closure and reopening messages completed",
            r.task("transportation.road.closure.request")["state"] == "completed"
            and r.task("transportation.road.reopen.request")["state"] == "completed")


RUNNERS: dict[str, Callable] = {
    "SCN-water-road-01": water_road, "SCN-irrigation": irrigation, "SCN-building-fire": building_fire,
    "SCN-water-quality": water_quality, "SCN-drain-report": drain_report, "SCN-pump-capacity": pump_capacity,
    "SCN-city-learning": city_learning, "SCN-water-emergency-01": combined_water_emergency,
}


def run_scenario(svc: WaterService, scenario_id: str, variant: str = "positive", reset: bool = True) -> dict:
    if scenario_id not in RUNNERS:
        raise KeyError(scenario_id)
    if variant not in ("positive", "negative"):
        raise ValueError("variant must be positive|negative")
    with svc.lock:
        if reset:
            clock.reset()
            svc.reset()
        try:
            return Run(svc, scenario_id, variant).execute(RUNNERS[scenario_id])
        finally:
            svc.partners.policy.update({"T2.closure": "approve_with_evidence", "T5.route": "ok",
                                        "E5.source_state": "valid",
                                        "E5.available_kw": svc.world.fx["energy_fixture"]["available_kw"]})
