"""R20 assessments using dedicated synthetic Water readings."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import API_KEY, envelope
from water_app.clock import clock, parse_time
from water_app.config import settings
from water_app.main import create_app
from water_app.service import WaterService
from water_app.world import haversine_m

POINT = {"lat": 31.53, "lon": 35.10}
HYDRANT = "HYD-DEMO-01"
SOURCE = "FIX-HYDRANT-01"
HEADERS = {"X-API-Key": API_KEY}


def assess(client, svc, point=POINT, radius=200, **fields):
    req = envelope(svc, source="C3", key="water.hydrant.assess", payload={
        "incident_point": point, "radius_m": radius, **fields})
    response = client.post("/v1/events", json=req, headers=HEADERS)
    task = svc.db.one("SELECT * FROM tasks WHERE task_id=?", (req["task_id"],))
    return req, response, task


def test_shared_fixture_and_c3_lifecycle(client, svc):
    req, response, task = assess(client, svc)
    assert response.status_code == 202 and task["state"] == "completed"
    assert task["ack"]["status"] == "accepted"
    for reply in (task["ack"], task["result"]):
        assert reply["source_agent_id"] == "water.pressure-flow"
        assert reply["target_module"] == "emergency"
        for field in ("relationship_id", "task_id", "correlation_id"):
            assert reply[field] == req[field]
        assert reply["payload"]["task_type"] == "water.hydrant.assess"
    payload = task["result"]["payload"]
    assert payload["source_ref"] == SOURCE
    assert payload["hydrants"] == [{"hydrant_id": HYDRANT, "location": POINT, "pressure_kpa": 200,
                                   "observed_at": payload["observed_at"], "valid_until": payload["valid_until"]}]
    assert parse_time(payload["observed_at"]) <= clock.now() < parse_time(payload["valid_until"])
    assert svc.world.latest_reading("pressure_flow", "PIPE-DEMO-01")["values_json"]["pressure_kpa"] == 420
    assert len(svc.world.hydrants()) == len({h["hydrant_id"] for h in svc.world.hydrants()}) == 5


def test_unknown_id_cannot_create_reading_or_extend_c3_wire_contract(client, svc):
    response = client.post("/api/sensors/hydrant", json={"hydrant_id": "UNKNOWN", "pressure_kpa": 200})
    assert response.status_code == 400 and "unknown hydrant" in response.text
    assert svc.world.latest_reading("hydrant", "UNKNOWN") is None
    _, response, task = assess(client, svc, hydrant_id="UNKNOWN")
    assert response.status_code == 422 and task["state"] == "rejected"
    assert task["reason_code"] == "INVALID_INPUT" and task["result"] is None


def test_missing_hydrant_record_never_matches_orphaned_pressure(client, svc):
    svc.db.conn.execute("DELETE FROM hydrants WHERE hydrant_id=?", (HYDRANT,))
    assert svc.world.latest_reading("hydrant", HYDRANT) is not None
    _, response, task = assess(client, svc)
    assert response.status_code == 202
    assert task["result"]["payload"]["hydrants"] == []


@pytest.mark.parametrize("values", [{}, {"pressure_psi": 29}, {"pressure_kpa": 29, "unit": "psi"},
                                     {"pressure_kpa": -1}, {"pressure_kpa": "200"}])
def test_missing_or_invalid_pressure_is_never_used(client, svc, values):
    svc.world.add_reading("hydrant", HYDRANT, "ZONE-DEMO-01", values, source_ref=SOURCE)
    _, response, task = assess(client, svc)
    assert response.status_code == 202 and task["reason_code"] == "STALE_DATA"
    assert task["result"] is None
    hydrant = next(h for h in client.get("/api/state").json()["hydrants"] if h["hydrant_id"] == HYDRANT)
    assert hydrant["pressure_kpa"] is None and not hydrant["fresh"]


def test_sensor_intake_rejects_unrecognized_measurement_units(client, svc):
    before = svc.world.latest_reading("hydrant", HYDRANT)
    response = client.post("/api/sensors/hydrant",
                           json={"hydrant_id": HYDRANT, "pressure_kpa": 29, "unit": "psi"})
    assert response.status_code == 422
    assert svc.world.latest_reading("hydrant", HYDRANT) == before


def test_invalid_coordinates_in_request_and_dedicated_record(client, svc):
    _, response, task = assess(client, svc, point={"lat": 91, "lon": 35.1})
    assert response.status_code == 422 and task["reason_code"] == "INVALID_INPUT"
    svc.db.update("hydrants", "hydrant_id", HYDRANT, {"location": {"lat": 31.53, "lon": 181}})
    _, response, task = assess(client, svc)
    assert response.status_code == 202 and task["result"]["payload"]["hydrants"] == []


@pytest.mark.parametrize(("offset_s", "valid_s"), [
    (-1, 1),  # Expired exactly at the test clock.
    (-1, 0),
    (1, 600),  # Future observation.
])
def test_invalid_observation_windows_are_ineligible(client, svc, offset_s, valid_s):
    clock.freeze()
    svc.world.add_reading("hydrant", HYDRANT, "ZONE-DEMO-01", {"pressure_kpa": 200},
                          clock.now() + timedelta(seconds=offset_s), valid_seconds=valid_s, source_ref=SOURCE)
    _, _, task = assess(client, svc)
    assert task["reason_code"] == "STALE_DATA" and task["result"] is None


def test_stale_observation_is_rejected_even_when_its_validity_has_not_expired(client, svc):
    age = settings.freshness_seconds + 1
    svc.world.add_reading("hydrant", HYDRANT, "ZONE-DEMO-01", {"pressure_kpa": 200},
                          clock.now() - timedelta(seconds=age), valid_seconds=age + 60, source_ref=SOURCE)
    _, _, task = assess(client, svc)
    assert task["reason_code"] == "STALE_DATA" and task["result"] is None


def test_missing_hydrant_reading_does_not_substitute_pipe_readings(client, svc):
    svc.db.conn.execute("DELETE FROM readings WHERE kind='hydrant' AND asset_id=?", (HYDRANT,))
    svc.world.add_reading("pressure_flow", HYDRANT, "ZONE-DEMO-01", {"pressure_kpa": 420, "flow_lps": 12})
    _, _, task = assess(client, svc)
    assert task["reason_code"] == "STALE_DATA" and task["result"] is None


def test_radius_boundary_and_nearest_selection(client, svc):
    # Temporarily model a second eligible dedicated asset using the existing local synthetic record.
    other = next(h for h in svc.world.hydrants() if h["hydrant_id"] == "HYD-DEMO-02")
    svc.db.update("hydrants", "hydrant_id", other["hydrant_id"], {"dedicated": 1})
    svc.world.record_hydrant_pressure(other["hydrant_id"], 340)
    distance = haversine_m(POINT, other["location"])
    for radius, expected in [(0, [HYDRANT]), (distance - 1, [HYDRANT]),
                             (distance, [HYDRANT, other["hydrant_id"]]),
                             (6000, [HYDRANT, other["hydrant_id"]])]:
        _, _, task = assess(client, svc, radius=radius)
        assert [h["hydrant_id"] for h in task["result"]["payload"]["hydrants"]] == expected
    _, _, task = assess(client, svc, point={"lat": 31.50, "lon": 35.1}, radius=200)
    assert task["result"]["payload"]["hydrants"] == []
    _, response, task = assess(client, svc, radius=-1)
    assert response.status_code == 422 and task["reason_code"] == "INVALID_INPUT"


def test_fixture_persists_without_refresh_after_restart(tmp_path, svc):
    path = str(tmp_path / "hydrants.db")
    first = WaterService(db_path=path, mode="mock")
    before = first.world.latest_reading("hydrant", HYDRANT)
    first.db.conn.close()
    clock.advance(seconds=settings.freshness_seconds + 1)
    restarted = WaterService(db_path=path, mode="mock")
    try:
        assert restarted.world.latest_reading("hydrant", HYDRANT) == before
        _, _, task = assess(TestClient(create_app(restarted)), restarted)
        assert task["reason_code"] == "STALE_DATA" and task["result"] is None
    finally:
        restarted.db.conn.close()


def test_existing_fixture_migration_keeps_newer_record_and_timestamps(tmp_path, svc):
    path = str(tmp_path / "legacy-hydrants.db")
    original = WaterService(db_path=path, mode="mock")
    seed = original.world.latest_reading("hydrant", HYDRANT)
    original.db.update("readings", "id", seed["id"], {"values_json": {"pressure_kpa": 350}})
    original.db.update("hydrants", "hydrant_id", "HYD-DEMO-02", {"dedicated": 1})
    other = original.world.latest_reading("hydrant", "HYD-DEMO-02")
    original.db.update("readings", "id", other["id"], {"source_ref": SOURCE})
    newer = original.world.record_hydrant_pressure(HYDRANT, 231)
    original.db.conn.execute("PRAGMA user_version = 0")
    original.db.conn.close()
    migrated = WaterService(db_path=path, mode="mock")
    try:
        corrected = migrated.db.one("SELECT * FROM readings WHERE id=?", (seed["id"],))
        assert corrected == {**seed, "values_json": {"pressure_kpa": 200}}
        assert migrated.world.latest_reading("hydrant", HYDRANT) == newer
        assert migrated.world.latest_reading("hydrant", "HYD-DEMO-02")["source_ref"] != SOURCE
        _, _, task = assess(TestClient(create_app(migrated)), migrated)
        assert [h["pressure_kpa"] for h in task["result"]["payload"]["hydrants"]] == [231]
    finally:
        migrated.db.conn.close()
