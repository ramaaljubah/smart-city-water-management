"""Water's Hub connectivity against controlled V3.0 responses."""
import json
import threading
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import envelope
from water_app.clock import clock, parse_time
from water_app.config import settings
from water_app.main import create_app
from water_app.service import WaterService


WATER_IDS = [
    "water.pressure-flow", "water.water-quality", "water.distribution-load",
    "water.maintenance-dispatch", "water.citizen-support",
]


class FakeHub:
    def __init__(self):
        self.posts = []
        self.registrations = {}
        self.registration_failure = None
        self.registration_error_status = None
        self.items = []
        self.next_cursor = "water:1/+"
        self.since = []
        self.poll_status = 200
        self.incident_status = 201
        self.incident_body = {"incident_id": "INC-20261210-9182"}
        self.reject_result = False
        self.task_request_status = 202
        self.synced = threading.Event()

    def request(self, request):
        assert request.headers["X-API-Key"] == "test-outbound-scope"
        path = request.url.path
        if request.method == "GET":
            assert path == "/v1/events"
            self.since.append(request.url.params["since"])
            self.synced.set()
            return httpx.Response(self.poll_status, json={"items": self.items, "next_cursor": self.next_cursor})

        record = json.loads(request.content)
        self.posts.append((path, record))
        if path == "/v1/agents":
            agent_id = record["agent_id"]
            if agent_id == self.registration_failure:
                self.synced.set()
                if self.registration_error_status is not None:
                    return httpx.Response(self.registration_error_status)
                return httpx.Response(200, json={"agent_id": WATER_IDS[0], "registered": True})
            self.registrations[agent_id] = record
            return httpx.Response(200, json={"agent_id": agent_id, "registered": True})
        if path == "/v1/incidents":
            return httpx.Response(self.incident_status, json=self.incident_body)
        assert path == "/v1/events"
        if self.reject_result and record["message_type"] == "task_status":
            return httpx.Response(503)
        if record["message_type"] == "task_request" and self.task_request_status != 202:
            return httpx.Response(self.task_request_status)
        return httpx.Response(202, json={"accepted": True, "message_id": record["message_id"]})


@pytest.fixture
def fake_hub(monkeypatch):
    hub = FakeHub()
    monkeypatch.setattr(settings, "hub_url", "https://water-hub.test")
    monkeypatch.setattr(settings, "hub_api_key", "test-outbound-scope")
    monkeypatch.setattr(settings, "hub_poll_seconds", 0.01)

    def make_service(db_path=":memory:"):
        client = httpx.Client(transport=httpx.MockTransport(hub.request))
        return WaterService(db_path=str(db_path), mode="hub", hub_client=client)

    return hub, make_service


def ready(client):
    for _ in range(100):
        response = client.get("/health")
        if response.status_code == 200:
            return response.json()
        time.sleep(0.01)
    pytest.fail("Water did not become ready")


def supply_event(svc, facility):
    return envelope(svc, source="E1", key="energy.supply.status", message_type="event",
                    payload={"facility_id": facility, "supply_state": "available", "backup_state": "unavailable",
                             "available_kw": 15, "observed_at": clock.iso(),
                             "valid_until": clock.iso(clock.now() + timedelta(minutes=10)),
                             "source_ref": "FIX-POWER-03"})


def hydrant_task(svc):
    return envelope(svc, source="C3", key="water.hydrant.assess",
                    payload={"incident_point": {"lat": 31.53, "lon": 35.1}, "radius_m": 200},
                    scenario_id="SCN-building-fire", incident_id="INC-20261210-2371")


def test_startup_registers_five_agents_idempotently(fake_hub, tmp_path):
    hub, make_service = fake_hub
    database = tmp_path / "water.db"
    for starts in (1, 2):
        svc = make_service(database)
        assert all(not agent["hub_registered"] for agent in svc.health()["agents"])
        with TestClient(create_app(svc)) as client:
            health = ready(client)
            assert health["status"] == "ok" and health["version"] == health["schema_version"] == "3.0"
            assert parse_time(health["time"]).utcoffset() is not None
            assert [agent["agent_id"] for agent in health["agents"]] == WATER_IDS
            agents = client.get("/api/agents").json()
            assert all(agent["local_initialized"] and agent["hub_registered"] and agent["registered"] for agent in agents)
            records = list(hub.registrations.values())
            assert svc.transport.register_agents(records)
            assert svc.transport.register_agents(records)
            assert [path for path, _ in hub.posts].count("/v1/agents") == starts * 5
        svc.db.conn.close()
    assert list(hub.registrations) == WATER_IDS
    for record in hub.registrations.values():
        assert set(record) == {"agent_id", "module_id", "display_name", "role"}
        assert record["module_id"] == "water" and record["display_name"] and record["role"]


