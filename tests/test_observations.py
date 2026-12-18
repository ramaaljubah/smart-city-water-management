"""Sensor identity, event time and continuing water-quality incidents."""
import json
from datetime import timedelta, timezone

import httpx
import pytest

from tests.test_hub import fake_hub
from water_app.clock import clock
from water_app.config import settings
from water_app.integration.adapter import Rejection
from water_app.service import WaterService

PIPE, ZONE = "PIPE-DEMO-01", "ZONE-DEMO-01"
TURB = "turbidity_ntu"


def events(svc, key="water.quality.alert"):
    return [r["envelope"] for r in svc.db.all(
        "SELECT envelope FROM messages WHERE direction='out' AND msg_key=? ORDER BY seq", (key,))]


def test_pressure_retry_same_instant_and_independent_identical_values(svc):
    clock.freeze()
    stamp = clock.now()
    assert svc.w1.ingest(PIPE, 190, 19, stamp.isoformat())["status"] == "suspected"
    retry = stamp.astimezone(timezone.utc).isoformat()
    assert svc.w1.ingest(PIPE, 190, 19, retry)["status"] == "duplicate"
    assert not svc.w4.requests()
    clock.advance(seconds=1)
    assert svc.w1.ingest(PIPE, 190, 19, clock.iso())["status"] == "leak_verified"
    assert len(svc.w4.requests()) == 1


def test_distinct_observation_ids_at_same_time(svc):
    clock.freeze()
    svc.w1.ingest(PIPE, 190, 19, clock.iso(), "first")
    assert svc.w1.ingest(PIPE, 190, 19, clock.iso(), "second")["status"] == "leak_verified"


@pytest.mark.parametrize("path, body, change", [
    ("pressure-flow", {"pressure_kpa": 190, "flow_lps": 19}, {"pressure_kpa": 170}),
    ("quality", {"values": {"ph": 4}}, {"values": {"ph": 7}}),
])
def test_conflict_keeps_first_evidence(client, svc, path, body, change):
    payload = {"asset_id": PIPE, "observation_id": "sample-1", **body}
    url = "/api/sensors/" + path
    assert client.post(url, json=payload).status_code == 200
    count = svc.db.scalar("SELECT count(*) FROM readings")
    assert client.post(url, json={**payload, **change}).status_code == 409
    assert client.post(url, json=payload).json()["status"] == "duplicate"
    assert svc.db.scalar("SELECT count(*) FROM readings") == count
    assert not svc.w4.requests()
    if path == "quality":
        assert svc.world.zone(ZONE)["quality_state"] == "unsafe"


def test_duplicate_after_restart(tmp_path):
    path = str(tmp_path / "observations.db")
    svc = WaterService(db_path=path, mode="mock")
    stamp = clock.iso()
    svc.w1.ingest(PIPE, 190, 19, stamp)
    svc.w2.ingest(PIPE, {TURB: 8}, observation_id="unsafe")
    svc.w2.ingest(PIPE, {TURB: 0.5}, observation_id="normal")
    svc.db.conn.close()
    clock.advance(seconds=1)
    svc = WaterService(db_path=path, mode="mock")
    assert svc.w1.ingest(PIPE, 190, 19, stamp)["status"] == "duplicate"
    assert svc.w2.ingest(PIPE, {TURB: 0.5}, observation_id="normal")["status"] == "duplicate"
    assert len(events(svc)) == 1 and not svc.w4.requests()
    assert svc.world.zone(ZONE)["quality_state"] == "unsafe"
    svc.db.conn.close()
    clock.reset()


def test_delayed_pressure_cannot_replace_current_or_trigger_leak(svc):
    clock.freeze()
    clock.advance(seconds=10)
    svc.w1.ingest(PIPE, 190, 19, clock.iso())
    before = svc.world.latest_reading("pressure_flow", PIPE)
    for pressure, flow, age in [(180, 21, 3), (420, 12, 1)]:
        svc.w1.ingest(PIPE, pressure, flow, clock.iso(clock.now() - timedelta(seconds=age)))
    assert svc.world.latest_reading("pressure_flow", PIPE) == before
    assert svc.db.scalar("SELECT count(*) FROM readings WHERE asset_id=? AND kind='pressure_flow'", (PIPE,)) == 4
    assert not svc.w4.requests()
    assert svc.world.pipe(PIPE)["status"] == "suspected"


@pytest.mark.parametrize("offset", [-settings.freshness_seconds - 1, 20])
def test_invalid_time_never_supplies_verification(svc, offset):
    clock.freeze()
    stamp = clock.iso(clock.now() + timedelta(seconds=offset))
    assert svc.w1.ingest(PIPE, 180, 20, stamp)["status"] == "stale_reading"
    assert svc.w2.ingest(PIPE, {"ph": 4}, stamp)["status"] == "stale_reading"
    clock.advance(seconds=21)
    assert svc.w1.ingest(PIPE, 180, 20, clock.iso())["status"] == "suspected"
    assert not svc.world.open_incident("quality")
    assert svc.world.quality_values(svc.world.quality_samples(PIPE))["ph"] == 7.4


def test_quality_recovery_needs_two_distinct_observations(svc):
    clock.freeze()
    svc.w2.ingest(PIPE, {TURB: 8}, clock.iso())
    clock.advance(seconds=1)
    stamp = clock.iso()
    svc.w2.ingest(PIPE, {TURB: 0.4}, stamp)
    assert svc.w2.ingest(PIPE, {TURB: 0.4}, stamp)["status"] == "duplicate"
    svc.w2.ingest(PIPE, {TURB: 0.4, "ph": 7.2}, stamp)
    assert svc.world.open_incident("quality")
    clock.advance(seconds=1)
    assert svc.w2.ingest(PIPE, {TURB: 0.4}, clock.iso())["status"] == "restored"


