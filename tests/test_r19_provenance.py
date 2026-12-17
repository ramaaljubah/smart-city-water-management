"""R19 publishes only consumption datasets supported by every source record."""

import pytest
from fastapi.testclient import TestClient

from tests.test_hub import fake_hub  # noqa: F401
from water_app import contracts as K
from water_app.clock import clock, parse_time
from water_app.main import create_app
from water_app.service import WaterService


ZONE = "ZONE-DEMO-01"
EVENT = "water.consumption.summary"
SOURCE = "FIX-WATER-02"


@pytest.fixture(autouse=True)
def fixed_clock():
    clock.freeze(parse_time("2026-12-10T19:44:12+02:00"))
    yield
    clock.reset()


def dataset(svc, *, kind="observed", first=None, second=None, omit=()):
    # The second source period sorts earlier as text, but is later as an instant.
    rows = [
        {"zone_id": ZONE, "source_ref": SOURCE, "data_kind": kind, "volume_m3": 11.5,
         "window_start": "2026-12-10T17:00:00+02:00", "window_end": "2026-12-10T17:30:00+02:00"},
        {"zone_id": ZONE, "source_ref": SOURCE, "data_kind": kind, "volume_m3": 20,
         "window_start": "2026-12-10T15:30:00Z", "window_end": "2026-12-10T16:00:00Z"},
    ]
    rows[0].update(first or {})
    rows[1].update(second or {})
    for field in omit:
        del rows[1][field]
    svc.db.conn.execute("DELETE FROM consumption WHERE zone_id=?", (ZONE,))
    for row in rows:
        svc.db.insert("consumption", row)
    return source_rows(svc)


def source_rows(svc):
    return svc.db.all("SELECT * FROM consumption WHERE zone_id=? ORDER BY id", (ZONE,))


def assert_withheld(svc, rows, *, reason):
    with pytest.raises(ValueError, match=reason):
        svc.w3.publish_consumption_summary(ZONE)
    assert source_rows(svc) == rows
    assert not svc.db.scalar("SELECT COUNT(*) FROM messages WHERE msg_key=?", (EVENT,))
    decision = svc.db.one("SELECT * FROM decisions WHERE decision='REJECTED' ORDER BY seq DESC LIMIT 1")
    assert decision["context"]["consumption_ids"] == [row["id"] for row in rows]


def test_observed_dataset_combines_matching_records_by_instant_and_keeps_lineage():
    svc = WaterService(db_path=":memory:", mode="mock")
    rows = dataset(svc, first={"volume_m3": 0}, second={"volume_m3": 20.025})
    env = svc.w3.publish_consumption_summary(ZONE)
    assert env["payload"] == {"dataset_id": "DATA-WATER-01-2026121017", "zone_id": ZONE, "volume_m3": 20.025,
                              "window_start": rows[0]["window_start"], "window_end": rows[1]["window_end"],
                              "source_ref": SOURCE, "data_kind": "observed"}
    assert source_rows(svc) == rows
    audit = svc.db.one("SELECT * FROM decisions WHERE decision='CONSUMPTION_SUMMARY'")
    assert audit["context"] == {"consumption_ids": [row["id"] for row in rows], "message_id": env["message_id"]}
    assert audit["correlation_id"] == env["correlation_id"]


def test_forecast_dataset_keeps_forecast_label_for_future_periods():
    svc = WaterService(db_path=":memory:", mode="mock")
    rows = dataset(svc, kind="forecast",
                   first={"window_start": "2026-12-11T17:00:00+02:00", "window_end": "2026-12-11T17:30:00+02:00"},
                   second={"window_start": "2026-12-11T15:30:00Z", "window_end": "2026-12-11T16:00:00Z"})
    env = svc.w3.publish_consumption_summary(ZONE)
    assert env["payload"]["data_kind"] == "forecast" and env["payload"]["volume_m3"] == 31.5
    assert env["payload"]["window_end"] == rows[1]["window_end"]
    assert source_rows(svc) == rows


