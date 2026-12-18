"""V3.0 task transitions and restart-safe transport delivery."""
from datetime import timedelta
from uuid import UUID

import pytest

from tests.test_hub import fake_hub, hydrant_task, supply_event
from water_app.clock import clock
from water_app.integration.adapter import Rejection


@pytest.fixture(autouse=True)
def fixed_clock():
    clock.reset()
    clock.freeze()
    yield
    clock.reset()


def request_capacity(svc, priority=None):
    return svc.adapter.send_task(
        source="W3", key="energy.capacity.assess", correlation_id=svc.w3.new_correlation(),
        incident_id="INC-20261210-7710", priority=priority,
        payload={"facility_id": "FAC-DEMO-03", "asset_id": "PUMP-DEMO-01", "required_kw": 12,
                 "window_start": clock.iso(), "window_end": clock.iso(clock.now() + timedelta(minutes=5))},
        context={"facility_id": "FAC-DEMO-03", "required_kw": 12},
    )


def reply(svc, request, message_type, status, payload=None, source="E5"):
    return svc.adapter.envelope(
        message_type=message_type, source=source, target_module="water", status=status,
        payload={"task_type": request["payload"]["task_type"], **(payload or {})},
        task_id=request["task_id"], relationship_id=request["relationship_id"],
        correlation_id=request["correlation_id"], incident_id=request.get("incident_id"),
    )


def task(svc, request):
    return svc.db.one("SELECT * FROM tasks WHERE task_id=?", (request["task_id"],))


def completion():
    return {"capacity_state": "available", "available_kw": 15, "source_ref": "FIX-POWER-03",
            "valid_until": clock.iso(clock.now() + timedelta(minutes=5))}


