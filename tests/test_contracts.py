"""Contract conformance: our validators accept every V3.0 reference example and reject malformed data."""
import json
from pathlib import Path

import pytest

from water_app import contracts as K

REF = json.loads((Path(__file__).resolve().parent.parent / "docs/examples/reference_examples_v3.json").read_text())["examples"]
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
