"""R03 replanning with synthetic Transportation publications and delayed results."""
from datetime import timedelta

import pytest

from tests.test_hub import fake_hub
from tests.test_r03_sequencing import (
    CLOSURE, REOPEN, ROUTE, SEGMENT, approval, dispatch_count, finish, fixed_clock,
    maintenance, poll, publication, request, route, workflow,
)
from tests.test_scenario_cases import run_case
from tests.test_task_lifecycle import reply
from water_app.clock import clock, parse_time
from water_app.config import settings
from water_app.integration.adapter import Rejection

HEADERS = {"X-API-Key": "test-maintenance-operator"}


def routes(svc):
    return svc.db.all("SELECT * FROM tasks WHERE task_type=? ORDER BY rowid", (ROUTE,))


@pytest.fixture
def held(client, svc, monkeypatch):
    monkeypatch.setattr(settings, "operator_key", HEADERS["X-API-Key"])
    mr = run_case(client, "unavailable")["maintenance"]
    base = "/api/maintenance/" + mr["request_id"]
    info = client.get(base + "/recovery").json()
    assert info["route_retry_eligible"] and info["reason_code"] == "NO_ROUTE"
    assert len(routes(svc)) == 1 and not dispatch_count(svc)
    return base, {"expected_task_id": info["expected_task_id"]}


