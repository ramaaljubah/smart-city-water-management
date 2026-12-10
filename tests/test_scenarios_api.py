"""The seven assigned V3.0 §10 scenarios (positive + negative) and the REST API."""
import pytest

from water_app.scenarios import SCENARIOS


@pytest.mark.parametrize("variant", ["positive", "negative"])
@pytest.mark.parametrize("scenario_id", list(SCENARIOS))
def test_scenario(client, scenario_id, variant):
    r = client.post(f"/api/scenarios/{scenario_id}/run", params={"variant": variant})
    assert r.status_code == 200
    body = r.json()
    failed = [c for c in body["checks"] if not c["passed"]]
    assert body["passed"], failed
    assert body["evidence"].startswith("local-mock")


def test_health(client):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["module_id"] == "water" and h["schema_version"] == "3.0"
    assert [a["agent_id"] for a in h["agents"]] == ["water.pressure-flow", "water.water-quality",
                                                     "water.distribution-load", "water.maintenance-dispatch",
                                                     "water.citizen-support"]


def test_state_and_integrations(client):
    client.post("/api/scenarios/SCN-water-road-01/run")
    s = client.get("/api/state").json()
    assert len(s["zones"]) == 4 and len(s["agents"]) == 5 and s["maintenance"]
    links = client.get("/api/integrations").json()["links"]
    assert {lk["relationship_id"] for lk in links} == {"R03", "R22", "R14", "R19", "R20", "R21"}
    r03 = [lk for lk in links if lk["key"] == "transportation.road.closure.request"][0]
    assert r03["task_states"] == {"completed": 1} and r03["evidence"] == "local-mock"


def test_citizen_portal_api(client):
    r = client.post("/api/citizen/reports", json={"category": "no_water", "zone_id": "ZONE-DEMO-02",
                                                  "description": "no water since morning"})
    assert r.status_code == 201
    rid = r.json()["report_id"]
    assert client.get(f"/api/citizen/reports/{rid}").json()["status"] in ("not_confirmed", "verified", "under_review")
    bad = client.post("/api/citizen/reports", json={"category": "leak", "zone_id": "ZONE-DEMO-02", "email": "x@y.z"})
    assert bad.status_code == 400
    assert "zones" in client.get("/api/citizen/status").json()


def test_sensor_api_triggers_agents(client):
    for _ in range(2):
        client.post("/api/sensors/pressure-flow", json={"asset_id": "PIPE-DEMO-04", "pressure_kpa": 150, "flow_lps": 20})
    assert client.get("/api/incidents").json()[0]["asset_id"] == "PIPE-DEMO-04"
    agents = {a["agent_id"]: a for a in client.get("/api/agents").json()}
    assert agents["water.maintenance-dispatch"]["counters"]["sent"] > 0
    assert client.post("/api/sensors/pressure-flow", json={"asset_id": "NOPE", "pressure_kpa": 1, "flow_lps": 1}).status_code == 400


def test_unknown_scenario_404(client):
    assert client.post("/api/scenarios/SCN-nope/run").status_code == 404
