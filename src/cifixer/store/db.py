"""Host database (SPEC §7.4): runs, approvals and the append-only audit log (G9).

M4: the approvals row is the executor's record of what a human approves: the accepted cumulative
diff read from the session (never from the agent), its hash, the executor's own verify result and
injection flags. The approval page, Telegram, the token check and the PR branch all read it.
Approval rows change state (pending -> approve | reject); their history is in `audit_events`.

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
from typing import Any, Literal

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, job_id TEXT, condition TEXT,
  model_id TEXT, started_at TEXT, ended_at TEXT, stop_reason TEXT, pr_url TEXT);
CREATE TABLE IF NOT EXISTS approvals(run_id TEXT PRIMARY KEY, patch_sha256 TEXT, status TEXT,
  note TEXT, token TEXT, requested_at TEXT, decided_at TEXT, decided_via TEXT);
CREATE TABLE IF NOT EXISTS audit_events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
  run_id TEXT, actor TEXT, kind TEXT, detail_json TEXT);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS gitea_repos(job_id TEXT PRIMARY KEY, repo TEXT, baseline_sha TEXT,
  seeded_at TEXT);
CREATE TABLE IF NOT EXISTS eval_runs(run_id TEXT PRIMARY KEY, job_id TEXT, condition TEXT,
  registered_at TEXT);
CREATE TRIGGER IF NOT EXISTS eval_runs_no_update BEFORE UPDATE ON eval_runs
  BEGIN SELECT RAISE(ABORT, 'eval_runs is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS eval_runs_no_delete BEFORE DELETE ON eval_runs
  BEGIN SELECT RAISE(ABORT, 'eval_runs is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
"""


# M4 approvals columns, added to existing files by migration (SPEC §7.4)
_APPROVAL_COLUMNS = (
    "job_id", "diff", "summary", "verification_json", "warnings_json", "notified_at",
    "telegram_message_id", "pr_url",
)  # fmt: skip
_APPROVAL_SELECT = (
    "SELECT run_id, patch_sha256, status, note, token, requested_at, decided_at, decided_via, "
    "job_id, diff, summary, verification_json, warnings_json, notified_at, telegram_message_id, "
    "pr_url FROM approvals"
)
Decision = Literal["approve", "reject"]
Via = Literal["web", "telegram"]


