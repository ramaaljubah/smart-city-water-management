"""Management case execution through the public simulation API."""

import json
from pathlib import Path

import pytest

from water_app.clock import clock, parse_time


CASES = Path(__file__).resolve().parent.parent / "docs" / "scenario_cases"
RUN_CASE = "/api/scenario-cases/run"
FIXED_TIME = "2026-12-10T19:44:12+02:00"
HOLD_EXPLANATION = "Transportation could not provide a valid repair route (NO_ROUTE). Crew dispatch is on hold."
MISSING = object()


def load_case(name):
    return json.loads((CASES / f"scenario_{name}.json").read_text(encoding="utf-8"))


def run_case(client, name):
    response = client.post(RUN_CASE, json=load_case(name))
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["passed"], result["checks"]
    assert result["simulation_time"] == result["started_at"] == result["finished_at"] == FIXED_TIME
    assert result["participating_agents"] == ["W1", "W3", "W4", "W5"]
    return result


def task(svc, task_type):
    return svc.db.one("SELECT * FROM tasks WHERE task_type=?", (task_type,))


def simulation_state(svc):
    return (clock.iso(), svc.partners.policy.copy(), svc.adapter.scenario_id,
            svc.snapshot(), list(svc.db.conn.iterdump()))


def test_case_files_differ_only_in_t5_route():
    success = load_case("success")
    unavailable = load_case("unavailable")
    assert success["mock_policy"] == {"T2.closure": "approve_with_evidence", "T5.route": "ok"}
    assert unavailable["mock_policy"]["T5.route"] == "no_route"
    unavailable["mock_policy"]["T5.route"] = "ok"
    assert success == unavailable
    assert success["simulation_time"] == FIXED_TIME
    assert success["readings"] == [
        {"asset_id": "PIPE-DEMO-01", "pressure_kpa": 200, "flow_lps": 18},
        {"asset_id": "PIPE-DEMO-01", "pressure_kpa": 195, "flow_lps": 19},
    ]


def test_success_case_assigns_route_and_completes_repair(client, svc):
    result = run_case(client, "success")
    maintenance = result["maintenance"]
    route = task(svc, "transportation.route.plan")
    assert route["state"] == "completed"
    assert maintenance["route"] == route["result"]["payload"]
    assert maintenance["route"]["route_id"] == "ROUTE-MOCK-002"
    assert maintenance["route"]["eta_s"] == 235
    timeline = [step["status"] for step in maintenance["timeline"]]
    assert timeline.index("crew_en_route") < timeline.index("repair_completed") < timeline.index("completed")
    notes = [step["note"] for step in maintenance["timeline"]]
    assert notes.index("T2 closure v2 confirmed") < timeline.index("crew_en_route")
    assert timeline.count("crew_en_route") == 1
    assert maintenance["status"] == "completed"
    assert svc.world.open_incident("leak", asset_id="PIPE-DEMO-01") is None
    assert svc.world.segment("SEG-DEMO-01")["state"] == "open"
    assert svc.world.segment("SEG-DEMO-01")["road_state_version"] == 3
    assert svc.world.latest_reading("pressure_flow", "PIPE-DEMO-01")["values_json"] == {
        "pressure_kpa": 420, "flow_lps": 12,
    }


def test_case_response_captures_recorded_activity(client):
    result = run_case(client, "unavailable")
    handoff = next(message for message in result["messages"] if message["msg_key"] == "local_handoff")
    assert handoff["at"] == FIXED_TIME
    assert handoff["summary"] == "Leak verified - assess repair"
    assert handoff["counterpart_agent_id"] == "water.maintenance-dispatch"
    rejection = next(message for message in result["messages"] if message["status"] == "rejected")
    assert rejection["msg_key"] == "transportation.route.plan"
    assert rejection["reason_code"] == "NO_ROUTE"
    assert result["service_notices"] == [
        {"source_agent": notice["source_agent"], "message": notice["message"],
         "service_state": notice["service_state"], "created_at": notice["created_at"]}
        for notice in reversed(client.get("/api/citizen/status").json()["notices"])
    ]
    assert result["service_notices"]