def test_historical_quality_fields_never_escalate_or_restore(svc):
    clock.freeze()
    clock.advance(seconds=8)
    svc.w2.ingest(PIPE, {TURB: 8}, clock.iso())
    earlier = clock.iso(clock.now() - timedelta(seconds=2))
    svc.w2.ingest(PIPE, {TURB: 15, "ph": 7.1}, earlier)
    assert svc.world.quality_values(svc.world.quality_samples(PIPE))["ph"] == 7.1
    assert svc.world.open_incident("quality")["severity"] == "major"
    clock.advance(seconds=5)
    svc.w2.ingest(PIPE, {TURB: 0.5}, clock.iso())
    svc.w2.ingest(PIPE, {TURB: 0.4}, clock.iso(clock.now() - timedelta(seconds=1)))
    svc.w2.ingest(PIPE, {"ph": 7.4})
    assert svc.world.open_incident("quality") and len(events(svc)) == 1


def test_escalate_new_parameter_then_increased_severity_once(svc):
    initial = svc.w2.ingest(PIPE, {TURB: 8})
    new = svc.w2.ingest(PIPE, {"ph": 9.5})
    higher = svc.w2.ingest(PIPE, {TURB: 12})
    assert new["status"] == higher["status"] == "escalated"
    assert initial["incident_id"] == new["incident_id"] == higher["incident_id"]
    incident = svc.world.open_incident("quality")
    assert incident["severity"] == "critical"
    assert incident["detail"]["findings"] == {TURB: "critical", "ph": "major"}
    assert svc.db.scalar("SELECT count(*) FROM incidents") == 1
    notices = svc.w5.public_status()["notices"]
    assert any("escalation" in n["message"] for n in notices)
    assert svc.w2.ingest(PIPE, {TURB: 12, "ph": 9.5})["status"] == "already_alerted"
    assert svc.w5.public_status()["notices"] == notices
    assert [e["payload"]["parameter"] for e in events(svc)] == ["turbidity", "ph", "turbidity"]
    assert len(events(svc, "water.incident.verified")) == 3
    assert len(events(svc, "water.irrigation.availability")) == 3
    assert all(e["correlation_id"] == initial["correlation_id"] for e in events(svc))


def test_partial_recovery_and_overlapping_leak(svc):
    svc.w1.ingest(PIPE, 200, 18)
    svc.w1.ingest(PIPE, 195, 19)
    svc.w2.ingest(PIPE, {TURB: 8})
    svc.w2.ingest(PIPE, {"ph": 4})
    for i in range(2):
        svc.w2.ingest(PIPE, {TURB: 0.5}, observation_id=f"t-{i}")
    assert svc.world.zone(ZONE)["service_state"] == "advisory"
    svc.w2.ingest(PIPE, {"ph": 7}, observation_id="p-1")
    assert svc.world.zone(ZONE)["quality_state"] == "unsafe"
    assert svc.w2.ingest(PIPE, {"ph": 7}, observation_id="p-2")["status"] == "restored"
    assert svc.world.open_incident("leak") and svc.world.zone(ZONE)["service_state"] != "normal"


def test_pending_hub_escalation_survives_restart(fake_hub, tmp_path):
    hub, start = fake_hub
    path = tmp_path / "pending.db"
    svc = start(path)
    hub.incident_status = 503
    for key, values in [("a", {TURB: 8}), ("b", {"ph": 4})]:
        with pytest.raises(Rejection):
            svc.w2.ingest(PIPE, values, observation_id=key)
    assert svc.world.zone(ZONE)["quality_state"] == "unsafe"
    svc.db.conn.close()
    hub.incident_status = 201
    clock.advance(seconds=2)
    svc = start(path)
    requests = [b for route, b in hub.posts if route == "/v1/incidents"]
    assert len(requests) == 2 and requests[0] == requests[1]
    assert svc.world.open_incident("quality")["severity"] == "critical"
    assert svc.w2.ingest(PIPE, {"ph": 4}, observation_id="b")["status"] == "duplicate"
    assert len(events(svc)) == 2 and not svc.adapter.work.unresolved()
    svc.db.conn.close()
    clock.reset()


def test_hub_escalation_delivery_retry_has_stable_identity(fake_hub, monkeypatch, tmp_path):
    hub, start = fake_hub
    path = tmp_path / "retry.db"
    original, attempts = hub.request, []

    def fail_first(req):
        if req.url.path == "/v1/events" and req.method == "POST":
            env = json.loads(req.content)
            if env.get("event_type") == "water.quality.alert" and env["payload"]["severity"] == "critical":
                attempts.append(env)
                if len(attempts) == 1:
                    return httpx.Response(503)
        return original(req)

    monkeypatch.setattr(hub, "request", fail_first)
    svc = start(path)
    first = svc.w2.ingest(PIPE, {TURB: 8})
    svc.w2.ingest(PIPE, {TURB: 12}, observation_id="critical")
    svc.transport.poll_once()
    assert len(attempts) == 1
    svc.db.conn.close()
    clock.advance(seconds=2)
    svc = start(path)
    svc.transport.poll_once()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0]["incident_id"] == first["incident_id"]
    assert attempts[0]["correlation_id"] == first["correlation_id"]
    assert "observation_id" not in attempts[0]["payload"]
    assert len(events(svc)) == 2
    svc.db.conn.close()
    clock.reset()
