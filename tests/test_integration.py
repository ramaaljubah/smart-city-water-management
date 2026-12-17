"""Shared adapter rules: TASK lifecycle, EVENT publish/consume, and rejection of
invalid, missing, duplicate, unauthorised and stale messages (via the HTTP webhook)."""
import json
from datetime import timedelta

import httpx
import pytest

from tests.conftest import API_KEY, envelope
from water_app.clock import clock

H = {"X-API-Key": API_KEY}


def hydrant_req(svc, **extra):
    return envelope(svc, source="C3", key="water.hydrant.assess",
                    payload={"incident_point": {"lat": 31.53, "lon": 35.1}, "radius_m": 200}, **extra)


def reply_for(svc, task_id):
    return svc.db.all("SELECT * FROM messages WHERE task_id=? AND direction='out' ORDER BY seq", (task_id,))


# ------------------------------------------------------------------ TASK lifecycle (Water as provider)
def test_task_success_lifecycle_request_ack_result(client, svc):
    req = hydrant_req(svc)
    r = client.post("/v1/events", json=req, headers=H)
    assert r.status_code == 202 and r.json()["accepted"] is True
    out = reply_for(svc, req["task_id"])
    assert [m["message_type"] for m in out] == ["task_ack", "task_status"]
    assert out[0]["status"] == "accepted" and out[1]["status"] == "completed"
    res = out[1]["envelope"]
    assert res["correlation_id"] == req["correlation_id"] and res["relationship_id"] == "R20"
    assert res["source_agent_id"] == "water.pressure-flow" and res["target_module"] == "emergency"


def test_task_failed_lifecycle_rejected_ack_without_result(client, svc):
    req = envelope(svc, source="B2", key="water.report.review",
                   payload={"report_id": "R1", "source_ref": "FIX-MAP-01", "category": "drainage",
                            "observed_at": clock.iso(), "zone_id": "ZONE-DEMO-01"})
    assert client.post("/v1/events", json=req, headers=H).status_code == 202
    out = reply_for(svc, req["task_id"])
    assert len(out) == 1 and out[0]["status"] == "rejected"
    assert out[0]["envelope"]["payload"]["reason_code"] == "INVALID_INPUT"


# ------------------------------------------------------------------ rejections
def test_missing_api_key_is_401(client, svc):
    assert client.post("/v1/events", json=hydrant_req(svc)).status_code == 401


def test_invalid_envelope_is_400(client, svc):
    bad = hydrant_req(svc)
    del bad["message_id"]
    r = client.post("/v1/events", json=bad, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "INVALID_INPUT"


def test_missing_payload_field_is_422_and_rejected_ack(client, svc):
    req = hydrant_req(svc)
    del req["payload"]["radius_m"]
    r = client.post("/v1/events", json=req, headers=H)
    assert r.status_code == 422 and "radius_m" in r.json()["detail"]
    out = reply_for(svc, req["task_id"])
    assert out and out[0]["status"] == "rejected" and out[0]["envelope"]["payload"]["reason_code"] == "INVALID_INPUT"


def test_wrong_data_type_is_422(client, svc):
    req = hydrant_req(svc)
    req["payload"]["radius_m"] = "two hundred"
    assert client.post("/v1/events", json=req, headers=H).status_code == 422


def test_duplicate_message_is_409_and_not_reprocessed(client, svc):
    req = hydrant_req(svc)
    assert client.post("/v1/events", json=req, headers=H).status_code == 202
    r = client.post("/v1/events", json=req, headers=H)
    assert r.status_code == 409 and r.json()["error"] == "DUPLICATE"
    assert len(reply_for(svc, req["task_id"])) == 2


def test_reused_task_id_is_rejected(client, svc):
    req = hydrant_req(svc)
    client.post("/v1/events", json=req, headers=H)
    again = hydrant_req(svc, task_id=req["task_id"])
    assert client.post("/v1/events", json=again, headers=H).status_code == 409


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(source_agent_id="energy.energy-monitoring", source_module="energy"),  # wrong sender
    lambda e: e.update(relationship_id="R21"),                                             # wrong R ID
    lambda e: e.update(source_agent_id="emergency.crisis-coordination", source_module="waste"),  # module mismatch
    lambda e: e.update(source_agent_id="water.citizen-support", source_module="water"),   # spoofed water agent
    lambda e: e.update(target_module="energy"),                                            # not addressed to water
])
def test_unauthorised_direction_is_403(client, svc, mutate):
    req = hydrant_req(svc)
    mutate(req)
    assert client.post("/v1/events", json=req, headers=H).status_code == 403
    assert reply_for(svc, req["task_id"]) == []