def test_unavailable_case_holds_dispatch_and_blocks_completion(client, svc):
    result = run_case(client, "unavailable")
    maintenance = result["maintenance"]
    route = task(svc, "transportation.route.plan")
    assert route["state"] == "rejected"
    assert route["ack"]["payload"]["reason_code"] == "NO_ROUTE"
    assert route["result"] is None
    assert result["explanation"] == HOLD_EXPLANATION
    assert maintenance["status"] == "route_unavailable"
    assert maintenance["reason_code"] == "NO_ROUTE"
    assert maintenance["route"] is None
    assert maintenance["closure_state"] == "closed"
    assert any(step["note"] == "T2 closure v2 confirmed" for step in maintenance["timeline"])
    assert all(step["status"] not in ("crew_en_route", "repair_completed", "completed")
               for step in maintenance["timeline"])
    assert task(svc, "transportation.road.reopen.request") is None
    assert svc.world.open_incident("leak", asset_id="PIPE-DEMO-01") is not None
    assert svc.w4.state == "waiting"
    hold = svc.db.one("SELECT * FROM decisions WHERE agent_id=? AND decision='HOLD'", (svc.w4.wire_id,))
    assert "NO_ROUTE" in hold["reason"]

    before = simulation_state(svc)
    completion = client.post(f"/api/maintenance/{maintenance['request_id']}/complete")
    assert completion.status_code == 409
    assert completion.json()["detail"]["detail"] == "Repair cannot be marked completed while crew dispatch is on hold."
    assert simulation_state(svc) == before


def test_unavailable_case_expiry_reopens_road_and_preserves_hold(client, svc):
    maintenance = run_case(client, "unavailable")["maintenance"]
    request_id = maintenance["request_id"]
    notices = client.get("/api/citizen/status").json()["notices"]
    clock.freeze(parse_time(maintenance["effective_until"]))

    assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": [request_id]}
    reopened = client.get("/api/maintenance").json()[0]
    assert reopened["closure_state"] == "reopened"
    assert reopened["status"] == "route_unavailable"
    assert reopened["route"] is None and reopened["reason_code"] == "NO_ROUTE"
    assert svc.w4.state == "waiting"
    assert all(step["status"] not in ("repair_completed", "completed") for step in reopened["timeline"])
    assert svc.world.segment(maintenance["segment_id"])["state"] == "open"
    assert svc.world.pipe(maintenance["asset_id"])["status"] == "leak"
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"])["status"] == "verified"
    assert client.get("/api/citizen/status").json()["notices"] == notices
    assert client.post(f"/api/maintenance/{request_id}/complete").status_code == 409
    assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": []}


def assert_completion_conflict(client, svc, reason):
    request_id = svc.w4.requests()[0]["request_id"]
    before = simulation_state(svc)
    response = client.post(f"/api/maintenance/{request_id}/complete")
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "CONFLICT"
    assert reason in response.json()["detail"]["detail"]
    assert simulation_state(svc) == before


def test_rejected_closure_blocks_repair(client, svc):
    response = client.post("/api/scenarios/SCN-water-road-01/run?variant=negative")
    assert response.json()["passed"]
    clock.freeze(parse_time(FIXED_TIME))
    mr = svc.w4.requests()[0]
    assert mr["status"] == "closure_rejected" and mr["route"] is None
    assert_completion_conflict(client, svc, "APPROVAL_REQUIRED")


@pytest.mark.parametrize("accepted", [False, True])
def test_pending_closure_blocks_repair(client, svc, monkeypatch, accepted):
    def pending(request):
        if accepted:
            svc.partners._ack(request, "T2", "accepted")

    monkeypatch.setattr(svc.partners, "_transportation_road_closure_request", pending)
    clock.freeze(parse_time(FIXED_TIME))
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    assert svc.w4.requests()[0]["status"] == ("closure_under_review" if accepted else "closure_requested")
    assert_completion_conflict(client, svc, "T2 closure approval")


@pytest.mark.parametrize("missing", ["dispatch", "route", "mismatched_route"])
def test_repair_requires_recorded_dispatch_and_assignment(client, svc, missing):
    clock.freeze(parse_time(FIXED_TIME))
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    mr = svc.w4.requests()[0]
    assert mr["status"] == "crew_en_route"
    if missing == "dispatch":
        changes = {"timeline": [s for s in mr["timeline"] if s["status"] != "crew_en_route"]}
    else:
        changes = {"route": None if missing == "route" else {**mr["route"], "route_id": "unassigned"}}
    svc.db.update("maintenance_requests", "request_id", mr["request_id"], changes)
    assert_completion_conflict(client, svc, "crew dispatch" if missing == "dispatch" else "valid route")


