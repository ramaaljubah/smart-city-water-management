"""V3.0 activity records and their durable delivery through the Hub outbox."""

import json
import sqlite3

import httpx
import pytest

from tests.test_hub import WATER_IDS, fake_hub, hydrant_task, supply_event  # noqa: F401
from tests.test_scenario_cases import run_case
from water_app import contracts as K
from water_app.clock import clock, parse_time
from water_app.service import WaterService
from water_app.world import World


@pytest.fixture(autouse=True)
def fixed_clock():
    clock.freeze(parse_time("2026-12-10T19:44:12+02:00"))
    yield
    clock.reset()


def activities(svc, action):
    return svc.db.all("SELECT a.*, m.envelope FROM agent_activity a JOIN messages m USING(message_id) "
                      "WHERE a.action=? ORDER BY a.seq", (action,))


def test_startup_records_all_five_agents_once_even_after_restart(tmp_path):
    path = tmp_path / "mock.db"
    svc = WaterService(db_path=str(path), mode="mock")
    first = activities(svc, "startup")
    assert [row["agent_id"] for row in first] == WATER_IDS
    for row in first:
        env = row["envelope"]
        assert not K.validate_envelope(env, now=clock.now())
        assert env["message_type"] == "agent_activity" and env["target_module"] == "platform"
        assert env["status"] == "idle" and env["timestamp"] == row["created_at"]
        assert set(env["payload"]) == {"action", "summary"}
        assert env["source_agent_id"] == row["agent_id"]
    assert svc.transport.platform_events == [row["envelope"] for row in first]
    svc.health()
    svc.start()
    svc.db.conn.close()
    clock.advance(seconds=1)
    svc = WaterService(db_path=str(path), mode="mock")
    assert activities(svc, "startup") == first


def test_startup_is_recorded_only_after_initialization(tmp_path, monkeypatch):
    path = tmp_path / "uninitialized.db"

    def fail(_world):
        raise RuntimeError("initialization failed")

    monkeypatch.setattr(World, "initialize", fail)
    with pytest.raises(RuntimeError, match="initialization failed"):
        WaterService(db_path=str(path), mode="mock")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM agent_activity").fetchone()[0] == 0


def test_all_internal_handoffs_match_sender_message_and_original_context(svc):
    svc.partners.e1_publish_supply()
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    result = svc.w2.ingest("PIPE-DEMO-02", {"turbidity_ntu": 8})
    svc.w5.submit_report({"category": "leak", "zone_id": "ZONE-DEMO-01"})
    svc.partners.b2_report_review("REPORT-X", "ZONE-DEMO-02", "FIX-WATER-01", category="waste_near_water")
    senders = {row["message_id"]: row for row in activities(svc, "local_handoff")}
    receivers = activities(svc, "handoff_received")
    assert {row["related_message_id"] for row in receivers} == senders.keys()
    lanes = set()
    for row in receivers:
        sent = senders[row["related_message_id"]]
        lanes.add((K.WIRE_TO_SHORT[sent["agent_id"]], K.WIRE_TO_SHORT[row["agent_id"]]))
        assert (row["agent_id"], row["counterpart"]) == (sent["counterpart"], sent["agent_id"])
        assert (row["correlation_id"], row["incident_id"]) == (sent["correlation_id"], sent["incident_id"])
        assert sent["status"] == "sending" and row["status"] == "active"
        assert row["envelope"]["payload"]["related_message_id"] == sent["envelope"]["message_id"]
        assert row["envelope"]["message_id"] != sent["envelope"]["message_id"]
    assert {("W1", "W3"), ("W1", "W4"), ("W2", "W3"), ("W2", "W5"), ("W3", "W5"),
            ("W4", "W5"), ("W5", "W1")} <= lanes
    samples = activities(svc, "sensor_sample")
    assert len(samples) == 1 and samples[0]["agent_id"] == K.wire_of("W2")
    assert samples[0]["correlation_id"] == result["correlation_id"]
    assert samples[0]["related_message_id"] is None
    inbound = activities(svc, "message_received")
    assert any(row["agent_id"] == K.wire_of("W4") and row["counterpart"] == K.wire_of("T2") for row in inbound)
    assert any(row["agent_id"] == K.wire_of("W4") and row["counterpart"] == K.wire_of("T5") for row in inbound)
    assert any(row["agent_id"] == K.wire_of("W3") and row["counterpart"] == K.wire_of("E1") for row in inbound)
    assert any(row["agent_id"] == K.wire_of("W5") and row["counterpart"] == K.wire_of("B2") for row in inbound)


