"""Fault injection at the incident POST, handler and SQLite commit boundaries."""
import json
import sqlite3

import httpx
import pytest

from tests.test_hub import fake_hub
from water_app.clock import clock
from water_app.integration.adapter import Rejection
from water_app.service import WaterService

PIPE, ZONE = "PIPE-DEMO-01", "ZONE-DEMO-01"


def verify(svc):
    svc.w1.ingest(PIPE, 200, 18)
    return svc.w1.ingest(PIPE, 195, 19)


def counts(svc):
    return {name: svc.db.scalar(f"SELECT count(*) FROM {name}") for name in (
        "incidents", "maintenance_requests", "tasks", "service_notices", "messages", "agent_activity")}


def test_stored_post_lost_response_restart(fake_hub, tmp_path, monkeypatch):
    hub, start = fake_hub
    original, stored, attempts = hub.request, {}, []
    path = tmp_path / "lost.sqlite3"

    def lose_first(request):
        if request.url.path != "/v1/incidents":
            return original(request)
        body = json.loads(request.content)
        attempts.append(body)
        with sqlite3.connect(path) as reader:
            saved, = reader.execute("SELECT envelope FROM messages WHERE channel='incident'").fetchone()
            assert json.loads(saved) == body
        if body["message_id"] not in stored:
            stored[body["message_id"]] = hub.incident_body
            raise httpx.ReadTimeout("lost response", request=request)
        return httpx.Response(200, json=stored[body["message_id"]])

    monkeypatch.setattr(hub, "request", lose_first)
    svc = start(path)
    with pytest.raises(Rejection):
        verify(svc)
    assert svc.adapter.work.unresolved()[0]["message_status"] == "pending"
    assert not svc.db.scalar("SELECT count(*) FROM incidents")
    assert not svc.db.scalar("SELECT count(*) FROM tasks")
    svc.db.conn.close()
    clock.advance(seconds=2)
    svc = start(path)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(stored) == 1
    assert svc.world.open_incident("leak")["incident_id"] == hub.incident_body["incident_id"]
    assert svc.db.scalar("SELECT count(*) FROM messages WHERE channel='incident' AND accepted=1") == 1
    assert counts(svc)["tasks"] == 2 and counts(svc)["maintenance_requests"] == 1
    before = counts(svc)
    svc.adapter.work.execute(attempts[0]["message_id"])
    svc.adapter.work.resume()
    assert svc.w1.ingest(PIPE, 190, 18)["status"] == "already_verified"
    assert counts(svc) == before and not svc.adapter.work.unresolved()
    svc.db.conn.close()


@pytest.mark.parametrize("agent", ["W1", "W2"])
def test_unavailable_hub_preserves_local_hold_and_identity(fake_hub, agent):
    hub, start = fake_hub
    svc = start()
    hub.incident_status = 503
    submit = (lambda: verify(svc)) if agent == "W1" else (lambda: svc.w2.ingest(PIPE, {"ph": 4}))
    for _ in range(2):
        with pytest.raises(Rejection) as failure:
            submit()
        assert failure.value.http_status == 503
    assert len(hub.posts) == 1
    zone = svc.world.zone(ZONE)
    assert zone["service_state"] == ("interrupted" if agent == "W1" else "advisory")
    if agent == "W2":
        assert zone["quality_state"] == "unsafe"
    assert svc.w3.publish_irrigation_availability(ZONE)["payload"]["available_m3"] is None
    assert not svc.w4.requests() and not svc.db.scalar("SELECT count(*) FROM incidents")
    hub.incident_status = 201
    clock.advance(seconds=2)
    svc.transport.poll_once()
    posts = [body for route, body in hub.posts if route == "/v1/incidents"]
    assert len(posts) == 2 and posts[0] == posts[1]
    assert not svc.adapter.work.unresolved()
    assert svc.db.scalar("SELECT count(*) FROM incidents") == 1


