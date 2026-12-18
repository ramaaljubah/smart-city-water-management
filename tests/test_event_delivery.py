"""Standalone Hub event delivery and recovery with controlled HTTP outcomes."""

import json
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_hub import fake_hub  # noqa: F401
from water_app.clock import clock, parse_time
from water_app.integration.adapter import Rejection
from water_app.main import create_app


class InterruptedSend(BaseException):
    pass


@pytest.fixture
def delivery(fake_hub, tmp_path, monkeypatch):
    clock.freeze(parse_time("2026-12-10T19:44:12+02:00"))
    hub, make_service = fake_hub
    original = hub.request
    path = tmp_path / "events.db"
    responses, posts, stored = [], [], {}

    def handle(request):
        if request.method != "POST" or request.url.path != "/v1/events":
            return original(request)
        env = json.loads(request.content)
        if env["message_type"] != "event":
            return original(request)
        assert request.headers["X-API-Key"] == "test-outbound-scope"
        posts.append(env)
        outcome = responses.pop(0) if responses else None
        if callable(outcome):
            return outcome(request, env)
        if isinstance(outcome, tuple):
            return httpx.Response(outcome[0], headers={"Retry-After": outcome[1]})
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        existing = stored.setdefault(env["message_id"], env)
        assert existing == env
        if outcome == "interrupted":
            raise InterruptedSend
        return httpx.Response(202, json={"accepted": True, "message_id": env["message_id"]})

    monkeypatch.setattr(hub, "request", handle)
    yield hub, lambda: make_service(path), responses, posts, stored
    clock.reset()


def publish(svc):
    return svc.w3.publish_consumption_summary("ZONE-DEMO-01")


def record(svc, env):
    return svc.db.one("SELECT * FROM hub_event_outbox WHERE message_id=?", (env["message_id"],))


def test_r19_api_persists_event_before_post_and_logs_hub_acceptance(delivery):
    _, start, responses, posts, stored = delivery
    svc = start()

    def confirm(_request, env):
        row = record(svc, env)
        assert row["status"] == "sending" and row["attempts"] == 1 and row["envelope"] == env
        assert not svc.db.conn.in_transaction
        stored[env["message_id"]] = env
        return httpx.Response(202, json={"accepted": True, "message_id": env["message_id"]})

    responses.append(confirm)
    client = TestClient(create_app(svc))
    response = client.post("/api/w3/consumption-summary", json={"zone_id": "ZONE-DEMO-01"})
    assert response.status_code == 200, response.text
    event = response.json()
    assert event["relationship_id"] == "R19" and event["event_type"] == "water.consumption.summary"
    assert event["target_module"] == "education" and posts == [event]
    log = client.get("/api/messages").json()[0]
    assert log["envelope"] == event and log["accepted"] == 1
    assert log["delivery"]["status"] == "accepted" and log["delivery"]["accepted_at"]


def test_503_retry_preserves_envelope_and_poll_success_keeps_failure_visible(delivery):
    hub, start, responses, posts, _ = delivery
    svc = start()
    responses.append(503)
    event = publish(svc)
    failed = record(svc, event)
    assert failed["status"] == "retry" and failed["http_status"] == 503 and failed["attempts"] == 1
    assert failed["resolution_status"] == "pending"
    assert parse_time(failed["next_attempt_at"]) == clock.instant() + timedelta(seconds=2)
    svc.transport.poll_once()
    assert svc.transport.polling_ready and svc.transport.cursor == hub.next_cursor
    assert svc.transport.last_error is None
    assert svc.transport.status()["event_delivery"].get("retry") == 1
    r19 = next(link for link in svc.integration_links() if link["relationship_id"] == "R19")
    assert r19["last_status"] == "hub_retry"
    assert record(svc, event) == failed and posts == [event]
    clock.advance(seconds=2)
    svc.transport.poll_once()
    sent = record(svc, event)
    assert sent["status"] == "accepted" and sent["attempts"] == 2 and sent["http_status"] == 202
    assert sent["resolution_status"] == "confirmed"
    assert sent["last_failure_reason"] == failed["last_failure_reason"]
    assert posts == [event, event] and sent["envelope"] == event


def test_exhaustion_is_durable_and_can_be_reconciled_after_restart(delivery):
    _, start, responses, posts, _ = delivery
    svc = start()
    responses.extend([503] * 4)
    event = publish(svc)
    for attempt, seconds in enumerate((2, 10, 30), start=2):
        clock.advance(seconds=seconds - 1)
        svc.transport.poll_once()
        assert len(posts) == attempt - 1
        clock.advance(seconds=1)
        svc.transport.poll_once()
        assert record(svc, event)["attempts"] == attempt
    failure = record(svc, event)
    assert failure["status"] == "failed" and failure["next_attempt_at"] is None
    assert failure["resolution_status"] == "reconciliation_required"
    assert failure["last_failure_at"] and failure["last_failure_reason"]
    svc.db.conn.close()
    svc = start()
    svc.transport.poll_once()
    assert record(svc, event) == failure and posts == [event] * 4
    assert svc.transport.status()["event_delivery"].get("failed") == 1
    resolution = {row["resolution_status"]: row["count"]
                  for row in svc.transport.status()["delivery_resolution"]}
    assert resolution["reconciliation_required"] == 1 and resolution["confirmed"] >= 1
    assert svc.transport.polling_ready
    assert svc.transport.status()["delivery_attention"] is True
    svc.transport.requeue_event(event["message_id"])
    assert record(svc, event)["status"] == "queued"
    svc.transport.poll_once()
    assert record(svc, event)["status"] == "accepted" and record(svc, event)["attempts"] == 5
    assert posts == [event] * 5