@pytest.mark.parametrize("registration_error_status", [503, None], ids=["http-error", "wrong-agent-confirmation"])
def test_registration_failure_is_visible_and_retried(fake_hub, registration_error_status):
    hub, make_service = fake_hub
    hub.registration_failure = WATER_IDS[-1]
    hub.registration_error_status = registration_error_status
    svc = make_service()
    with TestClient(create_app(svc)) as client:
        assert hub.synced.wait(2)
        response = client.get("/health")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "degraded" and body["version"] == "3.0"
        assert body["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert body["error"]["details"] == {}
        assert body["transport"]["last_error"].startswith("POST /v1/agents")
        assert all(agent["hub_registered"] for agent in body["agents"][:-1])
        assert body["agents"][-1]["local_initialized"] and not body["agents"][-1]["hub_registered"]
        assert hub.since == []
        hub.registration_failure = None
        assert ready(client)["agents"][-1]["hub_registered"]
    for agent_id in WATER_IDS[:-1]:
        assert sum(record["agent_id"] == agent_id for path, record in hub.posts if path == "/v1/agents") == 1


def test_poll_failure_makes_initialized_module_unavailable(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    with TestClient(create_app(svc)) as client:
        ready(client)
        hub.poll_status = 503
        for _ in range(100):
            response = client.get("/health")
            if response.status_code == 503:
                break
            time.sleep(0.01)
        assert response.status_code == 503
        assert response.json()["transport"]["polling_ready"] is False
        assert all(agent["hub_registered"] for agent in response.json()["agents"])
        hub.poll_status = 200
        assert ready(client)["transport"]["polling_ready"]


def test_health_reports_missing_configuration_and_database_failure(monkeypatch):
    monkeypatch.setattr(settings, "hub_url", "")
    monkeypatch.setattr(settings, "hub_api_key", "")
    hub = WaterService(db_path=":memory:", mode="hub")
    with TestClient(create_app(hub)) as client:
        assert client.get("/health").status_code == 503
        assert client.get("/health").json()["transport"]["cursor"] == "0"
        assert client.get("/health").json()["agents"][0]["hub_registered"] is False
    mock = WaterService(db_path=":memory:", mode="mock")
    with TestClient(create_app(mock)) as client:
        assert client.get("/health").status_code == 200
        mock.db.conn.close()
        unavailable = client.get("/health")
        assert unavailable.status_code == 503 and unavailable.json()["database"] is False


@pytest.mark.parametrize(("path", "reading", "scenario", "status_code"), [
    ("pressure-flow", {"asset_id": "PIPE-DEMO-01", "pressure_kpa": 200, "flow_lps": 18}, "SCN-water-road-01", 201),
    ("quality", {"asset_id": "PIPE-DEMO-01", "values": {"turbidity_ntu": 8}}, "SCN-water-quality", 200),
])
def test_hub_issued_incident_id_follows_workflow(fake_hub, path, reading, scenario, status_code):
    hub, make_service = fake_hub
    hub.incident_status = status_code
    svc = make_service()
    client = TestClient(create_app(svc))
    if path == "pressure-flow":
        assert client.post(f"/api/sensors/{path}", json=reading).json()["status"] == "suspected"
    result = client.post(f"/api/sensors/{path}", json=reading)
    assert result.status_code == 200
    incident_id = hub.incident_body["incident_id"]
    assert result.json()["incident_id"] == incident_id
    assert svc.world.open_incident("leak" if path == "pressure-flow" else "quality")["incident_id"] == incident_id
    request_path, request = hub.posts[0]
    assert request_path == "/v1/incidents" and request["scenario_id"] == scenario
    assert request["correlation_id"] == result.json()["correlation_id"]
    downstream = [payload for route, payload in hub.posts if route == "/v1/events"]
    assert downstream and {env["incident_id"] for env in downstream} == {incident_id}
    assert {env["scenario_id"] for env in downstream} == {scenario}
    assert {env["correlation_id"] for env in downstream} == {request["correlation_id"]}
    assert svc.db.scalar("SELECT incident_id FROM messages WHERE channel='incident'") == incident_id
    if path == "pressure-flow":
        assert svc.w4.requests()[0]["incident_id"] == incident_id
        assert {task["incident_id"] for task in client.get("/api/tasks").json()} == {incident_id}


@pytest.mark.parametrize(("status", "body"), [(503, {}), (201, {"incident_id": "local-looking-id"})])
def test_incident_creation_failure_does_not_start_a_fake_workflow(fake_hub, status, body):
    hub, make_service = fake_hub
    hub.incident_status, hub.incident_body = status, body
    svc = make_service()
    client = TestClient(create_app(svc))
    response = client.post("/api/sensors/quality", json={"asset_id": "PIPE-DEMO-01", "values": {"turbidity_ntu": 8}})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert client.get("/api/incidents").json() == []
    assert svc.db.scalar("SELECT accepted FROM messages WHERE channel='incident'") == 0
    assert [route for route, _ in hub.posts] == ["/v1/incidents"]


def test_opaque_poll_cursor_persists_across_restarts(fake_hub, tmp_path):
    hub, make_service = fake_hub
    database = tmp_path / "water.db"
    svc = make_service(database)
    hub.items = [supply_event(svc, "FAC-DEMO-03")]
    assert svc.transport.poll_once() == 1
    cursor = hub.next_cursor
    svc.db.conn.close()
    svc = make_service(database)
    assert svc.transport.status()["cursor"] == cursor
    hub.items = []
    hub.next_cursor = "000007"
    assert svc.transport.poll_once() == 0
    svc.db.conn.close()
    svc = make_service(database)
    assert svc.transport.poll_once() == 0
    assert hub.since == ["0", cursor, "000007"]
    assert svc.w3.energy_state("FAC-DEMO-03")[0] == "valid"
    svc.db.conn.close()


def test_failed_batch_retries_at_same_cursor_without_repeating_successes(fake_hub, tmp_path, monkeypatch):
    hub, make_service = fake_hub
    database = tmp_path / "water.db"
    svc = make_service(database)
    assert svc.transport.poll_once() == 0
    checkpoint = hub.next_cursor
    hub.next_cursor = "water:2"
    first = supply_event(svc, "FAC-DEMO-03")
    failed = supply_event(svc, "FAC-DEMO-04")
    hub.items = [first, failed]
    dispatch = svc.w3.on_supply_status

    def fail_after_write(env):
        dispatch(env)
        if env["message_id"] == failed["message_id"]:
            raise RuntimeError("test handler failed after writing")

    monkeypatch.setitem(svc.adapter.handlers, ("event", "energy.supply.status"), fail_after_write)
    assert svc.transport.poll_once() == 1
    assert svc.transport.cursor == checkpoint and "INTERNAL_ERROR" in svc.transport.last_error
    assert svc.w3.energy_state("FAC-DEMO-04")[0] == "unknown"
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE accepted=1 AND direction='in'") == 1

    svc.db.conn.close()
    svc = make_service(database)
    assert svc.transport.poll_once() == 2
    assert hub.since == ["0", checkpoint, checkpoint]
    assert svc.transport.cursor == "water:2"
    assert svc.w3.energy_state("FAC-DEMO-04")[0] == "valid"
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE accepted=1 AND direction='in'") == 2
    svc.db.conn.close()


def test_invalid_batch_or_conflicting_message_never_advances_cursor(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    event = supply_event(svc, "FAC-DEMO-03")
    hub.items = [event]
    assert svc.transport.poll_once() == 1
    checkpoint = svc.transport.cursor
    hub.next_cursor = 42
    assert svc.transport.poll_once() == 0
    assert "next_cursor" in svc.transport.last_error and svc.transport.cursor == checkpoint
    hub.next_cursor = "water:new"
    hub.items = [{**event, "payload": {**event["payload"], "available_kw": 1}}]
    assert svc.transport.poll_once() == 0
    assert "CONFLICT" in svc.transport.last_error and svc.transport.cursor == checkpoint
    assert svc.w3.energy_state("FAC-DEMO-03")[1]["available_kw"] == 15
    invalid = supply_event(svc, "FAC-DEMO-04")
    del invalid["payload"]["available_kw"]
    hub.items = [invalid]
    assert svc.transport.poll_once() == 0
    assert "INVALID_INPUT" in svc.transport.last_error and svc.transport.cursor == checkpoint
    assert svc.w3.energy_state("FAC-DEMO-04")[0] == "unknown"


def test_failed_reply_delivery_survives_restart_with_the_same_message_id(fake_hub, tmp_path):
    hub, make_service = fake_hub
    database = tmp_path / "water.db"
    svc = make_service(database)
    hub.items = [hydrant_task(svc)]
    hub.reject_result = True
    assert svc.transport.poll_once() == 1
    assert svc.transport.cursor == "0" and svc.db.scalar("SELECT COUNT(*) FROM hub_outbox") == 1
    svc.db.conn.close()
    hub.reject_result = False
    svc = make_service(database)
    clock.advance(seconds=2)
    assert svc.transport.poll_once() == 1 and svc.transport.cursor == hub.next_cursor
    replies = [record for path, record in hub.posts if path == "/v1/events" and record["message_type"].startswith("task_")]
    assert [record["message_type"] for record in replies] == ["task_ack", "task_status", "task_status"]
    assert replies[1] == replies[2]
    assert {record["scenario_id"] for record in replies} == {"SCN-building-fire"}
    assert svc.db.scalar("SELECT COUNT(*) FROM hub_outbox") == 0
    svc.db.conn.close()
    clock.reset()


def test_official_webhook_is_optional_and_uses_a_separate_key(fake_hub, monkeypatch):
    _, make_service = fake_hub
    svc = make_service()
    client = TestClient(create_app(svc))
    event = supply_event(svc, "FAC-DEMO-03")
    monkeypatch.setattr(settings, "hub_webhook_api_key", "")
    assert client.post("/v1/webhook", json=event).status_code == 404
    monkeypatch.setattr(settings, "inbound_api_keys", ["test-legacy-scope"])
    monkeypatch.setattr(settings, "hub_webhook_api_key", "test-delivery-scope")
    for wrong_key in ("test-outbound-scope", "test-legacy-scope"):
        response = client.post("/v1/webhook", json=event, headers={"X-API-Key": wrong_key})
        assert response.status_code == 401 and response.json()["error"]["code"] == "UNAUTHORIZED"
    headers = {"X-API-Key": "test-delivery-scope"}
    assert client.post("/v1/events", json=event, headers=headers).status_code == 401
    malformed = client.post("/v1/webhook", content="{", headers=headers)
    assert malformed.status_code == 400 and malformed.json()["error"]["code"] == "INVALID_MESSAGE"
    for _ in range(2):
        received = client.post("/v1/webhook", json=event, headers=headers)
        assert received.status_code == 200 and received.json() == {"message_id": event["message_id"], "received": True}
    conflicting = client.post("/v1/webhook", json={**event, "scenario_id": "SCN-pump-capacity"}, headers=headers)
    assert conflicting.status_code == 409
    assert conflicting.json()["error"]["message_id"] == event["message_id"]
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE accepted=1 AND direction='in'") == 1


def test_failed_webhook_is_retriable_through_polling(fake_hub, monkeypatch):
    hub, make_service = fake_hub
    svc = make_service()
    client = TestClient(create_app(svc))
    monkeypatch.setattr(settings, "hub_webhook_api_key", "test-delivery-scope")
    event = supply_event(svc, "FAC-DEMO-03")
    dispatch = svc.w3.on_supply_status

    def fail_after_write(env):
        dispatch(env)
        raise RuntimeError("test handler failed after writing")

    monkeypatch.setitem(svc.adapter.handlers, ("event", "energy.supply.status"), fail_after_write)
    response = client.post("/v1/webhook", json=event, headers={"X-API-Key": "test-delivery-scope"})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "received" not in response.json()
    assert svc.w3.energy_state("FAC-DEMO-03")[0] == "unknown"
    assert svc.db.scalar("SELECT COUNT(*) FROM messages WHERE accepted=1 AND direction='in'") == 0
    monkeypatch.setitem(svc.adapter.handlers, ("event", "energy.supply.status"), dispatch)
    hub.items = [event]
    assert svc.transport.poll_once() == 1
    assert svc.w3.energy_state("FAC-DEMO-03")[0] == "valid"


def test_hub_simulation_reset_cannot_clear_delivery_state(fake_hub):
    hub, make_service = fake_hub
    svc = make_service()
    assert svc.transport.poll_once() == 0
    client = TestClient(create_app(svc))
    assert client.post("/api/simulation/reset").status_code == 409
    assert client.post("/api/scenarios/SCN-water-road-01/run").status_code == 409
    assert svc.db.scalar("SELECT cursor FROM hub_poll_state") == hub.next_cursor


@pytest.mark.parametrize(("case", "status"), [("success", "completed"), ("unavailable", "route_unavailable")])
def test_management_cases_remain_offline(case, status, monkeypatch):
    monkeypatch.setattr(settings, "hub_url", "")
    monkeypatch.setattr(settings, "hub_api_key", "")
    svc = WaterService(db_path=":memory:", mode="mock")
    with TestClient(create_app(svc)) as client:
        path = Path(__file__).resolve().parents[1] / "docs" / "scenario_cases" / f"scenario_{case}.json"
        response = client.post("/api/scenario-cases/run", content=path.read_bytes(),
                               headers={"Content-Type": "application/json"})
        assert response.status_code == 200 and response.json()["passed"]
        assert response.json()["maintenance"]["status"] == status
        assert response.json()["maintenance"]["incident_id"] == "INC-20261210-W001"
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert all(agent["local_initialized"] and not agent["hub_registered"] for agent in health["agents"])
    clock.reset()
