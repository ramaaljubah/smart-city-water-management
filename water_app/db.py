"""SQLite persistence: infrastructure, readings, incidents, tasks and the message log."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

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
CREATE TABLE IF NOT EXISTS readings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, asset_id TEXT, zone_id TEXT,
  values_json TEXT, observed_at TEXT, valid_until TEXT, source_ref TEXT);
CREATE TABLE IF NOT EXISTS consumption (
  id INTEGER PRIMARY KEY AUTOINCREMENT, zone_id TEXT, volume_m3 REAL,
  window_start TEXT, window_end TEXT, source_ref TEXT, data_kind TEXT);
CREATE TABLE IF NOT EXISTS energy_status (
  facility_id TEXT PRIMARY KEY, asset_id TEXT, supply_state TEXT, backup_state TEXT,
  available_kw REAL, observed_at TEXT, valid_until TEXT, source_ref TEXT, message_id TEXT);
CREATE TABLE IF NOT EXISTS incidents (
  incident_id TEXT PRIMARY KEY, kind TEXT, asset_id TEXT, zone_id TEXT, severity TEXT,
  status TEXT, location TEXT, detected_by TEXT, correlation_id TEXT, detail TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS maintenance_requests (
  request_id TEXT PRIMARY KEY, incident_id TEXT, asset_id TEXT, zone_id TEXT, segment_id TEXT,
  status TEXT, closure_state TEXT, road_state_version INTEGER, approval_ref TEXT,
  effective_until TEXT, route TEXT, reason_code TEXT, correlation_id TEXT, timeline TEXT,
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS reports (
  report_id TEXT PRIMARY KEY, origin TEXT, category TEXT, zone_id TEXT, asset_id TEXT,
  description TEXT, status TEXT, classification TEXT, reason_code TEXT, evidence TEXT,
  source_ref TEXT, task_id TEXT, created_at TEXT, updated_at TEXT);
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
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS agent_activity (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, counterpart TEXT, action TEXT,
  summary TEXT, status TEXT, correlation_id TEXT, incident_id TEXT, message_id TEXT, created_at TEXT);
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
"""

JSON_COLUMNS = {"polygon", "center", "geometry", "location", "values_json", "detail", "route", "timeline",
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

    def reset(self) -> None:
        with self.lock:
            tables = [r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            for t in tables:
                self.conn.execute(f"DELETE FROM {t}")
            self.conn.execute("DELETE FROM sqlite_sequence") if "sqlite_sequence" in [
                r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")] else None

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