def test_202_ack_progress_and_completion_with_idempotent_replay(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    assert all(UUID(request[key]).version == 4 for key in ("task_id", "message_id", "correlation_id"))
    svc.transport.poll_once()
    assert task(svc, request)["state"] == "requested"
    hub.items = [supply_event(svc, "FAC-DEMO-03")]
    ack = reply(svc, request, "task_ack", "accepted")
    updates = [reply(svc, request, "task_status", status) for status in ("in_progress", "waiting")]
    done = reply(svc, request, "task_status", "completed", completion())
    for env, expected in zip([ack, *updates, done], ["accepted", "in_progress", "waiting", "completed"], strict=True):
        hub.items.extend([env, env])
        svc.transport.poll_once()
        assert task(svc, request)["state"] == expected
        assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE message_id=? AND accepted=1", (env["message_id"],)) == 1
        hub.items.clear()
    assert task(svc, request)["ack"] == ack and task(svc, request)["result"] == done
    assert svc.db.scalar("SELECT COUNT(*) FROM decisions WHERE decision='PLAN_REDISTRIBUTION'") == 1
    altered = {**done, "payload": {**done["payload"], "available_kw": 1}}
    assert svc.transport.receive(altered, origin="webhook")["http_status"] == 409
    assert task(svc, request)["result"] == done


@pytest.mark.parametrize(("message_type", "status"), [
    ("task_ack", "rejected"), ("task_status", "failed"), ("task_status", "cancelled"),
])
def test_terminal_failure_preserves_reason_and_rejects_late_completion(fake_hub, message_type, status):
    _, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    if message_type == "task_status":
        assert svc.adapter.receive(reply(svc, request, "task_ack", "accepted"))["accepted"]
    missing_reason = reply(svc, request, message_type, status)
    assert svc.adapter.receive(missing_reason)["http_status"] == 400
    failure = reply(svc, request, message_type, status, {"reason_code": "INSUFFICIENT_CAPACITY"})
    assert svc.adapter.receive(failure)["accepted"]
    late = reply(svc, request, "task_status", "completed", completion())
    assert svc.adapter.receive(late)["http_status"] == 409
    assert svc.transport.receive(late, origin="hub")["accepted"]
    assert task(svc, request)["state"] == status
    assert task(svc, request)["reason_code"] == "INSUFFICIENT_CAPACITY"
    assert svc.db.scalar("SELECT COUNT(*) FROM decisions WHERE decision='PLAN_REDISTRIBUTION'") == 0


def test_invalid_ack_bindings_and_missing_completion_fields(fake_hub):
    _, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    ack = reply(svc, request, "task_ack", "accepted")
    for field, value, http_status in [
        ("task_id", svc.w3.new_correlation(), 403), ("correlation_id", svc.w3.new_correlation(), 409),
        ("incident_id", "INC-20261210-9999", 409), ("incident_id", None, 400),
        ("payload", {**ack["payload"], "reason_code": "REJECTED"}, 400),
    ]:
        assert svc.adapter.receive({**ack, field: value})["http_status"] == http_status
        assert task(svc, request)["state"] == "requested"
    assert svc.adapter.receive(ack)["accepted"]
    assert svc.adapter.receive(reply(svc, request, "task_status", "completed"))["http_status"] == 422
    negative = reply(svc, request, "task_status", "completed", {**completion(), "available_kw": -1})
    assert svc.adapter.receive(negative)["http_status"] == 422
    assert task(svc, request)["state"] == "accepted"


def test_poll_reconciles_out_of_order_status_with_ack(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    ack = reply(svc, request, "task_ack", "accepted")
    clock.advance(seconds=1)
    done = reply(svc, request, "task_status", "completed", completion())
    hub.items = [done]
    assert svc.transport.poll_once() == 0
    assert svc.transport.cursor == "0" and task(svc, request)["state"] == "requested"
    hub.items.append(ack)
    assert svc.transport.poll_once() == 2
    assert svc.transport.cursor == hub.next_cursor and task(svc, request)["state"] == "completed"
    older = {**reply(svc, request, "task_status", "waiting"), "timestamp": ack["timestamp"]}
    assert svc.transport.receive(older, origin="hub")["accepted"]
    assert task(svc, request)["result"] == done


@pytest.mark.parametrize(("priority", "deadline"), [("P1", 30), ("P2", 30), ("P3", 120), (None, 120)])
def test_ack_deadline_and_late_ack(fake_hub, monkeypatch, priority, deadline):
    from water_app.config import settings
    monkeypatch.setattr(settings, "task_timeout_seconds", 120)
    hub, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc, priority)
    clock.advance(seconds=deadline - 1)
    svc.transport.poll_once()
    assert task(svc, request)["state"] == "requested"
    clock.advance(seconds=1)
    hub.items = [reply(svc, request, "task_ack", "accepted")]
    svc.transport.poll_once()
    assert task(svc, request)["state"] == "timeout"
    assert task(svc, request)["reason_code"] == "TIMEOUT" and task(svc, request)["ack"] is None


def test_retry_schedule_and_pending_ack_survive_restart(fake_hub, tmp_path):
    hub, make_service = fake_hub
    path = tmp_path / "tasks.db"
    svc = make_service(path)
    request = request_capacity(svc)
    hub.task_request_status = 503
    svc.transport.poll_once()
    svc.db.conn.close()
    svc = make_service(path)
    for seconds, attempts in [(1, 1), (1, 2), (9, 2), (1, 3), (29, 3)]:
        clock.advance(seconds=seconds)
        svc.transport.poll_once()
        assert svc.db.scalar("SELECT attempts FROM hub_delivery_attempts") == attempts
    hub.task_request_status = 202
    clock.advance(seconds=1)
    svc.transport.poll_once()
    assert [env for _, env in hub.posts if env.get("message_type") == "task_request"] == [request] * 4
    assert svc.db.scalar("SELECT outcome FROM hub_delivery_attempts") == "sent"
    assert task(svc, request)["state"] == "requested"
    svc.db.conn.close()
    svc = make_service(path)
    ack = reply(svc, request, "task_ack", "accepted")
    hub.items = [ack, reply(svc, request, "task_status", "waiting")]
    assert svc.transport.poll_once() == 2
    clock.advance(minutes=10)
    svc.transport.poll_once()
    assert task(svc, request)["state"] == "waiting" and task(svc, request)["ack"] == ack
    svc.db.conn.close()


def test_provider_failure_rolls_back_ack_and_side_effects(fake_hub, monkeypatch):
    hub, make_service = fake_hub
    svc = make_service()
    req = hydrant_task(svc)
    handler = svc.w1.on_hydrant_assess

    def fail_after_reply(env):
        handler(env)
        raise RuntimeError("Test interrupted provider processing")

    monkeypatch.setitem(svc.adapter.handlers, ("task_request", "water.hydrant.assess"), fail_after_reply)
    hub.items = [req]
    assert svc.transport.poll_once() == 0 and task(svc, req) is None
    assert not any(env["message_type"].startswith("task_") for _, env in hub.posts) and svc.transport.cursor == "0"
    monkeypatch.setitem(svc.adapter.handlers, ("task_request", "water.hydrant.assess"), handler)
    hub.items = [req, req]
    assert svc.transport.poll_once() == 2
    assert [env["message_type"] for _, env in hub.posts if env["message_type"].startswith("task_")] == ["task_ack", "task_status"]
    assert task(svc, req)["state"] == "completed"


def test_provider_failure_status_is_terminal(fake_hub, monkeypatch):
    hub, make_service = fake_hub
    svc = make_service()
    req = hydrant_task(svc)

    def fail(env):
        svc.adapter.provider_ack(env, "W1")
        svc.adapter.provider_status(env, "W1", "waiting", {})
        svc.adapter.provider_status(env, "W1", "failed", {"reason_code": "SERVICE_UNAVAILABLE"})

    monkeypatch.setitem(svc.adapter.handlers, ("task_request", "water.hydrant.assess"), fail)
    hub.items = [req]
    assert svc.transport.poll_once() == 1
    assert [env["status"] for _, env in hub.posts if env["message_type"].startswith("task_")] == ["accepted", "waiting", "failed"]
    assert task(svc, req)["reason_code"] == "SERVICE_UNAVAILABLE"
    with pytest.raises(Rejection, match="accepted task"):
        svc.adapter.provider_status(req, "W1", "in_progress", {})


def test_exhausted_retries_remain_recorded_and_never_repeat_the_task(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    hub.task_request_status = 503
    for delay in (0, 2, 10, 30, 1, 120):
        if delay:
            clock.advance(seconds=delay)
        svc.transport.poll_once()
    record = svc.db.one("SELECT * FROM hub_delivery_attempts WHERE message_id=?", (request["message_id"],))
    assert record["attempts"] == 4 and record["outcome"] == "failed" and record["next_attempt_at"] is None
    assert [env for _, env in hub.posts if env["message_type"] == "task_request"] == [request] * 4
    assert task(svc, request)["state"] == "timeout"
    assert task(svc, request)["resolution_status"] == "reconciliation_required"
    assert svc.db.scalar("SELECT COUNT(*) FROM decisions WHERE decision='HOLD'") == 1


def test_exhausted_task_delivery_can_be_reconciled_with_original_ids(fake_hub, monkeypatch):
    from water_app.config import settings
    monkeypatch.setattr(settings, "task_timeout_seconds", 10000)
    hub, make_service = fake_hub
    svc = make_service()
    request = request_capacity(svc)
    hub.task_request_status = 503
    for delay in (0, 2, 10, 30):
        if delay:
            clock.advance(seconds=delay)
        svc.transport.poll_once()
    record = svc.db.one("SELECT * FROM hub_delivery_attempts WHERE message_id=?", (request["message_id"],))
    assert record["outcome"] == "failed" and record["resolution_status"] == "reconciliation_required"
    assert task(svc, request)["state"] == "requested"

    hub.task_request_status = 202
    svc.transport.requeue_task(request["message_id"])
    svc.transport.poll_once()
    sent = svc.db.one("SELECT * FROM hub_delivery_attempts WHERE message_id=?", (request["message_id"],))
    assert sent["attempts"] == 5 and sent["outcome"] == "sent" and sent["resolution_status"] == "confirmed"
    requests = [env for path, env in hub.posts if path == "/v1/events" and env["message_type"] == "task_request"]
    assert requests == [request] * 5
    assert (requests[-1]["message_id"], requests[-1]["task_id"], requests[-1]["correlation_id"]) == (
        request["message_id"], request["task_id"], request["correlation_id"])


def test_w4_waits_for_final_transportation_route_status(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    closure = svc.db.one("SELECT request FROM tasks WHERE task_type='transportation.road.closure.request'")["request"]
    approval = {key: closure["payload"][key] for key in ("segment_id", "effective_from", "effective_until")}
    approval.update(road_state_version=2, approval_ref="APR-TEST")
    hub.items = [reply(svc, closure, "task_ack", "accepted", source="T2"),
                 reply(svc, closure, "task_status", "completed", approval, source="T2")]
    svc.transport.poll_once()
    route = svc.db.one("SELECT request FROM tasks WHERE task_type='transportation.route.plan'")["request"]
    hub.items = [reply(svc, route, "task_ack", "accepted", source="T5"),
                 reply(svc, route, "task_status", "in_progress", source="T5")]
    svc.transport.poll_once()
    assert svc.w4.requests()[0]["status"] == "route_requested"
    hub.items = [reply(svc, route, "task_status", "failed", {"reason_code": "NO_ROUTE"}, source="T5")]
    svc.transport.poll_once()
    maintenance = svc.w4.requests()[0]
    assert maintenance["status"] == "route_unavailable" and maintenance["route"] is None
    assert maintenance["reason_code"] == "NO_ROUTE"
