"""Zero, missing, null and stale data across Water workflows."""
from datetime import timedelta

import pytest

from tests.conftest import API_KEY, envelope
from tests.test_hub import fake_hub, supply_event
from tests.test_task_lifecycle import completion, reply, request_capacity
from water_app.clock import clock
from water_app.config import settings
from water_app.service import WaterService

ZONE = "ZONE-DEMO-01"
FACILITY = "FAC-DEMO-03"
PUMP = "PUMP-DEMO-01"
PIPE = "PIPE-DEMO-01"


def latest_decision(svc, agent="water.distribution-load"):
    return svc.db.one("SELECT * FROM decisions WHERE agent_id=? ORDER BY seq DESC LIMIT 1", (agent,))


@pytest.mark.parametrize(("demand", "supply", "state", "capacity", "action"), [
    (12, 15, "available", "available", "PLAN_REDISTRIBUTION"),
    (20, 15, "available", "insufficient", "HOLD"),
    (12, 0, "available", "insufficient", "HOLD"),
    (12, None, "available", "unknown", "HOLD"),
    (12, None, "unknown", "unknown", "HOLD"),
    (12, 0, "unavailable", "unknown", "HOLD"),
])
def test_e1_and_e5_keep_numeric_and_unknown_capacity_distinct(svc, demand, supply, state, capacity, action):
    event = svc.partners.e1_publish_supply(available_kw=supply, supply_state=state)
    assert event["payload"]["available_kw"] == supply
    assert svc.w3.energy_state(FACILITY, PUMP)[1]["available_kw"] == supply
    sent = svc.w3.request_pump_capacity(demand, svc.w3.new_correlation())
    task = svc.db.one("SELECT result FROM tasks WHERE task_id=?", (sent["task_id"],))
    assert task["result"]["payload"]["capacity_state"] == capacity
    assert latest_decision(svc)["decision"] == action


def test_mock_supply_api_distinguishes_omitted_fixture_input_and_null(client, svc):
    assert client.post("/api/mock/e1/supply-status", json={}).json()["payload"]["available_kw"] == 15
    assert client.post("/api/mock/e1/supply-status", json={"available_kw": None}).json()["payload"]["available_kw"] is None
    assert svc.w3.energy_state(FACILITY, PUMP)[0] == "unknown"
    assert client.post("/api/mock/e1/supply-status", json={"supply_state": "unknown"}).json()["payload"]["available_kw"] is None
    assert client.post("/api/mock/e1/supply-status", json={"available_kw": 0}).json()["payload"]["available_kw"] == 0


def test_an_older_supply_event_cannot_replace_a_newer_zero(svc):
    clock.freeze()
    current = svc.partners.e1_publish_supply(available_kw=0)
    svc.partners.e1_publish_supply(available_kw=15, observed_offset_minutes=1)
    record = svc.w3.energy_state(FACILITY, PUMP)[1]
    assert record["message_id"] == current["message_id"] and record["available_kw"] == 0


def test_missing_wire_power_field_is_rejected_without_overwriting_supply(client, svc):
    svc.partners.e1_publish_supply(available_kw=0)
    original = svc.w3.energy_state(FACILITY, PUMP)[1]
    event = supply_event(svc, FACILITY)
    event["payload"]["asset_id"] = PUMP
    del event["payload"]["available_kw"]
    assert client.post("/v1/events", json=event, headers={"X-API-Key": API_KEY}).status_code == 422
    assert svc.w3.energy_state(FACILITY, PUMP)[1] == original


@pytest.mark.parametrize(("offset", "valid_minutes", "state"), [(11, 30, "stale"), (0, 1, "expired")])
def test_old_or_expired_e1_observation_cannot_enable_pump(svc, offset, valid_minutes, state):
    clock.freeze()
    svc.partners.e1_publish_supply(observed_offset_minutes=offset, valid_minutes=valid_minutes)
    if state == "expired":
        clock.advance(minutes=1)
    assert svc.w3.energy_state(FACILITY, PUMP)[0] == state
    svc.w3.request_pump_capacity(12, svc.w3.new_correlation())
    assert latest_decision(svc)["decision"] == "HOLD"


def test_unavailable_e5_and_missing_e1_cannot_enable_pump(svc):
    assert svc.w3.energy_state(FACILITY, PUMP) == ("unknown", None)
    svc.w3.request_pump_capacity(12, svc.w3.new_correlation())
    assert "missing record" in latest_decision(svc)["reason"]
    svc.partners.e1_publish_supply()
    svc.partners.policy["E5.source_state"] = "unavailable"
    sent = svc.w3.request_pump_capacity(12, svc.w3.new_correlation())
    task = svc.db.one("SELECT * FROM tasks WHERE task_id=?", (sent["task_id"],))
    assert task["state"] == "rejected" and task["reason_code"] == "SERVICE_UNAVAILABLE"
    assert latest_decision(svc)["decision"] == "HOLD"