def test_retries_are_bounded_and_operator_reuses_identity(fake_hub):
    hub, start = fake_hub
    svc = start()
    hub.incident_status = 503
    with pytest.raises(Rejection):
        verify(svc)
    for seconds in (2, 10, 30, 300):
        clock.advance(seconds=seconds)
        svc.transport.poll_once()
    row, = svc.adapter.work.unresolved()
    assert row["attempts"] == 4 and row["state"] == "failed" and row["next_attempt_at"] is None
    assert row["last_error"] and row["message_status"] == "failed"
    hub.incident_status = 201
    svc.adapter.work.retry_failed(row["message_id"])
    posts = [body for route, body in hub.posts if route == "/v1/incidents"]
    assert len(posts) == 5 and all(body == posts[0] for body in posts)
    assert not svc.adapter.work.unresolved()


@pytest.mark.parametrize("receiver", ["W3", "W4", "W5"])
def test_partial_handler_rollback_and_replay(svc, monkeypatch, receiver):
    svc.partners.e1_publish_supply()
    original = svc.adapter.handoff_handlers[receiver]

    def fail_after_write(env, ctx):
        original(env, ctx)
        raise RuntimeError("handler failed after side effects")

    with monkeypatch.context() as patch:
        patch.setitem(svc.adapter.handoff_handlers, receiver, fail_after_write)
        result = verify(svc)
    failed = svc.adapter.work.unresolved()
    assert failed and all(row["agent"] == receiver and row["state"] == "failed" for row in failed)
    for row in failed:
        assert svc.db.scalar("SELECT status FROM agent_activity WHERE related_message_id=?",
                             (row["message_id"],)) == "error"
    if receiver == "W4":
        assert not svc.w4.requests()
        assert svc.world.zone(ZONE)["available_m3"] == 8
        assert counts(svc)["tasks"] == 1
    if receiver == "W3":
        assert svc.world.zone(ZONE)["available_m3"] == 20
        assert len(svc.w4.requests()) == 1
    assert svc.w1.ingest(PIPE, 190, 19)["status"] == "already_verified"
    assert not svc.adapter.work.unresolved()
    assert svc.w4.requests()[0]["incident_id"] == result["incident_id"]
    assert svc.w4.requests()[0]["status"] == "crew_en_route"
    assert counts(svc)["tasks"] == 3 and counts(svc)["maintenance_requests"] == 1
    assert counts(svc)["service_notices"] == 3
    assert svc.world.zone(ZONE)["available_m3"] == 8
    before = counts(svc)
    for row in failed:
        svc.adapter.work.execute(row["message_id"])
        assert svc.db.scalar("SELECT count(*) FROM agent_activity WHERE related_message_id=? AND status='active'",
                             (row["message_id"],)) == 1
    assert counts(svc) == before


def test_process_interrupted_before_w4_commit(tmp_path, monkeypatch):
    path = str(tmp_path / "crash.sqlite3")
    svc = WaterService(db_path=path, mode="mock")
    svc.partners.e1_publish_supply()
    svc.w2.ingest(PIPE, {"ph": 4})
    original = svc.adapter.handoff_handlers["W4"]

    class Crash(BaseException):
        pass

    def interrupt(env, ctx):
        original(env, ctx)
        raise Crash

    monkeypatch.setitem(svc.adapter.handoff_handlers, "W4", interrupt)
    with pytest.raises(Crash):
        verify(svc)
    assert svc.adapter.work.unresolved()[0]["state"] == "processing"
    assert counts(svc)["tasks"] == 1
    svc.db.conn.close()
    svc = WaterService(db_path=path, mode="mock")
    assert not svc.adapter.work.unresolved()
    assert counts(svc)["incidents"] == 2 and counts(svc)["tasks"] == 3
    assert counts(svc)["maintenance_requests"] == 1
    assert svc.world.zone(ZONE)["available_m3"] == 8
    svc.w4.complete_repair(svc.w4.requests()[0]["request_id"])
    assert svc.world.zone(ZONE)["service_state"] == "advisory"
    assert svc.world.open_incident("quality") and not svc.world.open_incident("leak")
    before = counts(svc)
    svc.db.conn.close()
    svc = WaterService(db_path=path, mode="mock")
    assert counts(svc) == before
    svc.db.conn.close()