def test_repeated_completion_is_a_noop(client, svc):
    mr = run_case(client, "success")["maintenance"]
    before = simulation_state(svc)
    assert client.post(f"/api/maintenance/{mr['request_id']}/complete").json()["status"] == "completed"
    assert simulation_state(svc) == before
    notices = client.get("/api/citizen/status").json()["notices"]
    assert sum(n["message"] == "Repair complete - service restoration" for n in notices) == 1


def test_expiry_preserves_pending_route_and_open_incident(client, svc, monkeypatch):
    monkeypatch.setattr(svc.partners, "_transportation_route_plan", lambda request: None)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    maintenance = svc.w4.requests()[0]
    assert maintenance["status"] == "route_requested" and maintenance["route"] is None
    clock.freeze(parse_time(maintenance["effective_until"]))
    assert_completion_conflict(client, svc, "route_requested")
    notices = client.get("/api/citizen/status").json()["notices"]

    assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": [maintenance["request_id"]]}
    reopened = svc.w4.requests()[0]
    assert reopened["closure_state"] == "reopened" and reopened["status"] == "route_requested"
    assert reopened["route"] is None
    assert_completion_conflict(client, svc, "route_requested")
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is not None
    assert client.get("/api/citizen/status").json()["notices"] == notices


def test_expiry_retries_road_reopening_after_a_recorded_repair(client, svc, monkeypatch):
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    maintenance = svc.w4.requests()[0]
    request_id = maintenance["request_id"]
    assert maintenance["status"] == "crew_en_route"

    def reject_reopening(request):
        svc.partners._ack(request, "T2", "rejected", "CONFLICT")

    with monkeypatch.context() as patch:
        patch.setattr(svc.partners, "_transportation_road_reopen_request", reject_reopening)
        response = client.post(f"/api/maintenance/{request_id}/complete")
    assert response.status_code == 200
    assert response.json()["status"] == "reopen_rejected"
    assert any(step["status"] == "repair_completed" for step in response.json()["timeline"])
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is not None
    clock.freeze(parse_time(maintenance["effective_until"]))

    assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": [request_id]}
    completed = svc.w4.requests()[0]
    assert completed["closure_state"] == "reopened" and completed["status"] == "completed"
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is None
    notices = client.get("/api/citizen/status").json()["notices"]
    assert sum(notice["message"] == "Repair complete - service restoration" for notice in notices) == 1
    assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": []}
    assert client.post(f"/api/maintenance/{request_id}/complete").json()["status"] == "completed"
    assert client.get("/api/citizen/status").json()["notices"] == notices


def test_repair_recorded_while_expiry_reopening_is_pending(client, svc, monkeypatch):
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    maintenance = svc.w4.requests()[0]
    request_id = maintenance["request_id"]
    clock.freeze(parse_time(maintenance["effective_until"]))
    requests = []

    with monkeypatch.context() as patch:
        patch.setattr(svc.partners, "_transportation_road_reopen_request", requests.append)
        assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": [request_id]}
        assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": []}
        response = client.post(f"/api/maintenance/{request_id}/complete")
    assert response.status_code == 200
    assert response.json()["status"] == "repair_completed"
    before = simulation_state(svc)
    assert client.post(f"/api/maintenance/{request_id}/complete").json()["status"] == "repair_completed"
    assert simulation_state(svc) == before
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is not None

    [request] = requests
    svc.partners._transportation_road_reopen_request(request)
    svc.adapter.drain()
    assert svc.w4.requests()[0]["status"] == "completed"
    assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is None


@pytest.mark.parametrize("order", [("success", "unavailable"), ("unavailable", "success")])
def test_both_orders_reproduce_common_workflow(client, svc, order):
    common_workflow = []
    for name in order:
        assert client.post("/api/simulation/reset").status_code == 200
        assert svc.partners.policy["T5.route"] == "ok"
        result = run_case(client, name)
        assert result["maintenance"]["status"] == {"success": "completed", "unavailable": "route_unavailable"}[name]
        assert svc.w2.state == "idle"
        assert svc.world.zone("ZONE-DEMO-01")["available_m3"] == 8
        assert svc.db.one("SELECT * FROM decisions WHERE agent_id=? AND decision='PLAN_REDISTRIBUTION'", (svc.w3.wire_id,))

        readings = svc.db.all("SELECT observed_at, values_json FROM readings WHERE kind='pressure_flow' AND asset_id=? "
                              "ORDER BY id LIMIT 3", ("PIPE-DEMO-01",))
        assert [reading["observed_at"] for reading in readings] == [FIXED_TIME] * 3
        assert [reading["values_json"] for reading in readings] == [
            {"pressure_kpa": 420, "flow_lps": 12},
            {"pressure_kpa": 200, "flow_lps": 18},
            {"pressure_kpa": 195, "flow_lps": 19},
        ]
        closure = task(svc, "transportation.road.closure.request")
        assert closure["state"] == "completed"
        assert closure["result"]["payload"]["road_state_version"] == 2
        supply = svc.db.one("SELECT envelope FROM messages WHERE msg_key='energy.supply.status'")["envelope"]["payload"]
        common_workflow.append((closure["request"]["payload"], closure["result"]["payload"], supply,
                                task(svc, "transportation.route.plan")["request"]["payload"]))
        if name == "unavailable":
            maintenance = result["maintenance"]
            clock.freeze(parse_time(maintenance["effective_until"]))
            assert client.post("/api/maintenance/check-expiry").json() == {"reopen_requested": [maintenance["request_id"]]}
            assert svc.w4.requests()[0]["status"] == "route_unavailable"
            assert svc.world.open_incident("leak", asset_id=maintenance["asset_id"]) is not None

    assert common_workflow[0] == common_workflow[1]


