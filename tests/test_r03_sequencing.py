"""R03 sequencing against controlled Transportation events and task replies."""

from datetime import timedelta

import pytest

from tests.conftest import envelope
from tests.test_hub import fake_hub  # noqa: F401
from tests.test_task_lifecycle import reply
from water_app.clock import clock, parse_time
from water_app.integration.adapter import Rejection


SEGMENT = "SEG-DEMO-01"
CLOSURE = "transportation.road.closure.request"
ROUTE = "transportation.route.plan"
REOPEN = "transportation.road.reopen.request"


@pytest.fixture
def fixed_clock():
    clock.freeze(parse_time("2026-12-10T19:44:12+02:00"))
    yield
    clock.reset()


@pytest.fixture
def workflow(fake_hub, fixed_clock, tmp_path):
    hub, make_service = fake_hub
    path = tmp_path / "r03.db"
    svc = make_service(path)
    svc.w1.ingest("PIPE-DEMO-01", 200, 18)
    svc.w1.ingest("PIPE-DEMO-01", 195, 19)
    return hub, svc, lambda: make_service(path)


def request(svc, task_type):
    row = svc.db.one("SELECT request FROM tasks WHERE task_type=?", (task_type,))
    return row["request"] if row else None


def approval(*, from_time=None, until=None):
    return {"segment_id": SEGMENT, "approval_ref": "APR-T2-TEST", "road_state_version": 2,
            "effective_from": clock.iso(from_time),
            "effective_until": clock.iso(until or (clock.now() + timedelta(minutes=15)))}


def publication(svc, result, *, closed=True):
    closure = request(svc, CLOSURE)
    return envelope(svc, source="T2", key="transportation.road.closed" if closed else "transportation.road.reopened",
                    message_type="event", payload=result, location={"lat": 31.53, "lon": 35.10},
                    correlation_id=closure["correlation_id"], incident_id=closure["incident_id"])


def poll(hub, svc, *messages):
    hub.items = list(messages)
    assert svc.transport.poll_once() == len(messages), svc.transport.last_error
    assert svc.transport.polling_ready, svc.transport.last_error
    hub.items = []


def finish(hub, svc, task_type, source, result):
    task = request(svc, task_type)
    poll(hub, svc, reply(svc, task, "task_ack", "accepted", source=source),
         reply(svc, task, "task_status", "completed", result, source=source))


def route(*, version=2, valid_until=None):
    return {"route_id": "ROUTE-T5-TEST", "geometry": {"type": "LineString", "coordinates": [[35.10, 31.53], [35.11, 31.54]]},
            "eta_s": 235, "road_state_version": version,
            "valid_until": clock.iso(valid_until or (clock.now() + timedelta(minutes=12)))}


def maintenance(svc):
    # Read the raw state so the assertion cannot trigger time reconciliation.
    return svc.db.one("SELECT * FROM maintenance_requests")


def dispatch_count(svc):
    return sum(step["note"].startswith("crew route ") for step in maintenance(svc)["timeline"])


@pytest.mark.parametrize("delivery", ["ordered", "reversed", "duplicates", "stale", "restart"])
def test_delayed_close_and_reopen_in_one_batch_never_dispatch(workflow, delivery):
    hub, svc, restart = workflow
    starts = clock.now() + timedelta(seconds=10)
    approved = approval(from_time=starts)
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    assert maintenance(svc)["status"] == "route_assigned"
    closed = publication(svc, approved)
    reopened = publication(svc, {"segment_id": SEGMENT, "road_state_version": 3, "approval_ref": approved["approval_ref"],
                                 "effective_from": clock.iso(starts + timedelta(seconds=10))}, closed=False)
    clock.advance(seconds=30)
    batch = [closed, reopened]
    if delivery == "reversed":
        batch.reverse()
    elif delivery == "duplicates":
        batch = [closed, closed, publication(svc, approved), reopened, reopened]
    elif delivery == "stale":
        batch.append(publication(svc, {**approved, "road_state_version": 1}))
    elif delivery == "restart":
        svc.db.conn.close()
        svc = restart()
    poll(hub, svc, *batch)

    road = svc.world.segment(SEGMENT)
    mr = maintenance(svc)
    assert (road["state"], road["road_state_version"], road["approval_ref"]) == ("open", 3, approved["approval_ref"])
    assert (mr["closure_state"], mr["road_state_version"]) == ("reopened", 3)
    assert mr["status"] == "route_unavailable" and mr["reason_code"] == "STALE_DATA"
    assert dispatch_count(svc) == 0
    assert svc.world.zone(mr["zone_id"])["restoration_eta"] is None
    with pytest.raises(Rejection) as rejected:
        svc.w4.complete_repair(mr["request_id"])
    assert rejected.value.http_status == 409
    assert not any(step["status"] in ("repair_completed", "completed") for step in maintenance(svc)["timeline"])
    assert svc.world.open_incident("leak", asset_id="PIPE-DEMO-01")["incident_id"] == mr["incident_id"]


