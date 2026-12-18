"""SQLite persistence: infrastructure, readings, incidents, tasks and the message log."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

ENERGY_STATUS = """
CREATE TABLE IF NOT EXISTS energy_status (
  facility_id TEXT NOT NULL, asset_id TEXT, supply_state TEXT, backup_state TEXT,
  available_kw REAL, observed_at TEXT, valid_until TEXT, source_ref TEXT, message_id TEXT);
"""
ENERGY_SCOPE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS ix_energy_scope ON energy_status(facility_id, COALESCE(asset_id, ''))
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
  zone_id TEXT PRIMARY KEY, name TEXT, polygon TEXT, center TEXT,
  available_m3 REAL, quality_state TEXT, service_state TEXT, restoration_eta TEXT,
  availability_observed_at TEXT, availability_valid_until TEXT);
CREATE TABLE IF NOT EXISTS pipes (
  asset_id TEXT PRIMARY KEY, zone_id TEXT, geometry TEXT, segment_id TEXT,
  baseline_kpa REAL, baseline_lps REAL, diameter_mm INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS tanks (
  tank_id TEXT PRIMARY KEY, zone_id TEXT, location TEXT, capacity_m3 REAL, level_m3 REAL);
CREATE TABLE IF NOT EXISTS hydrants (
  hydrant_id TEXT PRIMARY KEY, zone_id TEXT, location TEXT, dedicated INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS pumps (
  asset_id TEXT PRIMARY KEY, facility_id TEXT, zone_id TEXT, location TEXT, rated_kw REAL);
CREATE TABLE IF NOT EXISTS road_segments (
  segment_id TEXT PRIMARY KEY, geometry TEXT, state TEXT, road_state_version INTEGER,
  approval_ref TEXT, effective_from TEXT, effective_until TEXT);
CREATE TABLE IF NOT EXISTS pending_road_states (
  segment_id TEXT NOT NULL, road_state_version INTEGER NOT NULL, envelope TEXT NOT NULL,
  PRIMARY KEY (segment_id, road_state_version));
CREATE TABLE IF NOT EXISTS readings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, asset_id TEXT, zone_id TEXT,
  values_json TEXT, observed_at TEXT, valid_until TEXT, source_ref TEXT,
  independent_quality INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS observation_keys (
  kind TEXT NOT NULL, asset_id TEXT NOT NULL, identity TEXT NOT NULL, reading_id INTEGER NOT NULL,
  PRIMARY KEY(kind, asset_id, identity));
CREATE TABLE IF NOT EXISTS consumption (
  id INTEGER PRIMARY KEY AUTOINCREMENT, zone_id TEXT, volume_m3 REAL,
  window_start TEXT, window_end TEXT, source_ref TEXT, data_kind TEXT);
CREATE TABLE IF NOT EXISTS incidents (
  incident_id TEXT PRIMARY KEY, kind TEXT, asset_id TEXT, zone_id TEXT, severity TEXT,
  status TEXT, location TEXT, detected_by TEXT, correlation_id TEXT, detail TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS zone_distribution (
  zone_id TEXT PRIMARY KEY, assessment_id TEXT, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_requests (
  request_id TEXT PRIMARY KEY, incident_id TEXT, asset_id TEXT, zone_id TEXT, segment_id TEXT,
  status TEXT, closure_state TEXT, road_state_version INTEGER, approval_ref TEXT,
  effective_until TEXT, route TEXT, reason_code TEXT, correlation_id TEXT, timeline TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS reports (
  report_id TEXT PRIMARY KEY, origin TEXT, category TEXT, zone_id TEXT, asset_id TEXT,
  description TEXT, status TEXT, classification TEXT, reason_code TEXT, evidence TEXT,
  source_ref TEXT, task_id TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS workflow_jobs (
  message_id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
  agent TEXT NOT NULL, zone_id TEXT, asset_id TEXT, envelope TEXT NOT NULL, context TEXT NOT NULL,
  state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, last_error TEXT,
  resolution_status TEXT NOT NULL DEFAULT 'pending');
CREATE INDEX IF NOT EXISTS ix_workflow_open ON workflow_jobs(scope, state, kind);
CREATE UNIQUE INDEX IF NOT EXISTS ix_workflow_incident ON workflow_jobs(agent, asset_id)
  WHERE kind='incident' AND state!='completed';
CREATE TABLE IF NOT EXISTS messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT, direction TEXT, channel TEXT,
  relationship_id TEXT, msg_key TEXT, message_type TEXT, status TEXT,
  source_agent_id TEXT, target TEXT, correlation_id TEXT, task_id TEXT, incident_id TEXT,
  origin TEXT, accepted INTEGER, errors TEXT, envelope TEXT, created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_messages_id ON messages(message_id, direction);
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY, relationship_id TEXT, task_type TEXT, role TEXT,
  water_agent TEXT, counterpart TEXT, state TEXT, reason_code TEXT, correlation_id TEXT,
  incident_id TEXT, request TEXT, ack TEXT, result TEXT, context TEXT,
  created_at TEXT, updated_at TEXT, resolution_status TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS agent_activity (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, counterpart TEXT, action TEXT,
  summary TEXT, status TEXT, correlation_id TEXT, incident_id TEXT, message_id TEXT, created_at TEXT,
  related_message_id TEXT, task_id TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, decision TEXT, reason TEXT,
  context TEXT, correlation_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS partner_inbox (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, partner TEXT, message_id TEXT, msg_key TEXT,
  outcome TEXT, detail TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS service_notices (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, zone_id TEXT, kind TEXT, message TEXT, service_state TEXT,
  restoration_eta TEXT, incident_id TEXT, source_agent TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS scenario_runs (
  run_id TEXT PRIMARY KEY, scenario_id TEXT, variant TEXT, passed INTEGER, checks TEXT,
  correlation_id TEXT, started_at TEXT, finished_at TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS hub_poll_state (
  hub_url TEXT PRIMARY KEY, cursor TEXT NOT NULL, protocol TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_road_batch_pending (
  hub_url TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS hub_outbox (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, hub_url TEXT NOT NULL,
  message_id TEXT NOT NULL UNIQUE, envelope TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_delivery_attempts (
  message_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL, last_attempt_at TEXT,
  next_attempt_at TEXT, http_status INTEGER, outcome TEXT NOT NULL,
  resolution_status TEXT NOT NULL DEFAULT 'pending', retry_slot INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS hub_event_outbox (
  message_id TEXT PRIMARY KEY, hub_url TEXT NOT NULL, envelope TEXT NOT NULL,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, retry_slot INTEGER NOT NULL DEFAULT 0,
  queued_at TEXT NOT NULL, last_attempt_at TEXT, next_attempt_at TEXT, accepted_at TEXT,
  http_status INTEGER, last_failure_reason TEXT, last_failure_at TEXT,
  resolution_status TEXT NOT NULL DEFAULT 'pending');
CREATE INDEX IF NOT EXISTS ix_hub_event_outbox_status ON hub_event_outbox(hub_url, status);
"""