def test_case_resets_previous_run_without_separate_reset_call(client, svc):
    blocked = run_case(client, "unavailable")
    success = run_case(client, "success")
    assert success["maintenance"]["request_id"] == blocked["maintenance"]["request_id"]
    assert success["maintenance"]["status"] == "completed"
    assert success["maintenance"]["route"]["route_id"] == "ROUTE-MOCK-002"
    assert svc.partners.policy["T5.route"] == "ok"


@pytest.mark.parametrize(("path", "value"), [
    (("format_version",), MISSING),
    (("format_version",), "2.0"),
    (("scenario_id",), "SCN-water-quality"),
    (("simulation_time",), "2026-12-10T19:44:12"),
    (("simulation_time",), "2026-02-30T19:44:12+02:00"),
    (("simulation_time",), "2026-12-10T19:44:12+02:99"),
    (("simulation_time",), "0001-01-01T01:00:00+02:00"),
    (("simulation_time",), "9999-12-31T23:40:00+02:00"),
    (("simulation_time",), 1796924652),
    (("mock_policy", "T2.closure"), "reject"),
    (("mock_policy", "T5.route"), MISSING),
    (("mock_policy", "T5.route"), "available"),
    (("mock_policy", "E5.available_kw"), 0),
    (("readings",), MISSING),
    (("readings",), []),
    (("readings",), "200/18, 195/19"),
    (("readings", 1, "asset_id"), "PIPE-DEMO-02"),
    (("readings", 1, "flow_lps"), MISSING),
    (("readings", 1, "pressure_kpa"), "195"),
    (("readings", 1, "flow_lps"), True),
    (("readings", 1, "flow_lps"), -1),
])
def test_invalid_case_leaves_simulation_untouched(client, svc, path, value):
    run_case(client, "unavailable")
    before = simulation_state(svc)
    payload = load_case("success")
    fields = payload
    for key in path[:-1]:
        fields = fields[key]
    if value is MISSING:
        del fields[path[-1]]
    else:
        fields[path[-1]] = value

    response = client.post(RUN_CASE, json=payload)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", *path]
    assert simulation_state(svc) == before


@pytest.mark.parametrize("body", ["{", "[]"])
def test_invalid_json_or_top_level_type_leaves_simulation_untouched(client, svc, body):
    run_case(client, "success")
    before = simulation_state(svc)
    assert client.post(RUN_CASE, content=body, headers={"Content-Type": "application/json"}).status_code == 422
    assert simulation_state(svc) == before


@pytest.mark.parametrize("number", ["NaN", "1e400"])
def test_nonfinite_readings_are_rejected_without_mutation(client, svc, number):
    run_case(client, "unavailable")
    before = simulation_state(svc)
    body = (CASES / "scenario_success.json").read_text(encoding="utf-8")
    body = body.replace('"flow_lps": 19', f'"flow_lps": {number}')
    response = client.post(RUN_CASE, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "readings", 1, "flow_lps"]
    assert simulation_state(svc) == before


def test_builtin_variants_still_work_after_case(client, svc):
    run_case(client, "unavailable")
    for variant, status in (("positive", "completed"), ("negative", "closure_rejected")):
        response = client.post("/api/scenarios/SCN-water-road-01/run", params={"variant": variant})
        assert response.status_code == 200
        assert response.json()["passed"], response.json()["checks"]
        assert svc.w4.requests()[0]["status"] == status