def test_route_completed_before_reopen_in_same_poll_does_not_dispatch(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    t5 = request(svc, ROUTE)
    poll(hub, svc, reply(svc, t5, "task_ack", "accepted", source="T5"))
    reopened = publication(svc, {"segment_id": SEGMENT, "road_state_version": 3, "approval_ref": approved["approval_ref"],
                                 "effective_from": clock.iso()}, closed=False)
    poll(hub, svc, reply(svc, t5, "task_status", "completed", route(), source="T5"), reopened)
    assert svc.world.segment(SEGMENT)["state"] == "open"
    assert maintenance(svc)["closure_state"] == "reopened"
    assert maintenance(svc)["status"] == "route_unavailable"
    assert dispatch_count(svc) == 0


def test_complete_batch_applies_current_closure_and_keeps_future_reopen_pending(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    reopened = publication(svc, {"segment_id": SEGMENT, "road_state_version": 3, "approval_ref": approved["approval_ref"],
                                 "effective_from": clock.iso(clock.now() + timedelta(minutes=1))}, closed=False)
    poll(hub, svc, reopened, publication(svc, approved))
    assert svc.world.segment(SEGMENT)["road_state_version"] == 2
    assert maintenance(svc)["status"] == "crew_en_route"
    assert svc.db.scalar("SELECT road_state_version FROM pending_road_states") == 3
    clock.advance(minutes=1)
    poll(hub, svc)
    assert svc.world.segment(SEGMENT)["state"] == "open"
    assert svc.world.segment(SEGMENT)["road_state_version"] == 3
    assert dispatch_count(svc) == 1


def test_incomplete_batch_keeps_dispatch_gated_across_restart(workflow):
    hub, svc, restart = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    closed = publication(svc, approved)
    reopened = publication(svc, {"segment_id": SEGMENT, "road_state_version": 3, "approval_ref": approved["approval_ref"],
                                 "effective_from": clock.iso()}, closed=False)
    checkpoint = svc.transport.cursor
    hub.next_cursor = "recovered-road-batch"
    hub.items = [closed, {**reopened, "relationship_id": "R19"}]
    assert svc.transport.poll_once() == 1
    assert not svc.transport.polling_ready and svc.transport.cursor == checkpoint
    assert svc.db.scalar("SELECT road_state_version FROM pending_road_states") == 2
    svc.snapshot()
    assert dispatch_count(svc) == 0
    svc.db.conn.close()
    svc = restart()
    svc.snapshot()
    assert maintenance(svc)["status"] == "route_assigned"
    assert svc.world.segment(SEGMENT)["state"] == "open"
    poll(hub, svc, closed, reopened)
    assert svc.transport.cursor == "recovered-road-batch"
    assert svc.world.segment(SEGMENT)["road_state_version"] == 3
    assert dispatch_count(svc) == 0


def test_delayed_t2_approval_and_route_ack_do_not_dispatch(workflow):
    hub, svc, _ = workflow
    approved = approval()
    poll(hub, svc, publication(svc, approved))
    assert svc.world.segment(SEGMENT)["state"] == "closed"
    assert maintenance(svc)["closure_state"] == "requested"
    assert request(svc, ROUTE) is None
    clock.advance(seconds=5)
    finish(hub, svc, CLOSURE, "T2", approved)
    route_request = request(svc, ROUTE)
    poll(hub, svc, reply(svc, route_request, "task_ack", "accepted", source="T5"))
    assert maintenance(svc)["status"] == "route_requested"
    assert dispatch_count(svc) == 0
    poll(hub, svc, reply(svc, route_request, "task_status", "completed", route(), source="T5"))
    assert maintenance(svc)["status"] == "crew_en_route"
    assert dispatch_count(svc) == 1


def test_route_can_arrive_before_closure_confirmation_and_duplicate_events_do_not_redispatch(workflow):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    mr = maintenance(svc)
    assert svc.world.segment(SEGMENT)["state"] == "open"
    assert mr["status"] == "route_assigned"
    assert svc.world.zone(mr["zone_id"])["restoration_eta"] is None
    with pytest.raises(Rejection) as hold:
        svc.w4.complete_repair(mr["request_id"])
    assert hold.value.http_status == 409
    closed = publication(svc, approved)
    poll(hub, svc, closed, closed, publication(svc, approved))
    assert maintenance(svc)["status"] == "crew_en_route"
    assert dispatch_count(svc) == 1
    assert svc.world.zone(mr["zone_id"])["restoration_eta"] is not None


def test_future_closure_survives_restart_and_activates_on_exact_boundary(workflow):
    hub, svc, restart = workflow
    starts = clock.instant() + timedelta(minutes=5, milliseconds=250)
    approved = approval(from_time=starts)
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved), publication(svc, approved))
    finish(hub, svc, ROUTE, "T5", route())
    assert svc.db.scalar("SELECT COUNT(*) FROM pending_road_states") == 1
    svc.db.conn.close()
    svc = restart()
    clock.advance(minutes=5, milliseconds=249)
    poll(hub, svc)
    assert svc.world.segment(SEGMENT)["state"] == "open"
    assert maintenance(svc)["status"] == "route_assigned"
    assert dispatch_count(svc) == 0
    clock.advance(milliseconds=1)
    poll(hub, svc)
    assert svc.world.segment(SEGMENT)["state"] == "closed"
    assert maintenance(svc)["status"] == "crew_en_route"
    assert dispatch_count(svc) == 1
    assert svc.db.scalar("SELECT COUNT(*) FROM pending_road_states") == 0