JSON_COLUMNS = {"observation_fields", "polygon", "center", "geometry", "location", "values_json", "detail", "route", "timeline",
                "evidence", "errors", "envelope", "request", "ack", "result", "context", "checks"}


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.conn.executescript(SCHEMA)
        with self.transaction():
            reading_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(readings)")}
            if "observed_utc" not in reading_columns:
                self.conn.execute("ALTER TABLE readings ADD COLUMN observed_utc TEXT")
            self.conn.execute("CREATE INDEX IF NOT EXISTS ix_sensor_time ON readings(kind, asset_id, observed_utc, id)")
            if "observation_fields" not in reading_columns:
                self.conn.execute("ALTER TABLE readings ADD COLUMN observation_fields TEXT")
            if "independent_quality" not in reading_columns:
                # Older quality rows merged samples without recording individual observation times.
                self.conn.execute("ALTER TABLE readings ADD COLUMN independent_quality INTEGER NOT NULL DEFAULT 0")
            if any(row["pk"] for row in self.conn.execute("PRAGMA table_info(energy_status)")):
                self.conn.execute("ALTER TABLE energy_status RENAME TO energy_status_legacy")
                self.conn.execute(ENERGY_STATUS)
                self.conn.execute("INSERT INTO energy_status SELECT * FROM energy_status_legacy WHERE facility_id IS NOT NULL")
                self.conn.execute("DROP TABLE energy_status_legacy")
            self.conn.execute(ENERGY_STATUS)
            self.conn.execute(ENERGY_SCOPE_INDEX)
            # Local recovery annotations are additive and do not alter V3.0 envelopes.
            for table, field, declaration in (("workflow_jobs", "resolution_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                              ("hub_delivery_attempts", "resolution_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                              ("hub_event_outbox", "resolution_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                              ("tasks", "resolution_status", "TEXT NOT NULL DEFAULT 'pending'"),
                                              ("hub_delivery_attempts", "retry_slot", "INTEGER NOT NULL DEFAULT 0")):
                columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                if field not in columns:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} {declaration}")
            self.conn.execute("UPDATE hub_event_outbox SET resolution_status='confirmed' WHERE status='accepted'")
            self.conn.execute("UPDATE hub_event_outbox SET resolution_status='failed' WHERE status='failed' AND http_status BETWEEN 400 AND 499 AND http_status NOT IN (408, 429)")
            self.conn.execute("UPDATE hub_event_outbox SET resolution_status='reconciliation_required' WHERE status='failed' AND resolution_status='pending'")
            self.conn.execute("UPDATE hub_delivery_attempts SET resolution_status='confirmed' WHERE outcome='sent'")
            self.conn.execute("UPDATE hub_delivery_attempts SET resolution_status='reconciliation_required' WHERE outcome='failed' AND (http_status IS NULL OR http_status=503)")
            self.conn.execute("UPDATE hub_delivery_attempts SET resolution_status='failed' WHERE outcome='failed' AND http_status BETWEEN 400 AND 499 AND http_status NOT IN (408, 429)")
            activity_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(agent_activity)")}
            for field in ("related_message_id", "task_id"):
                if field not in activity_columns:
                    self.conn.execute(f"ALTER TABLE agent_activity ADD COLUMN {field} TEXT")
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_activity_startup ON agent_activity(agent_id) "
                              "WHERE action='startup'")
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_activity_received "
                              "ON agent_activity(agent_id, related_message_id, status) WHERE related_message_id IS NOT NULL")
            # Older releases queued platform activity and some events in the reply outbox.
            self.conn.execute("""INSERT OR IGNORE INTO hub_event_outbox (message_id, hub_url, envelope, status, queued_at)
                SELECT message_id, hub_url, envelope, 'queued', json_extract(envelope, '$.timestamp')
                FROM hub_outbox WHERE json_extract(envelope, '$.message_type') IN ('event', 'agent_activity')""")
            self.conn.execute("DELETE FROM hub_outbox WHERE json_extract(envelope, '$.message_type') IN ('event', 'agent_activity')")

    def reset(self) -> None:
        with self.lock:
            tables = [r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            for t in tables:
                self.conn.execute(f"DELETE FROM {t}")
            self.conn.execute("DELETE FROM sqlite_sequence") if "sqlite_sequence" in [
                r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")] else None

    @contextmanager
    def transaction(self):
        with self.lock:
            if self.conn.in_transaction:
                yield
                return
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    @staticmethod
    def _enc(row: dict) -> dict:
        return {k: (json.dumps(v, ensure_ascii=False) if k in JSON_COLUMNS and v is not None else v) for k, v in row.items()}

    @staticmethod
    def _dec(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        out = dict(row)
        for k, v in out.items():
            if k in JSON_COLUMNS and isinstance(v, str):
                try:
                    out[k] = json.loads(v)
                except json.JSONDecodeError:
                    pass
        return out

    def insert(self, table: str, row: dict, replace: bool = False) -> int:
        row = self._enc(row)
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        with self.lock:
            cur = self.conn.execute(f"{verb} INTO {table} ({cols}) VALUES ({qs})", list(row.values()))
            return cur.lastrowid

    def update(self, table: str, key: str, key_value: Any, changes: dict) -> None:
        changes = self._enc(changes)
        sets = ", ".join(f"{k}=?" for k in changes)
        with self.lock:
            self.conn.execute(f"UPDATE {table} SET {sets} WHERE {key}=?", [*changes.values(), key_value])

    def one(self, sql: str, params: Iterable = ()) -> dict | None:
        with self.lock:
            return self._dec(self.conn.execute(sql, list(params)).fetchone())

    def all(self, sql: str, params: Iterable = ()) -> list[dict]:
        with self.lock:
            return [self._dec(r) for r in self.conn.execute(sql, list(params)).fetchall()]

    def scalar(self, sql: str, params: Iterable = ()) -> Any:
        with self.lock:
            r = self.conn.execute(sql, list(params)).fetchone()
            return r[0] if r else None

    def delete_hub_outbox_entry(self, seq: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM hub_outbox WHERE seq=?", (seq,))