@pytest.mark.parametrize(("e1_kw", "e5_kw"), [(0, 15), (15, 0), (15, None), (None, 15)])
def test_fake_hub_available_label_cannot_override_insufficient_or_unknown_power(fake_hub, e1_kw, e5_kw):
    hub, make_service = fake_hub
    svc = make_service()
    event = supply_event(svc, FACILITY)
    event["payload"].update(asset_id=PUMP, available_kw=e1_kw)
    req = request_capacity(svc)
    done = {**completion(), "available_kw": e5_kw}
    hub.items = [event, reply(svc, req, "task_ack", "accepted"), reply(svc, req, "task_status", "completed", done)]
    assert svc.transport.poll_once() == 3
    assert latest_decision(svc)["decision"] == "HOLD"


def test_asset_supply_scopes_survive_migration_and_restart(tmp_path, svc):
    path = str(tmp_path / "power.db")
    app = WaterService(db_path=path, mode="mock")
    # Simulate the preceding database schema, keyed only by facility.
    app.db.conn.executescript(
        "ALTER TABLE energy_status RENAME TO energy_status_new;"
        "CREATE TABLE energy_status (facility_id TEXT PRIMARY KEY, asset_id TEXT, supply_state TEXT,"
        "backup_state TEXT, available_kw REAL, observed_at TEXT, valid_until TEXT, source_ref TEXT, message_id TEXT);"
        "DROP TABLE energy_status_new;"
    )
    app.partners.e1_publish_supply(available_kw=0)
    app.db.conn.close()
    app = WaterService(db_path=path, mode="mock")
    scoped = supply_event(app, FACILITY)
    scoped["payload"]["asset_id"] = "SYNTHETIC-OTHER-PUMP"
    assert app.adapter.receive(scoped)["accepted"]
    assert app.adapter.receive(supply_event(app, FACILITY))["accepted"]  # facility-wide default
    app.db.conn.close()
    app = WaterService(db_path=path, mode="mock")
    assert app.w3.energy_state(FACILITY, PUMP)[1]["available_kw"] == 0
    assert app.w3.energy_state(FACILITY, "SYNTHETIC-OTHER-PUMP")[1]["available_kw"] == 15
    assert app.db.scalar("SELECT COUNT(*) FROM energy_status WHERE facility_id=?", (FACILITY,)) == 3
    app.db.conn.close()


@pytest.mark.parametrize(("quality", "amount", "expected"), [
    ("safe", 8, 8), ("safe", 0, 0), ("safe", None, None), ("unknown", 8, None), ("unsafe", 8, None),
])
def test_r22_reports_zero_and_null_without_reserving_water(client, svc, quality, amount, expected):
    svc.world.update_zone(ZONE, quality_state=quality)
    published = client.post("/api/w3/irrigation-availability", json={"zone_id": ZONE, "available_m3": amount})
    assert published.json()["payload"]["available_m3"] == expected
    assert published.json()["payload"]["quality_state"] == quality
    before = svc.world.zone(ZONE)
    req = svc.partners.a4_irrigation_assess(ZONE, 12)["request"]
    result = svc.db.one("SELECT result FROM tasks WHERE task_id=?", (req["task_id"],))["result"]["payload"]
    assert result["available_m3"] == expected and result["quality_state"] == quality
    assert svc.world.zone(ZONE) == before
    assert latest_decision(svc)["decision"] == ("HOLD" if not expected else "ASSESSED")


def test_r22_missing_expired_and_elapsed_window_are_not_renewed_by_publish(client, svc):
    clock.freeze()
    end = clock.iso()
    svc.world.update_zone(ZONE, availability_valid_until=end)
    before = svc.world.zone(ZONE)
    published = client.post("/api/w3/irrigation-availability", json={"zone_id": ZONE})
    assert published.json()["payload"]["available_m3"] is None
    assert svc.world.zone(ZONE) == before
    for zone, reason in [(ZONE, "STALE_DATA"), ("UNKNOWN-ZONE", "INVALID_INPUT")]:
        req = svc.partners.a4_irrigation_assess(zone, 12)["request"]
        task = svc.db.one("SELECT * FROM tasks WHERE task_id=?", (req["task_id"],))
        assert task["reason_code"] == reason and task["result"] is None
    svc.world.update_zone(ZONE, availability_valid_until=None)
    req = svc.partners.a4_irrigation_assess(ZONE, 12)["request"]
    assert svc.db.scalar("SELECT reason_code FROM tasks WHERE task_id=?", (req["task_id"],)) == "STALE_DATA"
    svc.w3.set_availability(ZONE, 8)
    req = envelope(svc, source="A4", key="water.irrigation.assess", payload={
        "zone_id": ZONE, "required_m3": 12,
        "window_start": clock.iso(clock.now() - timedelta(minutes=1)), "window_end": end})
    svc.adapter.receive(req)
    assert svc.db.scalar("SELECT reason_code FROM tasks WHERE task_id=?", (req["task_id"],)) == "STALE_DATA"


