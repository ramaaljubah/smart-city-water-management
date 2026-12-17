"""Contract conformance: our validators accept every V3.0 reference example and reject malformed data."""
import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import pytest

from water_app import contracts as K

ROOT = Path(__file__).resolve().parents[1]
REF = json.loads((ROOT / "docs/examples/reference_examples_v3.json").read_text(encoding="utf-8"))["examples"]
ENVELOPES = [e for e in REF if e["envelope"] and "schema_version" in e["envelope"]]


def test_five_exact_agent_ids():
    assert K.WATER_AGENTS == {"W1": "water.pressure-flow", "W2": "water.water-quality", "W3": "water.distribution-load",
                              "W4": "water.maintenance-dispatch", "W5": "water.citizen-support"}


def test_links_cover_all_assigned_contracts():
    keys = {(lk.relationship_id, lk.key, lk.sender, lk.receiver) for lk in K.LINKS}
    expected = {
        ("R03", "transportation.road.closure.request", "W4", "T2"), ("R03", "transportation.route.plan", "W4", "T5"),
        ("R03", "transportation.road.closed", "T2", "W4"), ("R03", "transportation.road.reopened", "T2", "W4"),
        ("R03", "transportation.road.reopen.request", "W4", "T2"), ("R22", "water.irrigation.availability", "W3", "A4"),
        ("R22", "water.irrigation.assess", "A4", "W3"), ("R14", "energy.supply.status", "E1", "W3"),
        ("R14", "energy.capacity.assess", "W3", "E5"), ("R19", "water.consumption.summary", "W3", "ED1"),
        ("R20", "water.incident.verified", "W1", "C1"), ("R20", "water.incident.verified", "W2", "C1"),
        ("R20", "water.quality.alert", "W2", "C1"), ("R20", "water.hydrant.assess", "C3", "W1"),
        ("R21", "water.report.review", "B2", "W5"), ("", "water.leak.detected", "W1", "platform")}
    assert keys == expected
    assert not any(lk.receiver.startswith("H") or lk.sender.startswith("H") for lk in K.LINKS), "no direct R09"


@pytest.mark.parametrize("ex", ENVELOPES, ids=lambda e: f"{e['scenario_id']}-{e['stage']}-{e['key'] or 'local'}")
def test_reference_examples_validate(ex):
    env = ex["envelope"]
    assert K.validate_envelope(env) == []
    assert K.authorized_direction(env)
    key = K.message_key(env)
    if env["message_type"] == "event":
        assert K.validate_payload(key, env["payload"]) == []
    elif env["message_type"] == "task_request":
        assert K.validate_payload(key, {k: v for k, v in env["payload"].items() if k != "task_type"}) == []
    elif env["message_type"] == "task_status":
        assert K.validate_payload(key, env["payload"], "result_required", "result_optional") == []


def test_missing_required_field_detected():
    errs = K.validate_payload("water.hydrant.assess", {"incident_point": {"lat": 31.5, "lon": 35.1}})
    assert errs == ["missing required field 'radius_m'"]


@pytest.mark.parametrize("payload,needle", [
    ({"incident_point": {"lat": "x", "lon": 35.1}, "radius_m": 10}, "Point"),
    ({"incident_point": {"lat": 31.5, "lon": 35.1}, "radius_m": "200"}, "number"),
])
def test_wrong_types_detected(payload, needle):
    assert any(needle in e for e in K.validate_payload("water.hydrant.assess", payload))


def test_time_requires_offset():
    p = {"zone_id": "Z", "required_m3": 1, "window_start": "2026-12-05T10:00:00", "window_end": "2026-12-05T11:00:00+02:00"}
    assert any("UTC offset" in e for e in K.validate_payload("water.irrigation.assess", p))


def test_num_or_null_accepts_null():
    p = {"zone_id": "Z", "available_m3": None, "window_start": "2026-12-05T10:00:00+02:00",
         "window_end": "2026-12-05T11:00:00+02:00", "quality_state": "unsafe",
         "observed_at": "2026-12-05T10:00:00+02:00", "valid_until": "2026-12-05T10:10:00+02:00"}
    assert K.validate_payload("water.irrigation.availability", p) == []


def test_envelope_rules():
    env = dict(ENVELOPES[0]["envelope"])
    env["simulated"] = False
    assert "simulated must be true (synthetic data only)" in K.validate_envelope(env)
    env = dict(ENVELOPES[0]["envelope"])
    env["schema_version"] = "2.0"
    assert any("schema_version" in e for e in K.validate_envelope(env))
    env = dict(ENVELOPES[0]["envelope"])
    del env["correlation_id"]
    assert "missing envelope field 'correlation_id'" in K.validate_envelope(env)


def test_pii_detection():
    assert K.contains_pii("call me 0599123456")
    assert K.contains_pii("mail a@b.com")
    assert not K.contains_pii("water leaking near the school gate")


def reference(key, kind="event"):
    return deepcopy(next(e["envelope"] for e in ENVELOPES
                         if e["key"] == key and e["envelope"]["message_type"] == kind))


@pytest.mark.parametrize(("field", "value"), [
    ("message_id", "d9428888-122b-11e1-b85c-61cd3cbb3210"),
    ("timestamp", "2026-12-05 10:42:00+02:00"),
    ("timestamp", "2026-12-05T10:42:00+03:80"),
    ("timestamp", "2026-12-05T10:42:00"),
    ("simulated", 1),
    ("incident_id", "INC-20260230-0001"),
    ("scenario_id", "water-road-01"),
    ("relationship_id", "R03"),
    ("location", {"lat": 31.53, "lon": 35.1, "altitude": 1}),
    ("status", "completed"),
    ("task_id", "868598a5-eb6e-4e21-893b-237f659463c8"),
    ("target_agent_id", "transportation.road-status"),
])
def test_platform_event_rejects_invalid_envelope_fields(field, value):
    env = reference("water.leak.detected")
    env[field] = value
    assert K.validate_envelope(env)


