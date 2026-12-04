"""Host database (SPEC §7.4): runs, approvals and the append-only audit log (G9).

`audit_events` is append-only. SQLite triggers abort any UPDATE or DELETE on it (REPLACE too, via
recursive_triggers), and no code path issues one (tests/test_g9_audit.py checks both).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, job_id TEXT, condition TEXT,
  model_id TEXT, started_at TEXT, ended_at TEXT, stop_reason TEXT, pr_url TEXT);
CREATE TABLE IF NOT EXISTS approvals(run_id TEXT PRIMARY KEY, patch_sha256 TEXT, status TEXT,
  note TEXT, token TEXT, requested_at TEXT, decided_at TEXT, decided_via TEXT);
CREATE TABLE IF NOT EXISTS audit_events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
  run_id TEXT, actor TEXT, kind TEXT, detail_json TEXT);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
"""


@dataclass(frozen=True)
class AuditEvent:
    id: int
    ts: str
    run_id: str | None
    actor: str
    kind: str
    detail: dict


class HostDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # REPLACE deletes the conflicting row; delete triggers fire for it only with this on.
        self._conn.execute("PRAGMA recursive_triggers=ON")
        self._conn.executescript(_SCHEMA)

    def append_audit(
        self, run_id: str | None, actor: str, kind: str, detail: Mapping[str, object]
    ) -> int:
        ts = datetime.now(UTC).isoformat(timespec="milliseconds")
        payload = json.dumps(dict(detail), sort_keys=True, default=str)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO audit_events(ts, run_id, actor, kind, detail_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (ts, run_id, actor, kind, payload),
            )
            row_id = cur.lastrowid
        assert row_id is not None
        return row_id

    def audit_events(self, run_id: str | None = None, kind: str | None = None) -> list[AuditEvent]:
        sql = "SELECT id, ts, run_id, actor, kind, detail_json FROM audit_events"
        clauses: list[str] = []
        args: list[str] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            args.append(run_id)
        if kind is not None:
            clauses.append("kind = ?")
            args.append(kind)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY id", args).fetchall()
        return [AuditEvent(r[0], r[1], r[2], r[3], r[4], json.loads(r[5])) for r in rows]

    def close(self) -> None:
        self._conn.close()