def test_task_activity_references_original_and_deduplicates_after_restart(fake_hub, tmp_path):
    _, start = fake_hub
    path = tmp_path / "tasks.db"
    svc = start(path)
    original = hydrant_task(svc)
    assert svc.transport.receive(original, origin="hub")["accepted"]
    row, = activities(svc, "message_received")
    assert row["agent_id"] == K.wire_of("W1") and row["counterpart"] == K.wire_of("C3")
    assert row["correlation_id"] == original["correlation_id"] and row["incident_id"] == original["incident_id"]
    env = row["envelope"]
    assert env["status"] == "active" and "task_id" not in env
    assert env["payload"]["task_id"] == original["task_id"]
    assert env["payload"]["related_message_id"] == original["message_id"]
    svc.db.conn.close()
    svc = start(path)
    assert svc.transport.receive(original, origin="webhook")["accepted"]
    assert activities(svc, "message_received") == [row]
    assert svc.db.scalar("SELECT state FROM tasks WHERE task_id=?", (original["task_id"],)) == "completed"


def test_invalid_message_has_no_receiving_activity(fake_hub):
    _, start = fake_hub
    svc = start()
    env = supply_event(svc, "FAC-DEMO-03")
    env["relationship_id"] = "R09"
    assert svc.transport.receive(env, origin="webhook")["http_status"] == 403
    assert activities(svc, "message_received") == []


def test_failed_agent_processing_is_visible_once_and_recovers(fake_hub, monkeypatch):
    _, start = fake_hub
    svc = start()
    original = supply_event(svc, "FAC-DEMO-03")
    actual_handler = svc.w3.on_supply_status
    key = ("event", "energy.supply.status")

    def fail(env):
        actual_handler(env)
        raise RuntimeError("failed after writing domain state")

    monkeypatch.setitem(svc.adapter.handlers, key, fail)
    for _ in range(2):
        assert svc.transport.receive(original, origin="hub")["http_status"] == 500
    row, = activities(svc, "message_received")
    assert row["status"] == "error" and row["related_message_id"] == original["message_id"]
    assert svc.w3.energy_state("FAC-DEMO-03")[0] == "unknown"
    monkeypatch.setitem(svc.adapter.handlers, key, actual_handler)
    assert svc.transport.receive(original, origin="hub")["accepted"]
    assert [row["status"] for row in activities(svc, "message_received")] == ["error", "active"]


def test_startup_and_receive_activity_use_same_retry_outbox(fake_hub, tmp_path, monkeypatch):
    hub, start = fake_hub
    request = hub.request
    path = tmp_path / "activity.db"
    posts = {}

    def fail_first_activity(http_request):
        if http_request.method == "POST" and http_request.url.path == "/v1/events":
            env = json.loads(http_request.content)
            if env["message_type"] == "agent_activity":
                attempts = posts.setdefault(env["message_id"], [])
                attempts.append(env)
                if len(attempts) == 1:
                    return httpx.Response(503)
        return request(http_request)

    monkeypatch.setattr(hub, "request", fail_first_activity)
    svc = start(path)
    assert not posts
    svc.transport.poll_once()
    assert svc.transport.status()["event_delivery"] == {"retry": 5}
    hub.items = [supply_event(svc, "FAC-DEMO-03")]
    svc.transport.poll_once()
    assert svc.transport.status()["event_delivery"] == {"retry": 6}
    assert not svc.db.scalar("SELECT COUNT(*) FROM hub_outbox")
    svc.db.conn.close()
    svc = start(path)
    clock.advance(seconds=2)
    svc.transport.poll_once()
    assert svc.transport.status()["event_delivery"] == {"accepted": 6}
    assert len(activities(svc, "startup")) == 5 and len(activities(svc, "message_received")) == 1
    assert all(len(attempts) == 2 and attempts[0] == attempts[1] for attempts in posts.values())


@pytest.mark.parametrize("case", ["success", "unavailable"])
def test_management_cases_keep_paired_agent_activity(client, svc, case):
    run_case(client, case)
    senders = {row["message_id"] for row in activities(svc, "local_handoff")}
    received = {row["related_message_id"] for row in activities(svc, "handoff_received")}
    assert senders and received == senders
    assert len(activities(svc, "startup")) == 5