def test_outbound_only_contract_cannot_be_injected(client, svc):
    ev = envelope(svc, source="A4", key="water.irrigation.availability", message_type="event", relationship_id="R22",
                  payload={"zone_id": "ZONE-DEMO-01", "available_m3": 999, "window_start": clock.iso(),
                           "window_end": clock.iso(clock.now() + timedelta(minutes=5)), "quality_state": "safe",
                           "observed_at": clock.iso(), "valid_until": clock.iso(clock.now() + timedelta(minutes=5))})
    assert client.post("/v1/events", json=ev, headers=H).status_code == 403


def test_disabled_link_is_refused(client, svc, monkeypatch):
    from water_app.config import settings
    monkeypatch.setattr(settings, "enabled_links", ["R03", "R22"])
    assert client.post("/v1/events", json=hydrant_req(svc), headers=H).status_code == 403


def test_stale_event_is_rejected(client, svc):
    obs = clock.now() - timedelta(minutes=30)
    ev = envelope(svc, source="E1", key="energy.supply.status", message_type="event", payload={
        "facility_id": "FAC-DEMO-03", "supply_state": "available", "backup_state": "unavailable", "available_kw": 15,
        "observed_at": clock.iso(obs), "valid_until": clock.iso(obs + timedelta(minutes=10)), "source_ref": "FIX-POWER-03"})
    r = client.post("/v1/events", json=ev, headers=H)
    assert r.status_code == 422 and r.json()["error"] == "STALE_DATA"
    assert svc.db.scalar("SELECT COUNT(*) FROM energy_status") == 0


# ------------------------------------------------------------------ TASK lifecycle (Water as requester)
def test_requester_lifecycle_and_unknown_task_response(client, svc):
    svc.partners.e1_publish_supply()
    svc.w3.request_pump_capacity(12, "22222222-2222-4222-8222-222222222222")
    t = svc.db.one("SELECT * FROM tasks WHERE task_type='energy.capacity.assess'")
    assert t["state"] == "completed" and t["ack"]["status"] == "accepted"
    # an ACK for a task water never sent is refused
    fake = envelope(svc, source="E5", key="energy.capacity.assess", payload={}, message_type="task_ack",
                    task_id="33333333-3333-4333-8333-333333333333", status="accepted", relationship_id="R14")
    fake["payload"] = {"task_type": "energy.capacity.assess"}
    assert client.post("/v1/events", json=fake, headers=H).status_code == 403


def test_result_before_ack_is_conflict(svc):
    from water_app.integration.transports import MockTransport

    class Silent(MockTransport):
        def deliver(self, env):
            return {"http_status": 202}
    svc.adapter.transport = Silent(svc.adapter, svc.partners)
    svc.partners.e1_publish_supply()
    env = svc.w3.request_pump_capacity(12, "44444444-4444-4444-8444-444444444444")
    result = svc.adapter.envelope(message_type="task_status", source="E5", target_module="water",
                                  payload={"task_type": "energy.capacity.assess", "capacity_state": "available",
                                           "available_kw": 15, "valid_until": clock.iso(clock.now() + timedelta(minutes=5)),
                                           "source_ref": "FIX-POWER-03"},
                                  correlation_id=env["correlation_id"], relationship_id="R14", task_id=env["task_id"],
                                  status="completed")
    assert svc.adapter.receive(result)["http_status"] == 409


