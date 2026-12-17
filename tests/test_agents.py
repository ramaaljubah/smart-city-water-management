"""Unit behaviour of the five agents and their internal collaboration."""
from datetime import timedelta

import pytest

from water_app.clock import clock


# ------------------------------------------------------------------ W1
def test_w1_single_abnormal_reading_is_only_suspected(svc):
    out = svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    assert out["status"] == "suspected"
    assert svc.db.scalar("SELECT COUNT(*) FROM incidents") == 0


def test_w1_two_abnormal_readings_verify_leak_and_notify(svc):
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    out = svc.w1.ingest("PIPE-DEMO-01", 190, 19)
    assert out["status"] == "leak_verified"
    inc = svc.db.one("SELECT * FROM incidents")
    assert inc["kind"] == "leak" and inc["asset_id"] == "PIPE-DEMO-01"
    lanes = {(a["agent_id"], a["counterpart"]) for a in svc.db.all("SELECT * FROM agent_activity")}
    assert ("water.pressure-flow", "water.maintenance-dispatch") in lanes
    assert ("water.pressure-flow", "water.distribution-load") in lanes
    # a third abnormal reading must not create a duplicate incident
    assert svc.w1.ingest("PIPE-DEMO-01", 180, 20)["status"] == "already_verified"


def test_w1_stale_reading_not_verified(svc):
    old = clock.iso(clock.now() - timedelta(minutes=30))
    svc.w1.ingest("PIPE-DEMO-01", 200, 18, observed_at=old)
    out = svc.w1.ingest("PIPE-DEMO-01", 200, 18, observed_at=old)
    assert out["status"] == "stale_reading"
    assert svc.db.scalar("SELECT COUNT(*) FROM incidents") == 0


def test_w1_rejects_unknown_asset_and_bad_range(svc):
    with pytest.raises(ValueError):
        svc.w1.ingest("PIPE-NOPE", 200, 10)
    with pytest.raises(ValueError):
        svc.w1.ingest("PIPE-DEMO-01", -5, 10)


def test_w1_hydrant_assess_uses_only_hydrant_sensors(svc):
    svc.partners.c3_hydrant_assess({"lat": 31.53, "lon": 35.1}, 200)
    t = svc.db.one("SELECT * FROM tasks WHERE task_type='water.hydrant.assess'")
    hyd = t["result"]["payload"]["hydrants"]
    hydrant_ids = {h["hydrant_id"] for h in svc.world.hydrants()}
    assert hyd and all(h["hydrant_id"] in hydrant_ids for h in hyd)
    assert [(h["hydrant_id"], h["pressure_kpa"]) for h in hyd] == [("HYD-DEMO-01", 200)]


def test_w1_hydrant_stale_gives_stale_data(svc):
    clock.advance(minutes=20)
    svc.partners.c3_hydrant_assess({"lat": 31.53, "lon": 35.1}, 200)
    t = svc.db.one("SELECT * FROM tasks WHERE task_type='water.hydrant.assess'")
    assert t["state"] == "rejected" and t["reason_code"] == "STALE_DATA"
    assert t["result"] is None


# ------------------------------------------------------------------ W2
@pytest.mark.parametrize("values,severity", [
    ({"turbidity_ntu": 2.0}, None), ({"turbidity_ntu": 8}, "major"), ({"turbidity_ntu": 12}, "critical"),
    ({"chlorine_mg_l": 0.05}, "major"), ({"ph": 4.5}, "critical"), ({"ph": 9.5}, "major")])
def test_w2_severity_classification(svc, values, severity):
    out = svc.w2.ingest("PIPE-DEMO-02", values)
    if severity is None:
        assert out["status"] == "minor"
        assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE msg_key='water.quality.alert'") == 0
    else:
        assert out["severity"] == severity
        assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE msg_key='water.quality.alert' AND direction='out'") == 1


def test_w2_alert_holds_irrigation_and_informs_w5(svc):
    svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8})
    lanes = {(a["agent_id"], a["counterpart"]) for a in svc.db.all("SELECT * FROM agent_activity WHERE counterpart IS NOT NULL")}
    assert ("water.water-quality", "water.distribution-load") in lanes
    assert ("water.water-quality", "water.citizen-support") in lanes
    assert svc.world.zone("ZONE-DEMO-01")["quality_state"] == "unsafe"


def test_w2_restores_only_after_two_normal_readings(svc):
    svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 8})
    assert svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 0.5})["status"] == "normal"
    assert svc.world.zone("ZONE-DEMO-01")["quality_state"] == "unsafe"
    assert svc.w2.ingest("PIPE-DEMO-01", {"turbidity_ntu": 0.4})["status"] == "restored"
    assert svc.world.zone("ZONE-DEMO-01")["quality_state"] == "safe"


# ------------------------------------------------------------------ W3
def test_w3_availability_null_when_unsafe(svc):
    svc.world.update_zone("ZONE-DEMO-01", quality_state="unsafe")
    env = svc.w3.publish_irrigation_availability("ZONE-DEMO-01")
    assert env["payload"]["available_m3"] is None and env["payload"]["quality_state"] == "unsafe"


def test_w3_assessment_is_not_a_reservation(svc):
    svc.w3.set_availability("ZONE-DEMO-01", 8)
    svc.partners.a4_irrigation_assess("ZONE-DEMO-01", 5)
    svc.partners.a4_irrigation_assess("ZONE-DEMO-01", 5)
    results = [t["result"]["payload"]["available_m3"] for t in svc.db.all("SELECT * FROM tasks WHERE task_type='water.irrigation.assess'")]
    assert results == [8, 8]