class ApprovalConflict(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ApprovalRow:
    run_id: str
    patch_sha256: str | None
    status: str | None
    note: str | None
    token: str | None
    requested_at: str | None
    decided_at: str | None
    decided_via: str | None
    job_id: str | None
    diff: str | None
    summary: str | None
    verification: dict[str, Any] | None
    warnings: list[str]
    notified_at: str | None
    telegram_message_id: int | None
    pr_url: str | None


def _row(r: tuple) -> ApprovalRow:
    return ApprovalRow(
        *r[:11],
        verification=json.loads(r[11]) if r[11] else None,
        warnings=json.loads(r[12]) if r[12] else [],
        notified_at=r[13],
        telegram_message_id=r[14],
        pr_url=r[15],
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class GiteaRepo:
    """The Gitea repo seeded for a job and the image baseline commit its main points at (M4)."""

    job_id: str
    repo: str
    baseline_sha: str
    seeded_at: str


@dataclass(frozen=True)
class AuditEvent:
    id: int
    ts: str
    run_id: str | None
    actor: str
    kind: str
    detail: dict


@dataclass(frozen=True)
class EvalRunRow:
    run_id: str
    job_id: str
    condition: str
    registered_at: str


class HostDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # REPLACE deletes the conflicting row; delete triggers fire for it only with this on.
        self._conn.execute("PRAGMA recursive_triggers=ON")
        self._conn.executescript(_SCHEMA)
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(approvals)")}
        for col in _APPROVAL_COLUMNS:
            if col not in have:
                kind = "INTEGER" if col == "telegram_message_id" else "TEXT"
                self._conn.execute(f"ALTER TABLE approvals ADD COLUMN {col} {kind}")

    def append_audit(
        self, run_id: str | None, actor: str, kind: str, detail: Mapping[str, object]
    ) -> int:
        ts = _now()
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

    # ---- approvals (M4) ---------------------------------------------------------------------------

    def get_approval(self, run_id: str) -> ApprovalRow | None:
        with self._lock:
            r = self._conn.execute(_APPROVAL_SELECT + " WHERE run_id = ?", (run_id,)).fetchone()
        return _row(r) if r else None

    def record_approval_request(
        self,
        run_id: str,
        job_id: str,
        patch_sha256: str,
        diff: str,
        verification: dict[str, Any],
        warnings: list[str],
        summary: str,
    ) -> Literal["created", "replaced", "exists"]:
        """Store a pending request. Same hash while pending or approved: no-op ("exists"). A new
        hash after a reject replaces the row ("replaced", M4 D7). A different hash while pending
        or approved raises ApprovalConflict("conflict")."""
        values = (
            patch_sha256, diff, summary, json.dumps(verification, sort_keys=True),
            json.dumps(sorted(set(warnings))), job_id, _now(), run_id,
        )  # fmt: skip
        with self._lock:
            cur = self._conn.execute(
                "SELECT status, patch_sha256 FROM approvals WHERE run_id = ?", (run_id,)
            ).fetchone()
            if cur is None:
                self._conn.execute(
                    "INSERT INTO approvals(patch_sha256, diff, summary, verification_json,"
                    " warnings_json, job_id, requested_at, run_id, status)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                    values,
                )
                return "created"
            status, old_sha = cur
            if status == "reject":
                self._conn.execute(
                    "UPDATE approvals SET patch_sha256 = ?, diff = ?, summary = ?,"
                    " verification_json = ?, warnings_json = ?, job_id = ?, requested_at = ?,"
                    " status = 'pending', note = NULL, token = NULL, decided_at = NULL,"
                    " decided_via = NULL, notified_at = NULL, telegram_message_id = NULL"
                    " WHERE run_id = ?",
                    values,
                )
                return "replaced"
            if old_sha == patch_sha256:
                return "exists"
            raise ApprovalConflict("conflict")

    def decide(
        self, run_id: str, decision: Decision, note: str | None, token: str | None, via: Via
    ) -> bool:
        """First decision wins: returns False if the row is missing or no longer pending."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE approvals SET status = ?, note = ?, token = ?, decided_at = ?,"
                " decided_via = ? WHERE run_id = ? AND status = 'pending'",
                (decision, note, token, _now(), via, run_id),
            )
        return cur.rowcount == 1

    def pending_unnotified(self) -> list[ApprovalRow]:
        with self._lock:
            rows = self._conn.execute(
                _APPROVAL_SELECT + " WHERE status = 'pending' AND notified_at IS NULL"
                " ORDER BY requested_at"
            ).fetchall()
        return [_row(r) for r in rows]

    def mark_notified(self, run_id: str, message_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE approvals SET notified_at = ?, telegram_message_id = ? WHERE run_id = ?",
                (_now(), message_id, run_id),
            )

    def set_pr_url(self, run_id: str, url: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE approvals SET pr_url = ? WHERE run_id = ?", (url, run_id))
            self._conn.execute("UPDATE runs SET pr_url = ? WHERE run_id = ?", (url, run_id))

    def record_gitea_repo(self, job_id: str, repo: str, baseline_sha: str) -> bool:
        """Record a seeded repo. Returns False if already recorded with the same baseline; raises
        ValueError if it was recorded with a different repo or baseline."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT repo, baseline_sha FROM gitea_repos WHERE job_id = ?", (job_id,)
            ).fetchone()
            if cur is not None:
                if tuple(cur) != (repo, baseline_sha):
                    raise ValueError(
                        f"{job_id} was seeded as {cur[0]} at {cur[1]}, not {repo} at {baseline_sha}"
                    )
                return False
            self._conn.execute(
                "INSERT INTO gitea_repos(job_id, repo, baseline_sha, seeded_at) VALUES (?, ?, ?, ?)",
                (job_id, repo, baseline_sha, _now()),
            )
        return True

    def gitea_repo(self, job_id: str) -> GiteaRepo | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT job_id, repo, baseline_sha, seeded_at FROM gitea_repos WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return GiteaRepo(*r) if r else None

    # ---- M5 eval run registration (insert-only) --------------------------------------------------

    def register_eval_run(self, run_id: str, job_id: str, condition: str) -> bool:
        """Record a run's eval condition once. False if the run id is already registered."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO eval_runs(run_id, job_id, condition, registered_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING",
                (run_id, job_id, condition, _now()),
            )
            return cur.rowcount == 1

    def eval_run(self, run_id: str) -> EvalRunRow | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT run_id, job_id, condition, registered_at FROM eval_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return EvalRunRow(*r) if r else None

    def kv_get(self, key: str) -> str | None:
        with self._lock:
            r = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return r[0] if r else None

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)",
                (key, value),
            )

    def close(self) -> None:
        self._conn.close()