def test_stale_task_result_leads_to_hold(svc):
    from water_app.integration.transports import MockTransport

    class Silent(MockTransport):
        def deliver(self, env):
            return {"http_status": 202}
    svc.partners.e1_publish_supply()
    svc.adapter.transport = Silent(svc.adapter, svc.partners)
    env = svc.w3.request_pump_capacity(12, "55555555-5555-4555-8555-555555555555")
    mk = lambda mt, st, payload: svc.adapter.envelope(message_type=mt, source="E5", target_module="water", payload=payload,
                                                     correlation_id=env["correlation_id"], relationship_id="R14",
                                                     task_id=env["task_id"], status=st)
    assert svc.adapter.receive(mk("task_ack", "accepted", {"task_type": "energy.capacity.assess"}))["http_status"] == 202
    stale = mk("task_status", "completed", {"task_type": "energy.capacity.assess", "capacity_state": "available",
                                            "available_kw": 15, "valid_until": clock.iso(clock.now() - timedelta(seconds=1)),
                                            "source_ref": "FIX-POWER-03"})
    svc.adapter.receive(stale)
    t = svc.db.one("SELECT * FROM tasks WHERE task_id=?", (env["task_id"],))
    assert t["state"] == "stale_result" and t["reason_code"] == "STALE_DATA"
    last = svc.db.all("SELECT * FROM decisions WHERE agent_id='water.distribution-load' ORDER BY seq")[-1]
    assert last["decision"] == "HOLD"


def test_task_timeout(svc):
    from water_app.integration.transports import MockTransport

    class Silent(MockTransport):
        def deliver(self, env):
            return {"http_status": 202}
    svc.adapter.transport = Silent(svc.adapter, svc.partners)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    clock.advance(minutes=5)
    timed_out = svc.adapter.sweep_timeouts()
    assert {t["task_type"] for t in timed_out} >= {"transportation.road.closure.request"}
    assert svc.w4.requests()[0]["status"] == "closure_timeout"


# ------------------------------------------------------------------ EVENT publish / consume
def test_event_publish_and_consume(svc):
    svc.w3.publish_irrigation_availability("ZONE-DEMO-02")
    assert svc.db.scalar("SELECT outcome FROM partner_inbox WHERE partner='A4'") == "consumed"
    svc.partners.e1_publish_supply()
    assert svc.w3.energy_state("FAC-DEMO-03")[0] == "valid"


def test_outgoing_invalid_payload_is_blocked(svc):
    from water_app.integration.adapter import Rejection
    with pytest.raises(Rejection):
        svc.adapter.publish_event(source="W2", key="water.quality.alert", payload={"zone_id": "ZONE-DEMO-01"},
                                  correlation_id="66666666-6666-4666-8666-666666666666")
    with pytest.raises(Rejection):  # W3 is not an authorised publisher of quality alerts
        svc.adapter.publish_event(source="W3", key="water.quality.alert", payload={},
                                  correlation_id="66666666-6666-4666-8666-666666666666")


# ------------------------------------------------------------------ Hub transport (fake hub)
@pytest.mark.parametrize("legacy", [False, True], ids=["v3-cursor", "legacy-numeric-cursor"])
def test_hub_transport_posts_with_api_key_and_polls(monkeypatch, legacy):
    from water_app.config import settings
    from water_app.service import WaterService
    posted, inbox, cursors = [], [], []

    def handler(request: httpx.Request):
        assert request.headers["X-API-Key"] == "secret"
        if request.method == "POST":
            posted.append((request.url.path, request.read()))
            return httpx.Response(202, json={"accepted": True, "message_id": json.loads(request.content)["message_id"]})
        cursors.append(request.url.params["since"])
        if legacy:
            events = [{"seq": i, "envelope": msg} for i, msg in enumerate(inbox, start=1)]
            return httpx.Response(200, json={"events": events, "next": 1})
        return httpx.Response(200, json={"items": inbox, "next_cursor": "water:batch-01"})

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"X-API-Key": "secret"})
    monkeypatch.setattr(settings, "hub_url", "http://hub.test")
    svc = WaterService(db_path=":memory:", mode="hub", hub_client=client)
    svc.w3.publish_irrigation_availability("ZONE-DEMO-01")
    assert posted and posted[-1][0] == "/v1/events"
    req = envelope(svc, source="C3", key="water.hydrant.assess",
                   payload={"incident_point": {"lat": 31.53, "lon": 35.1}, "radius_m": 200})
    inbox.append(req)
    assert svc.transport.poll_once() == 1
    inbox.clear()
    assert svc.transport.poll_once() == 0
    assert cursors == ["0", "1" if legacy else "water:batch-01"]
    paths = [p for p, _ in posted]
    assert paths.count("/v1/events") >= 3   # availability + ack + result
    assert svc.health()["integration_mode"] == "hub"