def test_report_reply_survives_restart(tmp_path, monkeypatch):
    path = str(tmp_path / "report.sqlite3")
    svc = WaterService(db_path=path, mode="mock")

    def fail(env, ctx):
        raise RuntimeError("offline")

    monkeypatch.setitem(svc.adapter.handoff_handlers, "W1", fail)
    report = svc.w5.submit_report({"zone_id": ZONE, "category": "leak"})
    assert report["status"] == "verifying"
    svc.db.conn.close()
    svc = WaterService(db_path=path, mode="mock")
    assert svc.w5.reports()[0]["status"] == "not_confirmed"
    assert not svc.adapter.work.unresolved()
    svc.db.conn.close()


def test_confirmed_hub_id_survives_local_publication_failure(fake_hub, tmp_path, monkeypatch):
    hub, start = fake_hub
    path = tmp_path / "confirmed.sqlite3"
    svc = start(path)
    publish = svc.adapter.publish_event

    def fail_last(**kwargs):
        publish(**kwargs)
        if kwargs["key"] == "water.incident.verified":
            raise RuntimeError("local event staging interrupted")

    monkeypatch.setattr(svc.adapter, "publish_event", fail_last)
    with pytest.raises(Rejection):
        verify(svc)
    row, = svc.adapter.work.unresolved()
    assert row["message_status"] == "confirmed" and row["incident_id"] == hub.incident_body["incident_id"]
    assert not svc.db.scalar("SELECT count(*) FROM agent_activity WHERE action='local_handoff'")
    assert not svc.db.scalar("SELECT count(*) FROM messages WHERE message_type='event'")
    assert svc.world.zone(ZONE)["service_state"] == "interrupted"
    svc.db.conn.close()
    clock.advance(seconds=2)
    svc = start(path)
    assert len([p for route, p in hub.posts if route == "/v1/incidents"]) == 1
    assert counts(svc)["incidents"] == 1 and counts(svc)["maintenance_requests"] == 1
    assert svc.db.scalar("SELECT count(*) FROM messages WHERE msg_key='water.incident.verified'") == 1
    assert not svc.adapter.work.unresolved()
    svc.db.conn.close()


def test_quality_pending_survives_restart_and_no_fabricated_recovery(fake_hub, tmp_path):
    hub, start = fake_hub
    path = tmp_path / "quality.sqlite3"
    svc = start(path)
    hub.incident_status = 503
    with pytest.raises(Rejection):
        svc.w2.ingest(PIPE, {"ph": 4})
    svc.db.conn.close()
    svc = start(path)
    assert svc.world.zone(ZONE)["service_state"] == "advisory"
    assert svc.world.zone(ZONE)["quality_state"] == "unsafe"
    assert svc.adapter.work.unresolved()[0]["incident_id"] is None
    clock.advance(seconds=2)
    hub.incident_status = 200
    assert svc.w2.ingest(PIPE, {"ph": 4})["incident_id"] == hub.incident_body["incident_id"]
    assert svc.world.zone(ZONE)["service_state"] == "advisory"
    assert svc.db.scalar("SELECT count(*) FROM messages WHERE msg_key='water.quality.alert'") == 1
    assert not svc.adapter.work.unresolved()
    svc.db.conn.close()


def test_local_handler_retry_exhaustion_is_visible(client, svc, monkeypatch):
    def unavailable(env, context):
        raise RuntimeError("W4 unavailable")

    with monkeypatch.context() as patch:
        patch.setitem(svc.adapter.handoff_handlers, "W4", unavailable)
        verify(svc)
        for seconds in (2, 10, 30, 300):
            clock.advance(seconds=seconds)
            svc.adapter.work.resume()
    row, = client.get("/api/workflows/unresolved").json()
    assert row["attempts"] == 4 and row["state"] == "failed"
    assert row["next_attempt_at"] is None and "W4 unavailable" in row["last_error"]
    assert not svc.w4.requests()
    assert svc.world.zone(ZONE)["service_state"] != "normal"
    svc.adapter.work.retry_failed(row["message_id"])
    assert len(svc.w4.requests()) == 1
    assert client.get("/api/workflows/unresolved").json() == []