def test_incident_alert_requires_location_and_incident_id():
    env = reference("water.leak.detected")
    del env["location"], env["incident_id"]
    assert len(K.validate_envelope(env)) == 2


@pytest.mark.parametrize(("key", "field", "value"), [
    ("energy.supply.status", "backup_state", "offline"),
    ("energy.supply.status", "asset_id", None),
    ("energy.supply.status", "available_kw", float("inf")),
    ("energy.supply.status", "available_kw", -1),
    ("water.irrigation.availability", "window_end", "2026-12-05T07:59:59Z"),
    ("water.consumption.summary", "volume_l", 8),
    ("water.consumption.summary", "dataset_id", " "),
    ("water.consumption.summary", "data_kind", "historic"),
    ("water.quality.alert", "unit", "mg/L"),
    ("water.incident.verified", "severity", "high"),
    ("water.leak.detected", "flow_lps", True),
    ("transportation.road.closed", "road_state_version", -1),
])
def test_catalog_rejects_extra_invalid_or_misordered_values(key, field, value):
    payload = reference(key)["payload"]
    payload[field] = value
    assert K.validate_payload(key, payload)


@pytest.mark.parametrize("coordinates", [
    [[30, 120], [31, 110]],
    [[181, 35], [36, 31]],
    [[35, 31, 100], [36, 31, 100]],
    [[35, float("nan")], [36, 31]],
    [[35, 31]],
])
def test_route_geometry_rejects_invalid_wgs84_positions(coordinates):
    payload = reference("transportation.route.plan", "task_status")["payload"]
    payload["geometry"]["coordinates"] = coordinates
    assert K.validate_payload("transportation.route.plan", payload, "result_required", "result_optional")


def test_stops_and_nested_hydrant_values_are_checked():
    request = reference("transportation.route.plan", "task_request")["payload"]
    request.pop("task_type")
    request["mode"] = "collection"
    assert K.validate_payload("transportation.route.plan", request)
    request.update(stops=[{"stop_id": "STOP-1", "lat": -40, "lon": 150}], vehicle_capacity_kg=15)
    assert K.validate_payload("transportation.route.plan", request) == []
    done = reference("water.hydrant.assess", "task_status")["payload"]
    done["hydrants"][0]["pressure_kpa"] = -1
    assert K.validate_payload("water.hydrant.assess", done, "result_required", "result_optional")


def test_water_schema_documents_match_generator(tmp_path):
    from scripts.generate_docs import write_schemas
    assert write_schemas(tmp_path) == 16
    for schema_file in tmp_path.glob("*.schema.json"):
        actual = json.loads(schema_file.read_text(encoding="utf-8"))
        committed = json.loads((ROOT / "docs/schemas" / schema_file.name).read_text(encoding="utf-8"))
        assert actual == committed


def test_malformed_inbound_keeps_domain_and_task_state(svc, client):
    from tests.conftest import API_KEY, envelope
    from water_app.clock import clock
    supply = envelope(svc, source="E1", key="energy.supply.status", message_type="event", payload={
        "facility_id": "FAC-DEMO-03", "supply_state": "available", "backup_state": "unknown", "available_kw": 15,
        "observed_at": clock.iso(), "valid_until": clock.iso(clock.now() + timedelta(minutes=15)),
        "source_ref": "FIX-POWER-03",
    })
    headers = {"X-API-Key": API_KEY}
    assert client.post("/v1/events", json={**supply, "relationship_id": "R09"}, headers=headers).status_code == 403
    future = {**supply, "payload": {**supply["payload"], "observed_at": clock.iso(clock.now() + timedelta(minutes=6))}}
    assert client.post("/v1/events", json=future, headers=headers).status_code == 422
    raw = json.dumps({**supply, "payload": {**supply["payload"], "available_kw": float("nan")}})
    assert client.post("/v1/events", content=raw, headers=headers).status_code == 422
    assert client.get("/api/messages").status_code == 200
    assert not svc.db.scalar("SELECT COUNT(*) FROM energy_status")
    assert not svc.db.scalar("SELECT COUNT(*) FROM tasks")
    assert not svc.db.scalar("SELECT COUNT(*) FROM messages WHERE direction='out' AND msg_key!='startup'")
    assert client.post("/v1/events", json=supply, headers=headers).status_code == 202


def test_unknown_geographic_segment_and_missing_location_are_rejected(svc, client):
    from tests.conftest import API_KEY, envelope
    from water_app.clock import clock
    incoming = envelope(svc, source="T2", key="transportation.road.closed", message_type="event",
                        payload={"segment_id": "SEG-NOT-IN-FIXTURES", "approval_ref": "APR-TEST",
                                 "effective_from": clock.iso(), "road_state_version": 5,
                                 "effective_until": clock.iso(clock.now() + timedelta(minutes=5))})
    headers = {"X-API-Key": API_KEY}
    assert client.post("/v1/events", json=incoming, headers=headers).status_code == 400
    incoming["location"] = {"lat": 31.53, "lon": 35.1}
    assert client.post("/v1/events", json=incoming, headers=headers).status_code == 422
    assert svc.world.segment("SEG-DEMO-01")["state"] == "open"
