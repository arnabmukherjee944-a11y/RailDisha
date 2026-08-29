"""Lightweight persistence for *application* state only.

Explicitly NOT a copy of the railway dataset: stations, trains, schedules and
geometry stay with their external sources. What lives here is what the
controller and the system produce - sessions, optimiser runs, decisions and how
they were dispositioned, scenarios, KPI snapshots and the audit trail.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from .config import DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, section_id TEXT NOT NULL, created_at REAL NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS opt_runs (
    id TEXT PRIMARY KEY, section_id TEXT NOT NULL, created_at REAL NOT NULL,
    now_min INTEGER, horizon_min INTEGER, status TEXT, objective REAL,
    solve_seconds REAL, trains INTEGER, decisions INTEGER,
    kpis TEXT, baseline_kpis TEXT, stats TEXT, scenario_id TEXT);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY, opt_run_id TEXT NOT NULL, section_id TEXT NOT NULL,
    created_at REAL NOT NULL, expires_at REAL, kind TEXT, train_id TEXT,
    train_number TEXT, at_station TEXT, until_min INTEGER, minutes INTEGER,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
    decided_at REAL, decided_by TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS ix_dec_run ON decisions(opt_run_id);
CREATE INDEX IF NOT EXISTS ix_dec_status ON decisions(section_id, status);

CREATE TABLE IF NOT EXISTS scenarios (
    id TEXT PRIMARY KEY, section_id TEXT NOT NULL, name TEXT,
    created_at REAL NOT NULL, spec TEXT NOT NULL, result TEXT,
    applied INTEGER NOT NULL DEFAULT 0, applied_at REAL);

CREATE TABLE IF NOT EXISTS kpi_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, section_id TEXT NOT NULL,
    created_at REAL NOT NULL, clock_min REAL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_kpi_sec ON kpi_snapshots(section_id, created_at);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL,
    section_id TEXT, actor TEXT NOT NULL, action TEXT NOT NULL,
    subject TEXT, detail TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS ix_audit_sec ON audit(section_id, created_at);
"""


class Database:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- primitives -------------------------------------------------------- #
    def execute(self, sql: str, args: Iterable = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur

    def query(self, sql: str, args: Iterable = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(args))]

    # -- audit ------------------------------------------------------------- #
    def audit(self, actor: str, action: str, section_id: str | None = None,
              subject: str | None = None, **detail) -> None:
        self.execute(
            "INSERT INTO audit(created_at, section_id, actor, action, subject, detail)"
            " VALUES (?,?,?,?,?,?)",
            (time.time(), section_id, actor, action, subject, json.dumps(detail)))

    def audit_log(self, section_id: str | None = None, limit: int = 200
                  ) -> list[dict[str, Any]]:
        if section_id:
            rows = self.query(
                "SELECT * FROM audit WHERE section_id=? ORDER BY id DESC LIMIT ?",
                (section_id, limit))
        else:
            rows = self.query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["detail"] = json.loads(r["detail"])
        return rows

    # -- optimiser runs & decisions ---------------------------------------- #
    def save_opt_run(self, run_id: str, section_id: str, result, scenario_id=None
                     ) -> None:
        self.execute(
            "INSERT OR REPLACE INTO opt_runs(id, section_id, created_at, now_min,"
            " horizon_min, status, objective, solve_seconds, trains, decisions,"
            " kpis, baseline_kpis, stats, scenario_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, section_id, time.time(), result.now_min, result.horizon_min,
             result.status,
             None if result.objective_value is None
             else float(result.objective_value),
             result.solve_seconds, len(result.plans), len(result.decisions),
             json.dumps(result.kpis), json.dumps(result.baseline_kpis),
             json.dumps(result.stats), scenario_id))

    def save_decisions(self, run_id: str, section_id: str, decisions,
                       ttl_s: float = 300.0) -> list[str]:
        now = time.time()
        ids = []
        for d in decisions:
            did = f"{run_id}:{d.id}"
            ids.append(did)
            self.execute(
                "INSERT OR REPLACE INTO decisions(id, opt_run_id, section_id,"
                " created_at, expires_at, kind, train_id, train_number, at_station,"
                " until_min, minutes, payload, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING')",
                (did, run_id, section_id, now, now + ttl_s, d.kind, d.train_id,
                 d.train_number, d.at_station, d.until_min, d.minutes,
                 json.dumps(d.to_dict())))
        return ids

    def pending_decisions(self, section_id: str) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT * FROM decisions WHERE section_id=? AND status='PENDING'"
            " ORDER BY until_min", (section_id,))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    def set_decision_status(self, decision_id: str, status: str, actor: str,
                            note: str = "") -> bool:
        cur = self.execute(
            "UPDATE decisions SET status=?, decided_at=?, decided_by=?, note=?"
            " WHERE id=? AND status='PENDING'",
            (status, time.time(), actor, note, decision_id))
        return cur.rowcount > 0

    def expire_decisions(self) -> int:
        cur = self.execute(
            "UPDATE decisions SET status='EXPIRED', decided_at=?"
            " WHERE status='PENDING' AND expires_at < ?", (time.time(), time.time()))
        return cur.rowcount

    def decision_history(self, section_id: str, limit: int = 200
                         ) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT * FROM decisions WHERE section_id=? ORDER BY created_at DESC"
            " LIMIT ?", (section_id, limit))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    # -- scenarios --------------------------------------------------------- #
    def save_scenario(self, section_id: str, name: str, spec: dict,
                      result: dict | None = None) -> str:
        sid = f"S{uuid.uuid4().hex[:10]}"
        self.execute(
            "INSERT INTO scenarios(id, section_id, name, created_at, spec, result)"
            " VALUES (?,?,?,?,?,?)",
            (sid, section_id, name, time.time(), json.dumps(spec),
             json.dumps(result) if result else None))
        return sid

    def update_scenario(self, sid: str, result: dict | None = None,
                        applied: bool | None = None) -> None:
        if result is not None:
            self.execute("UPDATE scenarios SET result=? WHERE id=?",
                         (json.dumps(result), sid))
        if applied is not None:
            self.execute("UPDATE scenarios SET applied=?, applied_at=? WHERE id=?",
                         (1 if applied else 0, time.time(), sid))

    def get_scenario(self, sid: str) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM scenarios WHERE id=?", (sid,))
        if not rows:
            return None
        r = rows[0]
        r["spec"] = json.loads(r["spec"])
        r["result"] = json.loads(r["result"]) if r["result"] else None
        return r

    def list_scenarios(self, section_id: str | None = None) -> list[dict[str, Any]]:
        rows = (self.query("SELECT id, section_id, name, created_at, applied,"
                           " applied_at FROM scenarios WHERE section_id=?"
                           " ORDER BY created_at DESC", (section_id,))
                if section_id else
                self.query("SELECT id, section_id, name, created_at, applied,"
                           " applied_at FROM scenarios ORDER BY created_at DESC"))
        return rows

    # -- kpis -------------------------------------------------------------- #
    def save_kpi(self, section_id: str, clock_min: float, payload: dict) -> None:
        self.execute(
            "INSERT INTO kpi_snapshots(section_id, created_at, clock_min, payload)"
            " VALUES (?,?,?,?)",
            (section_id, time.time(), clock_min, json.dumps(payload)))

    def kpi_history(self, section_id: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT created_at, clock_min, payload FROM kpi_snapshots"
            " WHERE section_id=? ORDER BY id DESC LIMIT ?", (section_id, limit))
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return list(reversed(rows))