@pytest.mark.parametrize("mismatch", ["approval_ref", "effective_from", "road_state_version"])
def test_unrelated_or_stale_road_state_cannot_authorize_dispatch(workflow, mismatch):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    other = {"approval_ref": "APR-OTHER", "effective_from": clock.iso(clock.now() - timedelta(seconds=1)),
             "road_state_version": 3}
    poll(hub, svc, publication(svc, {**approved, mismatch: other[mismatch]}))
    assert dispatch_count(svc) == 0
    assert maintenance(svc)["closure_state"] != "closed"
    poll(hub, svc, publication(svc, approved))
    assert dispatch_count(svc) == 0
    road = svc.world.segment(SEGMENT)
    assert road[mismatch] == other[mismatch]


def test_catchup_does_not_dispatch_on_closure_superseded_by_reopening(workflow):
    hub, svc, _ = workflow
    starts = clock.now() + timedelta(minutes=2)
    approved = approval(from_time=starts)
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route())
    reopened = {"segment_id": SEGMENT, "road_state_version": 3, "approval_ref": approved["approval_ref"],
                "effective_from": clock.iso(starts + timedelta(minutes=1))}
    poll(hub, svc, publication(svc, reopened, closed=False), publication(svc, approved))
    clock.advance(minutes=3)
    poll(hub, svc)
    assert svc.world.segment(SEGMENT)["state"] == "open"
    assert svc.world.segment(SEGMENT)["road_state_version"] == 3
    assert maintenance(svc)["status"] == "route_unavailable"
    assert dispatch_count(svc) == 0


@pytest.mark.parametrize("version", [1, 3])
def test_route_version_must_match_effective_closure(workflow, version):
    hub, svc, _ = workflow
    approved = approval()
    finish(hub, svc, CLOSURE, "T2", approved)
    finish(hub, svc, ROUTE, "T5", route(version=version, valid_until=clock.now() + timedelta(minutes=1)))
    poll(hub, svc, publication(svc, approved))
    assert maintenance(svc)["closure_state"] == "closed"
    assert dispatch_count(svc) == 0
    clock.advance(minutes=1)
    poll(hub, svc)
    assert maintenance(svc)["status"] == "route_unavailable"
    assert maintenance(svc)["reason_code"] == "STALE_DATA"


def test_late_route_at_closure_expiry_holds_dispatch_and_requests_t2_reopening(workflow):
    hub, svc, _ = workflow
    approved = approval(until=clock.now() + timedelta(minutes=2))
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved), reply(svc, request(svc, ROUTE), "task_ack", "accepted", source="T5"))
    clock.advance(minutes=2)
    poll(hub, svc, reply(svc, request(svc, ROUTE), "task_status", "completed", route(), source="T5"))
    mr = maintenance(svc)
    assert mr["status"] == "route_unavailable" and mr["reason_code"] == "STALE_DATA"
    assert dispatch_count(svc) == 0
    assert svc.w4.check_closure_expiry() == [mr["request_id"]]
    assert request(svc, REOPEN) is not None
    assert svc.world.segment(SEGMENT)["state"] == "closed"
    assert svc.w4.check_closure_expiry() == []


def test_newer_closure_cannot_be_reopened_under_a_previous_approval(workflow):
    hub, svc, _ = workflow
    approved = approval(until=clock.now() + timedelta(minutes=2))
    finish(hub, svc, CLOSURE, "T2", approved)
    poll(hub, svc, publication(svc, approved))
    finish(hub, svc, ROUTE, "T5", route())
    newer = {**approved, "road_state_version": 3, "approval_ref": "APR-NEW",
             "effective_until": clock.iso(clock.now() + timedelta(minutes=5))}
    poll(hub, svc, publication(svc, newer))
    clock.advance(minutes=2)
    assert svc.w4.check_closure_expiry() == []
    assert request(svc, REOPEN) is None
    assert maintenance(svc)["closure_state"] == "superseded"
    assert svc.world.segment(SEGMENT)["approval_ref"] == "APR-NEW"
    assert dispatch_count(svc) == 1
