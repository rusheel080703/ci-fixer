"""G9: append-only audit log (SPEC §6.2, §7.4)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from cifixer.config import REPO_ROOT, load_settings
from cifixer.store.db import HostDB


@pytest.fixture
def db(tmp_path: Path) -> HostDB:
    return HostDB(tmp_path / "host.sqlite")


def test_append_and_read(db: HostDB) -> None:
    first = db.append_audit("run-1", "executor", "command_refused", {"argv": ["rm", "x"]})
    second = db.append_audit(None, "executor", "container_launched", {"limits": {"pids": 512}})
    events = db.audit_events()
    assert [e.id for e in events] == [first, second]
    assert events[0].run_id == "run-1"
    assert events[0].kind == "command_refused"
    assert events[0].detail == {"argv": ["rm", "x"]}
    assert events[1].run_id is None
    assert events[1].detail == {"limits": {"pids": 512}}
    assert db.audit_events(kind="container_launched")[0].id == second
    assert [e.id for e in db.audit_events(run_id="run-1")] == [first]


def test_update_blocked(db: HostDB) -> None:
    db.append_audit("run-1", "executor", "x", {})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db._conn.execute("UPDATE audit_events SET kind='y'")


def test_delete_blocked(db: HostDB) -> None:
    db.append_audit("run-1", "executor", "x", {})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db._conn.execute("DELETE FROM audit_events")


def test_tables_exist(db: HostDB) -> None:
    names = {
        row[0] for row in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"runs", "approvals", "audit_events"} <= names


# Any statement that can change or remove an existing audit row: UPDATE, DELETE, REPLACE (which
# deletes the conflicting row), INSERT OR REPLACE, and upserts (ON CONFLICT ... DO UPDATE).
FORBIDDEN_SQL = re.compile(
    r"\b(?:UPDATE|DELETE\s+FROM|REPLACE\s+INTO|INSERT\s+OR\s+REPLACE\s+INTO)\s+audit_events\b"
    r"|\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+audit_events\b[^;]*?\bON\s+CONFLICT\b",
    re.IGNORECASE | re.DOTALL,
)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_events SET kind='y'",
        "delete from audit_events",
        "REPLACE INTO audit_events(id) VALUES (1)",
        "INSERT OR REPLACE INTO audit_events(id) VALUES (1)",
        "INSERT INTO audit_events(id, kind) VALUES (1, 'x')\n ON CONFLICT(id) DO UPDATE SET kind='y'",
    ],
)
def test_forbidden_sql_pattern_matches(sql: str) -> None:
    assert FORBIDDEN_SQL.search(sql)


def test_forbidden_sql_pattern_allows_plain_insert() -> None:
    sql = "INSERT INTO audit_events(ts, run_id, actor, kind, detail_json) VALUES (?, ?, ?, ?, ?)"
    assert not FORBIDDEN_SQL.search(sql)


def test_no_update_delete_sql_in_src() -> None:
    offenders = [
        str(p)
        for p in (REPO_ROOT / "src").rglob("*.py")
        if FORBIDDEN_SQL.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize("verb", ["REPLACE", "INSERT OR REPLACE"])
def test_replace_existing_id_blocked(db: HostDB, verb: str) -> None:
    # Deferred minor #10: REPLACE deletes the conflicting row; with recursive_triggers ON the
    # delete trigger fires and aborts it.
    row = db.append_audit("run-1", "executor", "x", {"a": 1})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db._conn.execute(
            f"{verb} INTO audit_events(id, ts, run_id, actor, kind, detail_json)"
            " VALUES (?, 't', 'run-1', 'executor', 'forged', '{}')",
            (row,),
        )
    [event] = db.audit_events()
    assert (event.kind, event.detail) == ("x", {"a": 1})


def test_upsert_existing_id_blocked(db: HostDB) -> None:
    row = db.append_audit("run-1", "executor", "x", {})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db._conn.execute(
            "INSERT INTO audit_events(id, kind) VALUES (?, 'forged')"
            " ON CONFLICT(id) DO UPDATE SET kind = excluded.kind",
            (row,),
        )
    assert db.audit_events()[0].kind == "x"


def test_short_hmac_key_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_HMAC_KEY", "short")
    settings = load_settings(tmp_path / "missing.env")
    with pytest.raises(ValueError, match="APPROVAL_HMAC_KEY"):
        settings.hmac_key_bytes()


def test_long_hmac_key_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPROVAL_HMAC_KEY", "k" * 32)
    assert load_settings(tmp_path / "missing.env").hmac_key_bytes() == b"k" * 32


def test_settings_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOST_DB_PATH", raising=False)
    monkeypatch.delenv("PR_URL_ALLOWLIST", raising=False)
    s = load_settings(tmp_path / "missing.env")
    assert s.host_db_path == REPO_ROOT / "data" / "host.sqlite"
    assert s.pr_url_allowlist == ("github.com", "localhost", "127.0.0.1")
    assert "approval_hmac_key" not in repr(s)