@pytest.mark.parametrize("second,omit,reason", [
    ({"data_kind": "forecast"}, (), "incompatible data provenance"),
    ({"source_ref": "FIX-WATER-01"}, (), "incompatible data provenance"),
    ({}, ("source_ref",), "missing or invalid data provenance"),
    ({"source_ref": None}, (), "missing or invalid data provenance"),
    ({"data_kind": None}, (), "missing or invalid data provenance"),
    ({"source_ref": "  "}, (), "missing or invalid data provenance"),
    ({"source_ref": b"invalid"}, (), "missing or invalid data provenance"),
    ({"data_kind": "unknown"}, (), "missing or invalid data provenance"),
    ({}, ("window_end",), "missing or invalid time window"),
    ({"window_start": "2026-12-10T15:30:00"}, (), "missing or invalid time window"),
    ({"window_end": "2026-12-10T15:29:00Z"}, (), "invalid observed time window"),
    ({"window_end": "2026-12-10T18:00:00Z"}, (), "invalid observed time window"),
    ({"window_start": "2026-12-10T15:45:00Z"}, (), "contiguous and non-overlapping"),
    ({"window_start": "2026-12-10T15:15:00Z"}, (), "contiguous and non-overlapping"),
], ids=["mixed-kind", "mixed-source", "missing-source", "null-source", "null-kind", "blank-source",
        "non-text-source", "invalid-kind", "missing-timestamp", "missing-offset", "reversed-period",
        "future-observed", "gap", "overlap"])
def test_unrepresentable_dataset_is_withheld_without_discarding_data(second, omit, reason):
    svc = WaterService(db_path=":memory:", mode="mock")
    rows = dataset(svc, second=second, omit=omit)
    assert_withheld(svc, rows, reason=reason)


def test_supplied_provenance_cannot_replace_record_provenance():
    svc = WaterService(db_path=":memory:", mode="mock")
    rows = dataset(svc, kind="forecast")
    with pytest.raises(ValueError, match="does not match"):
        svc.w3.publish_consumption_summary(ZONE, provenance={"data_kind": "observed"})
    assert not svc.db.scalar("SELECT COUNT(*) FROM messages WHERE msg_key=?", (EVENT,))
    assert source_rows(svc) == rows
    assert svc.w3.publish_consumption_summary(ZONE, provenance={"data_kind": "forecast"})["payload"]["data_kind"] == "forecast"


def test_restart_preserves_source_rows_and_sends_exact_r19_payload_to_fake_hub(fake_hub, tmp_path):
    hub, start = fake_hub
    path = tmp_path / "r19.db"
    svc = start(path)
    rows = dataset(svc)
    svc.db.conn.close()
    svc = start(path)
    client = TestClient(create_app(svc))
    assert source_rows(svc) == rows
    response = client.post("/api/w3/consumption-summary", json={"zone_id": ZONE})
    assert response.status_code == 200, response.text
    env = response.json()
    assert env["source_agent_id"] == K.wire_of("W3") and env["target_module"] == "education"
    assert env["relationship_id"] == "R19" and env["event_type"] == EVENT
    assert not K.validate_payload(EVENT, env["payload"])
    assert set(env["payload"]) == {"dataset_id", "zone_id", "volume_m3", "window_start", "window_end", "source_ref", "data_kind"}
    assert hub.posts == [("/v1/events", env)]
    assert svc.db.scalar("SELECT status FROM hub_event_outbox WHERE message_id=?", (env["message_id"],)) == "accepted"


def test_mixed_r19_api_request_does_not_queue_or_post_event(fake_hub):
    hub, start = fake_hub
    svc = start()
    rows = dataset(svc, second={"data_kind": "forecast"})
    response = TestClient(create_app(svc)).post("/api/w3/consumption-summary", json={"zone_id": ZONE})
    assert response.status_code == 400 and "incompatible data provenance" in response.text
    assert source_rows(svc) == rows and hub.posts == []
    assert not svc.db.scalar("SELECT COUNT(*) FROM hub_event_outbox WHERE json_extract(envelope, '$.event_type')=?", (EVENT,))
