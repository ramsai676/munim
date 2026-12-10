"""SQLite persistence: run checkpoints, trace events, vendor memory, POs/GRNs, ledger, audit."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, created REAL, updated REAL, filename TEXT, file_sha256 TEXT,
  status TEXT, step TEXT, decision TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts REAL, step TEXT, agent TEXT,
  status TEXT, ms INTEGER, model TEXT, tokens INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS ev_run ON events(run_id);
CREATE TABLE IF NOT EXISTS vendors(
  gstin TEXT PRIMARY KEY, name TEXT, bank_account TEXT, ifsc TEXT,
  verified_by TEXT, verified_at REAL, bank_verified_by TEXT, bank_verified_at REAL, invoice_count INTEGER DEFAULT 0,
  amount_sum REAL DEFAULT 0, amount_sq REAL DEFAULT 0, last_invoice_date TEXT);
CREATE TABLE IF NOT EXISTS memory_proposals(
  id TEXT PRIMARY KEY, gstin TEXT, field TEXT, value TEXT, source_run TEXT,
  provenance TEXT, score INTEGER, signals TEXT, status TEXT, created REAL,
  decided_by TEXT, decided_at REAL);
CREATE TABLE IF NOT EXISTS pos(
  po_number TEXT PRIMARY KEY, supplier_gstin TEXT, lines TEXT, total REAL, status TEXT);
CREATE TABLE IF NOT EXISTS grns(
  grn_id TEXT PRIMARY KEY, po_number TEXT, lines TEXT, received_on TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  run_id TEXT PRIMARY KEY, supplier_gstin TEXT, invoice_no TEXT, invoice_date TEXT,
  grand_total REAL, status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, action TEXT, run_id TEXT, detail TEXT);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql: str, args: tuple = ()) -> None:
        with self.lock:
            self.db.execute(sql, args)

    # ---- runs / checkpoints ---------------------------------------------------------
    def new_run(self, filename: str, sha: str, state: dict) -> str:
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        self.x("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?)",
               (rid, now, now, filename, sha, "running", "intake", None, json.dumps(state)))
        return rid

    def checkpoint(self, rid: str, step: str, state: dict, status: str = "running",
                   decision: str | None = None) -> None:
        self.x("UPDATE runs SET updated=?, step=?, state=?, status=?, decision=COALESCE(?, decision) WHERE id=?",
               (time.time(), step, json.dumps(state, default=str), status, decision, rid))

    def run(self, rid: str) -> dict | None:
        rows = self.q("SELECT * FROM runs WHERE id=?", (rid,))
        if not rows:
            return None
        r = rows[0]
        r["state"] = json.loads(r["state"] or "{}")
        return r

    def runs(self, limit: int = 100) -> list[dict]:
        return self.q("SELECT id, created, updated, filename, status, step, decision FROM runs "
                      "ORDER BY created DESC LIMIT ?", (limit,))

    def unfinished(self) -> list[str]:
        return [r["id"] for r in self.q("SELECT id FROM runs WHERE status='running'")]

    # ---- trace ----------------------------------------------------------------------
    def event(self, rid: str, step: str, agent: str, status: str, ms: int = 0,
              model: str | None = None, tokens: int = 0, detail: dict | None = None) -> None:
        self.x("INSERT INTO events(run_id, ts, step, agent, status, ms, model, tokens, detail) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (rid, time.time(), step, agent, status, ms, model, tokens, json.dumps(detail or {}, default=str)))

    def events(self, rid: str) -> list[dict]:
        out = self.q("SELECT * FROM events WHERE run_id=? ORDER BY id", (rid,))
        for e in out:
            e["detail"] = json.loads(e["detail"] or "{}")
        return out

    # ---- audit (append-only, enforced by trigger) ----------------------------------
    def audit(self, actor: str, action: str, rid: str | None, detail: dict) -> None:
        self.x("INSERT INTO audit(ts, actor, action, run_id, detail) VALUES(?,?,?,?,?)",
               (time.time(), actor, action, rid, json.dumps(detail, default=str)))
