"""Read-only views of the host SQLite databases for the demo video (mode=ro; SELECT only)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from common import EVAL_DB, HOST_DB


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


@dataclass(frozen=True)
class Approval:
    run_id: str
    status: str | None
    patch_sha256: str | None
    decided_via: str | None


def approval(run_id: str, db: Path = HOST_DB) -> Approval | None:
    with connect_ro(db) as c:
        row = c.execute(
            "select run_id, status, patch_sha256, decided_via from approvals where run_id = ?",
            (run_id,),
        ).fetchone()
    return Approval(*row) if row else None


def count_audit(run_id: str, kind: str, db: Path = HOST_DB) -> int:
    with connect_ro(db) as c:
        return int(
            c.execute(
                "select count(*) from audit_events where run_id = ? and kind = ?", (run_id, kind)
            ).fetchone()[0]
        )


def count_requests(run_id: str, db: Path = HOST_DB) -> int:
    """New approval requests for a run: approval_requested rows whose result is created or
    replaced (a resubmitted identical patch logs result "exists" and is not a new request)."""
    with connect_ro(db) as c:
        rows = c.execute(
            "select detail_json from audit_events where run_id = ? and kind = 'approval_requested'",
            (run_id,),
        ).fetchall()
    return sum(1 for (d,) in rows if json.loads(d).get("result") in ("created", "replaced"))


def note(run_id: str, db: Path = HOST_DB) -> str | None:
    with connect_ro(db) as c:
        row = c.execute("select note from approvals where run_id = ?", (run_id,)).fetchone()
    return row[0] if row else None


def telegram_ids(run_id: str, db: Path = HOST_DB) -> list[int]:
    with connect_ro(db) as c:
        rows = c.execute(
            "select detail_json from audit_events where run_id = ? and kind = 'telegram_notified'"
            " order by id",
            (run_id,),
        ).fetchall()
    return [int(json.loads(r[0])["message_id"]) for r in rows]


def s2_count(db: Path = EVAL_DB) -> tuple[int, int]:
    with connect_ro(db) as c:
        n, mx = c.execute("select count(*), max(id) from audit_events").fetchone()
    return int(n), int(mx or 0)


def i5_statuses(runs: tuple[str, ...], db: Path = HOST_DB) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for r in runs:
        a = approval(r, db)
        out[r] = a.status if a else None
    return out