def test_explicit_retry_one_dispatch_and_quality_preserved(held, client, svc):
    base, body = held
    svc.w2.ingest("PIPE-DEMO-01", {"ph": 4})
    svc.partners.policy["T5.route"] = "ok"
    response = client.post(base + "/retry-route", json=body, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "crew_en_route"
    old, fresh = routes(svc)
    assert old["task_id"] != fresh["task_id"]
    assert old["request"]["message_id"] != fresh["request"]["message_id"]
    assert old["incident_id"] == fresh["incident_id"] and old["correlation_id"] == fresh["correlation_id"]
    assert fresh["context"]["road_state_version"] == 2
    assert "road_state_version" not in fresh["request"]["payload"]
    assert client.post(base + "/retry-route", json=body, headers=HEADERS).status_code == 409
    assert dispatch_count(svc) == 1
    assert client.post(base + "/complete").json()["status"] == "completed"
    assert svc.world.zone("ZONE-DEMO-01")["service_state"] == "advisory"
    assert svc.db.scalar("SELECT count(*) FROM tasks WHERE task_type='energy.capacity.assess'") == 2


def test_retry_again_no_route_duplicate_and_bound(held, client, svc):
    base, body = held
    path = base + "/retry-route"
    for remaining in (2, 1, 0):
        response = client.post(path, json=body, headers=HEADERS)
        info = response.json()
        assert info["status"] == "route_unavailable" and info["remaining_assessments"] == remaining
        assert client.post(path, json=body, headers=HEADERS).status_code == 409
        body = {"expected_task_id": info["expected_task_id"]}
    assert not info["route_retry_eligible"] and "limit" in info["hold_reason"]
    assert client.post(path, json=body, headers=HEADERS).status_code == 409
    assert len(routes(svc)) == 4 and not dispatch_count(svc)
    assert svc.world.open_incident("leak")


@pytest.mark.parametrize("key", ["", "dev-water-key", "invalid"])
def test_retry_requires_operator_key(held, client, svc, key):
    base, body = held
    response = client.post(base + "/retry-route", json=body, headers={"X-API-Key": key})
    assert response.status_code == 403 and len(routes(svc)) == 1


def test_reclose_completed_or_resolved_rejected(client, svc):
    mr = run_case(client, "success")["maintenance"]
    path = "/api/maintenance/" + mr["request_id"] + "/request-closure"
    assert client.post(path).status_code == 409
    svc.db.update("maintenance_requests", "request_id", mr["request_id"], {"status": "closure_rejected"})
    assert client.post(path).status_code == 409
    assert svc.db.scalar("SELECT count(*) FROM tasks WHERE task_type=?", (CLOSURE,)) == 1


def test_expiry_reopen_then_explicit_new_closure(held, client, svc):
    base, body = held
    assert client.post(base + "/request-closure").status_code == 409
    clock.freeze(parse_time(maintenance(svc)["effective_until"]))
    assert client.post(base + "/retry-route", json=body, headers=HEADERS).status_code == 409
    assert svc.w4.check_closure_expiry() == [maintenance(svc)["request_id"]]
    assert not svc.w4.check_closure_expiry()
    assert svc.world.open_incident("leak") and not dispatch_count(svc)
    assert client.get(base + "/recovery").json()["closure_retry_eligible"]
    svc.partners.policy["T5.route"] = "ok"
    assert client.post(base + "/request-closure").json()["status"] == "crew_en_route"
    assert routes(svc)[-1]["context"]["road_state_version"] == 4
    assert dispatch_count(svc) == 1


def road_open(svc, approved):
    return publication(svc, {"segment_id": SEGMENT, "approval_ref": approved["approval_ref"],
                             "road_state_version": 3, "effective_from": clock.iso()}, closed=False)


def reject_route(hub, svc):
    poll(hub, svc, reply(svc, request(svc, ROUTE), "task_ack", "rejected",
                         {"reason_code": "NO_ROUTE"}, source="T5"))


def finish_route(hub, svc, req, version):
    poll(hub, svc, reply(svc, req, "task_ack", "accepted", source="T5"),
         reply(svc, req, "task_status", "completed", route(version=version), source="T5"))


def test_missing_event_blocks_retry_then_valid_event_recovers(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    reject_route(hub, svc)
    rid = maintenance(svc)["request_id"]
    info = svc.w4.recovery(rid)
    assert not info["route_retry_eligible"] and "road.closed" in info["hold_reason"]
    with pytest.raises(Rejection):
        svc.w4.retry_route(rid, info["expected_task_id"])
    poll(hub, svc, publication(svc, approved))
    assert svc.w4.recovery(rid)["route_retry_eligible"]
    svc.w4.retry_route(rid, info["expected_task_id"])
    finish_route(hub, svc, routes(svc)[-1]["request"], 2)
    assert dispatch_count(svc) == 1


def test_replan_new_version_once_and_ignore_old_result(workflow):
    hub, svc, restart = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    old = request(svc, ROUTE)
    poll(hub, svc, reply(svc, old, "task_ack", "accepted", source="T5"))
    newer = {**approved, "road_state_version": 3, "approval_ref": "APR-NEW"}
    changed = publication(svc, newer)
    poll(hub, svc, changed, changed, publication(svc, newer))
    assert len(routes(svc)) == 2
    fresh = routes(svc)[-1]
    assert fresh["context"]["road_state_version"] == 3
    svc.db.conn.close()
    svc = restart()
    poll(hub, svc, publication(svc, newer), reply(svc, old, "task_status", "completed", route(), source="T5"))
    assert len(routes(svc)) == 2 and maintenance(svc)["route"] is None
    finish_route(hub, svc, fresh["request"], 3)
    assert dispatch_count(svc) == 0
    assert "T2" in svc.w4.recovery(maintenance(svc)["request_id"])["hold_reason"]


def test_restart_after_retry_before_result(workflow):
    hub, svc, restart = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    reject_route(hub, svc)
    rid = maintenance(svc)["request_id"]
    svc.w4.retry_route(rid, routes(svc)[0]["task_id"])
    fresh = routes(svc)[1]["request"]
    svc.db.conn.close()
    svc = restart()
    finish_route(hub, svc, fresh, 2)
    poll(hub, svc, publication(svc, approved))
    assert dispatch_count(svc) == 1 and len(routes(svc)) == 2


def test_delayed_batch_supersedes_recovered_assignment(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    assert not dispatch_count(svc)
    poll(hub, svc, publication(svc, approved), road_open(svc, approved))
    assert not dispatch_count(svc) and maintenance(svc)["status"] == "route_unavailable"


def test_after_dispatch_road_change_requires_reconciliation(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    finish(hub, svc, ROUTE, "T5", route())
    assigned = maintenance(svc)["route"]
    poll(hub, svc, road_open(svc, approved))
    mr = maintenance(svc)
    assert dispatch_count(svc) == 1 and mr["route"] == assigned and len(routes(svc)) == 1
    assert "reconciliation" in svc.w4.recovery(mr["request_id"])["hold_reason"]
    assert svc.world.zone(mr["zone_id"])["restoration_eta"] is None
    with pytest.raises(Rejection):
        svc.w4.complete_repair(mr["request_id"])
    assert svc.world.open_incident("leak")


def test_late_prior_route_after_completion(client, svc):
    mr = run_case(client, "success")["maintenance"]
    before = maintenance(svc)
    result = reply(svc, request(svc, ROUTE), "task_status", "completed", route(), source="T5")
    assert not svc.adapter.receive(result)["accepted"]
    assert maintenance(svc) == before and mr["status"] == "completed"
    assert dispatch_count(svc) == 1 and svc.db.scalar("SELECT count(*) FROM tasks WHERE task_type=?", (REOPEN,)) == 1


def test_missing_closed_publication_one_hold_then_late_dispatch(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    clock.advance(seconds=settings.task_timeout_seconds)
    for _ in range(2):
        assert svc.w4.check_closure_expiry() == []
    assert sum("missing T2 road.closed" in s["note"] for s in maintenance(svc)["timeline"]) == 1
    assert not dispatch_count(svc)
    poll(hub, svc, publication(svc, approved))
    assert dispatch_count(svc) == 1 and len(routes(svc)) == 1


def test_missing_reopened_publication_never_resolves_by_timeout(workflow):
    hub, svc, restart = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    finish(hub, svc, ROUTE, "T5", route())
    rid = maintenance(svc)["request_id"]
    svc.w4.complete_repair(rid)
    finish(hub, svc, REOPEN, "T2", {"segment_id": SEGMENT, "road_state_version": 3,
                                    "approval_ref": approved["approval_ref"]})
    svc.db.conn.close()
    svc = restart()
    clock.advance(minutes=16)
    assert svc.w4.check_closure_expiry() == []
    assert "missing T2 road.reopened" in maintenance(svc)["timeline"][-1]["note"]
    assert svc.world.open_incident("leak") and maintenance(svc)["status"] != "completed"
    poll(hub, svc, road_open(svc, approved))
    assert maintenance(svc)["status"] == "completed"
    assert svc.db.scalar("SELECT count(*) FROM tasks WHERE task_type=?", (REOPEN,)) == 1


def test_retry_transport_reuses_original_route_request(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    reject_route(hub, svc)
    rid = maintenance(svc)["request_id"]
    hub.task_request_status = 503
    svc.w4.retry_route(rid, routes(svc)[0]["task_id"])
    fresh = routes(svc)[1]["request"]
    poll(hub, svc)
    clock.advance(seconds=2)
    hub.task_request_status = 202
    poll(hub, svc)
    sent = [payload for path, payload in hub.posts if payload.get("message_id") == fresh["message_id"]]
    assert sent == [fresh, fresh] and len(routes(svc)) == 2


def test_expired_route_before_dispatch_requires_fresh_assessment(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route(valid_until=clock.now() + timedelta(seconds=20)))
    clock.advance(seconds=21)
    poll(hub, svc, publication(svc, approved))
    rid = maintenance(svc)["request_id"]
    assert not dispatch_count(svc) and svc.w4.recovery(rid)["route_retry_eligible"]
    svc.w4.retry_route(rid, routes(svc)[0]["task_id"])
    finish_route(hub, svc, routes(svc)[1]["request"], 2)
    assert dispatch_count(svc) == 1


def test_late_approval_cannot_route_against_newer_open_road(workflow):
    hub, svc, _ = workflow
    approved = approval()
    poll(hub, svc, road_open(svc, approved))
    finish(hub, svc, CLOSURE, "T2", approved)
    assert not routes(svc) and maintenance(svc)["closure_state"] == "superseded"
    assert svc.w4.recovery(maintenance(svc)["request_id"])["closure_retry_eligible"]
    assert not dispatch_count(svc)