def test_w3_consumption_rejects_missing_provenance(svc):
    with pytest.raises(ValueError):
        svc.w3.publish_consumption_summary("ZONE-DEMO-02", provenance={"data_kind": "guess"})


def test_w3_hold_without_any_e1_status(svc):
    svc.w3.request_pump_capacity(12, "11111111-1111-4111-8111-111111111111")
    last = svc.db.all("SELECT * FROM decisions WHERE agent_id='water.distribution-load' ORDER BY seq")[-1]
    assert last["decision"] == "HOLD" and "unknown" in last["reason"]


# ------------------------------------------------------------------ W4
def test_w4_never_publishes_road_events(svc):
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    out = svc.db.all("SELECT msg_key FROM messages WHERE direction='out' AND source_agent_id='water.maintenance-dispatch'")
    keys = {m["msg_key"] for m in out}
    assert "transportation.road.closed" not in keys and "transportation.road.reopened" not in keys
    assert "transportation.road.closure.request" in keys


def test_w4_closure_expiry_triggers_reopen(svc):
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    clock.advance(minutes=61)
    assert svc.w4.check_closure_expiry() == [svc.w4.requests()[0]["request_id"]]
    t = svc.db.one("SELECT * FROM tasks WHERE task_type='transportation.road.reopen.request'")
    assert t["state"] == "completed" and "expired" in t["request"]["payload"]["reason"]
    mr = svc.w4.requests()[0]
    assert mr["status"] == "crew_en_route"
    assert mr["closure_state"] == "reopened"
    assert svc.world.segment(mr["segment_id"])["state"] == "open"
    assert svc.world.open_incident("leak", asset_id=mr["asset_id"]) is not None


def test_w4_ignores_stale_road_version(svc):
    from tests.conftest import envelope
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    assert svc.world.segment("SEG-DEMO-01")["road_state_version"] == 2
    old = envelope(svc, source="T2", key="transportation.road.closed", message_type="event", payload={
        "segment_id": "SEG-DEMO-01", "effective_from": clock.iso(), "road_state_version": 1,
        "approval_ref": "APR-OLD", "effective_until": clock.iso(clock.now() + timedelta(minutes=5))},
        location={"lat": 31.53, "lon": 35.10})
    assert svc.adapter.receive(old)["http_status"] == 202
    assert svc.world.segment("SEG-DEMO-01")["road_state_version"] == 2


def test_w4_route_no_route(svc):
    svc.partners.policy["T5.route"] = "no_route"
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    assert svc.w4.requests()[0]["status"] == "route_unavailable"


# ------------------------------------------------------------------ W5
@pytest.mark.parametrize("data", [
    {"category": "leak", "zone_id": "ZONE-DEMO-01", "name": "Ali"},
    {"category": "leak", "zone_id": "ZONE-DEMO-01", "phone": "0599"},
    {"category": "leak", "zone_id": "ZONE-DEMO-01", "description": "call 0599 123 456 7"},
])
def test_w5_rejects_personal_data(svc, data):
    with pytest.raises(ValueError):
        svc.w5.submit_report(data)


def test_w5_report_verified_against_sensor(svc):
    svc.w1.ingest("PIPE-DEMO-03", 150, 20)  # abnormal but single reading
    r = svc.w5.submit_report({"category": "leak", "zone_id": "ZONE-DEMO-03", "asset_id": "PIPE-DEMO-03",
                              "description": "water on the street"})
    assert r["status"] == "verified"
    lanes = {(a["agent_id"], a["counterpart"]) for a in svc.db.all("SELECT * FROM agent_activity")}
    assert ("water.citizen-support", "water.pressure-flow") in lanes


def test_w5_report_not_confirmed_when_sensors_normal(svc):
    r = svc.w5.submit_report({"category": "low_pressure", "zone_id": "ZONE-DEMO-04"})
    assert r["status"] == "not_confirmed"


def test_w5_report_review_no_contamination_inferred(svc):
    svc.partners.b2_report_review("REPORT-X", "ZONE-DEMO-02", "FIX-WATER-01", category="waste_near_water")
    assert svc.world.zone("ZONE-DEMO-02")["quality_state"] == "safe"
    assert svc.db.scalar("SELECT COUNT(*) FROM incidents") == 0


def test_all_internal_lanes_exercised(svc):
    svc.partners.e1_publish_supply()
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w2.ingest("PIPE-DEMO-02", {"turbidity_ntu": 8})
    svc.w5.submit_report({"category": "leak", "zone_id": "ZONE-DEMO-01"})
    lanes = {(a["agent_id"].split(".")[1], a["counterpart"].split(".")[1])
             for a in svc.db.all("SELECT * FROM agent_activity WHERE counterpart IS NOT NULL")}
    expected = {("pressure-flow", "distribution-load"), ("pressure-flow", "maintenance-dispatch"),
                ("water-quality", "distribution-load"), ("water-quality", "citizen-support"),
                ("distribution-load", "citizen-support"), ("maintenance-dispatch", "citizen-support"),
                ("citizen-support", "pressure-flow")}
    assert expected <= lanes
    # every hand-off was published through the adapter as an agent_activity envelope
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE channel='internal' AND message_type='agent_activity'") \
        >= svc.db.scalar("SELECT COUNT(*) FROM agent_activity")