def test_partial_quality_update_cannot_refresh_expired_parameters_or_certify_safe(client, svc):
    clock.freeze()
    clock.advance(seconds=settings.freshness_seconds + 1)
    svc.w3.set_availability(ZONE, 8)
    out = svc.w2.ingest(PIPE, {"turbidity_ntu": 0})
    assert out["status"] == "incomplete_reading"
    data = client.get("/api/state").json()
    assert data["quality"][ZONE]["values"] == {"turbidity_ntu": 0}
    assert next(zone for zone in data["zones"] if zone["zone_id"] == ZONE)["quality_state"] == "unknown"
    published = svc.w3.publish_irrigation_availability(ZONE)["payload"]
    assert published["quality_state"] == "unknown" and published["available_m3"] is None
    svc.w2.ingest(PIPE, {"chlorine_mg_l": 0.8, "ph": 7.4})
    assert svc.w3.publish_irrigation_availability(ZONE)["payload"]["available_m3"] == 8


def test_partial_normal_readings_cannot_clear_alert_after_other_parameters_expire(svc):
    clock.freeze()
    svc.w2.ingest(PIPE, {"turbidity_ntu": 8})
    clock.advance(seconds=settings.freshness_seconds + 1)
    for value in (0.5, 0.4):
        assert svc.w2.ingest(PIPE, {"turbidity_ntu": value})["status"] == "incomplete_reading"
    assert svc.world.open_incident("quality", zone_id=ZONE) is not None
    assert svc.world.zone_quality_state(svc.world.zone(ZONE)) == "unsafe"


def test_legacy_merged_quality_does_not_reappear_as_fresh_after_restart(tmp_path, svc):
    path = str(tmp_path / "quality.db")
    app = WaterService(db_path=path, mode="mock")
    app.db.conn.execute("ALTER TABLE readings DROP COLUMN independent_quality")
    app.db.conn.close()
    app = WaterService(db_path=path, mode="mock")
    assert app.world.zone_quality_state(app.world.zone(ZONE)) == "unknown"
    assert app.world.latest_reading("quality", PIPE)["values_json"]["ph"] == 7.4
    assert app.w2.ingest(PIPE, {"turbidity_ntu": 0.4, "chlorine_mg_l": 0.8, "ph": 7.4})["status"] == "normal"
    assert app.world.zone_quality_state(app.world.zone(ZONE)) == "safe"
    app.db.conn.close()


def test_expired_quality_observation_does_not_resurrect_older_value(svc):
    clock.freeze()
    clock.advance(seconds=1)
    svc.world.add_reading("quality", PIPE, ZONE, {"turbidity_ntu": 0}, valid_seconds=1)
    clock.advance(seconds=1)
    values = svc.world.quality_values(svc.world.quality_samples(PIPE))
    assert "turbidity_ntu" not in values
    assert svc.world.zone_quality_state(svc.world.zone(ZONE)) == "unknown"


def test_incomplete_pressure_cannot_confirm_leak_or_citizen_report(client, svc):
    before = svc.world.latest_reading("pressure_flow", PIPE)
    for bad in ({}, {"pressure_kpa": None, "flow_lps": 0}):
        assert client.post("/api/sensors/pressure-flow", json={"asset_id": PIPE, **bad}).status_code == 422
    assert svc.world.latest_reading("pressure_flow", PIPE) == before
    svc.world.add_reading("pressure_flow", PIPE, ZONE, {"flow_lps": 0})
    assert svc.w1.evaluate(PIPE)["status"] == "incomplete_reading"
    monitored = next(pipe for pipe in client.get("/api/state").json()["pipes"] if pipe["asset_id"] == PIPE)
    assert monitored["reading"] == {"flow_lps": 0} and not monitored["reading_complete"]
    report = svc.w5.submit_report({"category": "leak", "zone_id": ZONE, "asset_id": PIPE})
    assert report["status"] == "under_review" and not report["evidence"]
    assert not svc.db.scalar("SELECT COUNT(*) FROM incidents")


def test_unmatched_waste_report_never_verifies_from_pipe_presence(svc):
    req = svc.partners.b2_report_review("UNMATCHED-REPORT", ZONE, "FIX-WATER-01")["request"]
    result = svc.db.one("SELECT result FROM tasks WHERE task_id=?", (req["task_id"],))["result"]["payload"]
    assert result["report_state"] == "rejected"
    assert not svc.db.one("SELECT evidence FROM reports WHERE report_id=?", ("UNMATCHED-REPORT",))["evidence"]


def test_missing_repair_evidence_cannot_be_replaced_by_status(client, svc):
    svc.w1.ingest(PIPE, 200, 18)
    svc.w1.ingest(PIPE, 195, 19)
    request = svc.w4.requests()[0]
    svc.db.update("maintenance_requests", "request_id", request["request_id"],
                  {"status": "completed", "timeline": None})
    response = client.post(f"/api/maintenance/{request['request_id']}/complete")
    assert response.status_code == 409
    assert svc.world.open_incident("leak", asset_id=PIPE) is not None