@pytest.mark.parametrize("header_format", ["seconds", "date", "invalid", "short"])
def test_rate_limit_honors_retry_after_and_approved_backoff(delivery, header_format):
    _, start, responses, posts, _ = delivery
    svc = start()
    values = {"seconds": "8", "date": format_datetime(clock.instant() + timedelta(seconds=8)),
              "invalid": "unknown", "short": "1"}
    responses.append((429, values[header_format]))
    event = publish(svc)
    wait = 8 if header_format in ("seconds", "date") else 2
    row = record(svc, event)
    assert row["status"] == "retry" and row["http_status"] == 429
    assert parse_time(row["next_attempt_at"]) == clock.instant() + timedelta(seconds=wait)
    clock.advance(seconds=wait - 1)
    svc.transport.poll_once()
    assert posts == [event]
    clock.advance(seconds=1)
    svc.transport.poll_once()
    assert record(svc, event)["status"] == "accepted" and posts == [event, event]


@pytest.mark.parametrize("network_error", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError])
def test_network_failures_retry_across_restart(delivery, network_error):
    _, start, responses, posts, _ = delivery
    svc = start()

    def disconnect(request, _env):
        raise network_error("network failure", request=request)

    responses.append(disconnect)
    event = publish(svc)
    queued_retry = record(svc, event)
    assert queued_retry["status"] == "retry" and queued_retry["http_status"] is None
    expected = "timed out" if issubclass(network_error, httpx.TimeoutException) else "connection failed"
    assert expected in queued_retry["last_failure_reason"]
    svc.db.conn.close()
    svc = start()
    assert record(svc, event) == queued_retry
    clock.advance(seconds=2)
    svc.transport.poll_once()
    assert record(svc, event)["status"] == "accepted" and posts == [event, event]


@pytest.mark.parametrize("status", [400, 401, 403, 409, 422])
def test_permanent_rejections_remain_visible_without_automatic_retry(delivery, status):
    _, start, responses, posts, _ = delivery
    svc = start()
    responses.append(status)
    event = publish(svc)
    clock.advance(minutes=5)
    svc.transport.poll_once()
    row = record(svc, event)
    assert row["status"] == "failed" and row["http_status"] == status and row["attempts"] == 1
    assert row["resolution_status"] == ("reconciliation_required" if status == 409 else "failed")
    assert row["accepted_at"] is None and row["next_attempt_at"] is None
    assert posts == [event]


@pytest.mark.parametrize("status", [200, 202, 204])
def test_unconfirmed_success_status_does_not_mark_event_accepted(delivery, status):
    _, start, responses, _, _ = delivery
    svc = start()
    responses.append(lambda _req, _env: httpx.Response(status, json={"accepted": True, "message_id": "different"}))
    event = publish(svc)
    row = record(svc, event)
    assert row["status"] == "retry" and row["http_status"] == status and row["accepted_at"] is None


@pytest.mark.parametrize("legacy_outbox", [False, True])
def test_queued_event_recovers_on_restart_and_deduplicates_local_enqueue(delivery, legacy_outbox):
    _, start, _, posts, _ = delivery
    svc = start()
    with svc.db.transaction():
        event = publish(svc)
        svc.transport.deliver(event)
    assert posts == [] and record(svc, event)["attempts"] == 0
    if legacy_outbox:
        svc.db.conn.execute("DELETE FROM hub_event_outbox WHERE message_id=?", (event["message_id"],))
        svc.db.insert("hub_outbox", {"hub_url": svc.transport.hub_url, "message_id": event["message_id"], "envelope": event})
    svc.db.conn.close()
    svc = start()
    assert svc.db.scalar("SELECT COUNT(*) FROM hub_outbox") == 0
    assert record(svc, event)["status"] == "queued"
    svc.transport.poll_once()
    svc.transport.deliver(event)
    with pytest.raises(Rejection) as conflict:
        svc.transport.deliver({**event, "payload": {**event["payload"], "volume_m3": 0}})
    assert conflict.value.http_status == 409
    svc.transport.poll_once()
    assert posts == [event] and svc.db.scalar(
        "SELECT COUNT(*) FROM hub_event_outbox WHERE json_extract(envelope, '$.message_type')='event'") == 1


def test_interrupt_after_hub_storage_replays_same_event_without_duplicate_effect(delivery):
    _, start, responses, posts, stored = delivery
    svc = start()
    responses.append("interrupted")
    with pytest.raises(InterruptedSend):
        publish(svc)
    event = posts[0]
    assert record(svc, event)["status"] == "sending" and record(svc, event)["attempts"] == 1
    svc.db.conn.close()
    svc = start()
    svc.transport.poll_once()
    assert record(svc, event)["status"] == "accepted" and record(svc, event)["attempts"] == 2
    assert posts == [event, event] and stored == {event["message_id"]: event}


def test_event_and_log_are_rolled_back_if_local_processing_fails(delivery):
    _, start, _, posts, _ = delivery
    svc = start()
    with pytest.raises(RuntimeError, match="local processing failed"), svc.db.transaction():
        event = publish(svc)
        assert record(svc, event)["status"] == "queued"
        raise RuntimeError("local processing failed")
    svc.transport.poll_once()
    assert posts == [] and record(svc, event) is None
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE message_id=?", (event["message_id"],)) == 0
