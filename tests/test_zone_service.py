"""Task 2.1 public zone projection and independent recovery paths."""
import pytest

from tests.test_scenario_cases import run_case
from water_app.clock import clock
from water_app.scenarios import SCENARIOS
from water_app.service import WaterService

ZONE = "ZONE-DEMO-01"
PIPE = "PIPE-DEMO-01"


def leak(svc, pipe=PIPE):
    svc.w1.ingest(pipe, 180, 19)
    result = svc.w1.ingest(pipe, 170, 20)
    assert result["status"] == "leak_verified"
    return svc.db.scalar("SELECT request_id FROM maintenance_requests WHERE incident_id=?", (result["incident_id"],))


def public(svc):
    return next(z for z in svc.w5.public_status()["zones"] if z["zone_id"] == ZONE)


def restore_quality(svc):
    for value in (0.5, 0.4):
        result = svc.w2.ingest(PIPE, {"turbidity_ntu": value})
    assert result["status"] == "restored"


@pytest.mark.parametrize("repair_first", [True, False])
def test_overlapping_quality_and_leak(svc, repair_first):
    svc.partners.e1_publish_supply()
    rid = leak(svc)
    before = public(svc)
    assert before["service_state"] == "repair_in_progress" and before["quality_state"] == "safe"
    assert before["restoration_eta"]
    svc.w2.ingest(PIPE, {"turbidity_ntu": 8})
    assert public(svc)["service_state"] == "advisory"
    assert public(svc)["restoration_eta"] == before["restoration_eta"]
    if repair_first:
        svc.w4.complete_repair(rid)
        assert public(svc)["service_state"] == "advisory"
        assert public(svc)["restoration_eta"] is None
        assert svc.w3.publish_irrigation_availability(ZONE)["payload"]["available_m3"] is None
        restore_quality(svc)
    else:
        restore_quality(svc)
        assert public(svc) == before
        svc.w4.complete_repair(rid)
    assert public(svc)["service_state"] == "normal"
    assert public(svc)["restoration_eta"] is None
    assert svc.world.zone(ZONE)["available_m3"] == 8


def test_two_repairs_track_remaining_eta(svc):
    svc.partners.e1_publish_supply()
    first = leak(svc)
    eta = public(svc)["restoration_eta"]
    clock.advance(minutes=1)
    second = leak(svc, "PIPE-DEMO-05")
    assert public(svc)["restoration_eta"] > eta
    svc.w4.complete_repair(second)
    assert public(svc)["service_state"] == "repair_in_progress"
    assert public(svc)["restoration_eta"] == eta
    svc.w4.complete_repair(first)
    assert public(svc)["service_state"] == "normal"


@pytest.mark.parametrize("post_kw, expected", [(4, "interrupted"), (15, "normal")])
def test_superseded_capacity_cannot_change_repair_outcome(svc, monkeypatch, post_kw, expected):
    svc.partners.e1_publish_supply()
    delayed = []
    with monkeypatch.context() as patch:
        patch.setattr(svc.partners, "_energy_capacity_assess", delayed.append)
        rid = leak(svc)
    svc.partners.policy["E5.available_kw"] = post_kw
    svc.w4.complete_repair(rid)
    assert svc.db.scalar("SELECT count(*) FROM tasks WHERE task_type='energy.capacity.assess'") == 2
    assert public(svc)["service_state"] == expected
    before = svc.w5.public_status()
    svc.partners.policy["E5.available_kw"] = 15 if post_kw == 4 else 4
    svc.partners._energy_capacity_assess(delayed[0])
    svc.adapter.drain()
    assert svc.db.scalar("SELECT state FROM tasks WHERE task_id=?", (delayed[0]["task_id"],)) == "completed"
    assert svc.w5.public_status() == before
    if post_kw == 4:
        assert svc.snapshot()["network_status"] == "alert"
        svc.w3.request_pump_capacity(12, svc.w3.new_correlation(), zone_id=ZONE)
        assert public(svc)["service_state"] == "normal"


def test_older_success_cannot_override_newer_hold_with_two_active_leaks(svc, monkeypatch):
    svc.partners.e1_publish_supply()
    delayed = []
    with monkeypatch.context() as patch:
        patch.setattr(svc.partners, "_energy_capacity_assess", delayed.append)
        leak(svc)
    svc.partners.policy["E5.available_kw"] = 3
    leak(svc, "PIPE-DEMO-05")
    assert public(svc)["service_state"] == "interrupted"
    svc.partners.policy["E5.available_kw"] = 15
    svc.partners._energy_capacity_assess(delayed[0])
    svc.adapter.drain()
    assert public(svc)["service_state"] == "interrupted"


def test_repair_does_not_renew_expired_allocation(svc):
    rid = leak(svc)
    expiry = svc.world.zone(ZONE)["availability_valid_until"]
    clock.advance(minutes=20)
    svc.partners.e1_publish_supply()
    svc.w4.complete_repair(rid)
    assert svc.world.zone(ZONE)["availability_valid_until"] == expiry
    assert svc.w3.publish_irrigation_availability(ZONE)["payload"]["available_m3"] is None


def test_restart_keeps_conditions_and_capacity_hold(tmp_path):
    path = str(tmp_path / "zones.sqlite3")
    svc = WaterService(db_path=path, mode="mock")
    svc.partners.e1_publish_supply()
    rid = leak(svc)
    svc.w2.ingest(PIPE, {"turbidity_ntu": 8})
    before = public(svc)
    svc.db.conn.close()
    svc = WaterService(db_path=path, mode="mock")
    assert public(svc) == before
    svc.partners.policy["E5.available_kw"] = 2
    svc.w4.complete_repair(rid)
    assert svc.w4._mr(rid)["status"] == "completed"
    assert public(svc)["service_state"] == "advisory"
    svc.db.conn.close()
    svc = WaterService(db_path=path, mode="mock")
    restore_quality(svc)
    assert public(svc)["service_state"] == "interrupted"
    assert public(svc)["restoration_eta"] is None
    svc.db.conn.close()


@pytest.mark.parametrize("name, expected", [("success", "normal"), ("unavailable", "reduced")])
def test_management_zone_status(client, svc, name, expected):
    run_case(client, name)
    assert public(svc)["service_state"] == expected
    assert public(svc)["restoration_eta"] is None


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("variant", ["positive", "negative"])
def test_scenario_public_and_map_agree(client, scenario, variant):
    result = client.post(f"/api/scenarios/{scenario}/run", params={"variant": variant})
    assert result.json()["passed"]
    zones = {z["zone_id"]: z for z in client.get("/api/state").json()["zones"]}
    for notice in client.get("/api/citizen/status").json()["zones"]:
        zone = zones[notice["zone_id"]]
        assert all(zone[k] == v for k, v in notice.items())
        if zone["service_state"] == "normal":
            assert zone["restoration_eta"] is None and zone["quality_state"] != "unsafe"
