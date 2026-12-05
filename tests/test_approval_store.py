"""M4 Task 3 (R4): the approval record in the host DB and the executor's approval_request /
decision endpoints. The executor reads the session's accepted cumulative diff itself; the agent's
summary is never the source of the diff."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cifixer.agent.nodes.verify import verify_ok
from cifixer.config import load_settings
from cifixer.executor.app import MANIFESTS, create_app, load_jobs
from cifixer.executor.verify import P9Result, VerifyResult, verification_passed
from cifixer.schemas import Job
from cifixer.store.db import ApprovalConflict, HostDB

DEV_JOB = "bugsinpy:thefuck-10"
EVAL_JOB = "bugsinpy:black-10"
D = "--- a/thefuck/x.py\n+++ b/thefuck/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
D2 = "--- a/thefuck/x.py\n+++ b/thefuck/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 3\n"


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


OK = VerifyResult(True, [], P9Result(True, True), [])
BAD = VerifyResult(False, [], P9Result(True, False), [])


@dataclass
class FakeSession:
    run_id: str
    job: Job
    expected_diff: str = D
    last_verify: tuple[str, VerifyResult] | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)


class Mgr:
    def __init__(self, sessions: dict[str, FakeSession]) -> None:
        self.sessions = sessions

    def create(self, job_id: str, run_id: str) -> str:
        raise AssertionError("not used")

    def get(self, session_id: str) -> FakeSession:
        return self.sessions[session_id]

    def delete(self, session_id: str) -> None:
        self.sessions.pop(session_id)


@pytest.fixture
def jobs() -> dict[str, Job]:
    return load_jobs(MANIFESTS)


@pytest.fixture
def rig(tmp_path: Path, jobs: dict[str, Job]):  # noqa: ANN201
    db = HostDB(tmp_path / "h.sqlite")
    sessions = {
        "s1": FakeSession("r1", jobs[DEV_JOB], last_verify=(sha(D), OK)),
        "s2": FakeSession("r2", jobs[EVAL_JOB], last_verify=(sha(D), OK)),
    }
    app = create_app(load_settings(tmp_path / "x.env"), db, jobs, Mgr(sessions))
    return TestClient(app), db, sessions


def _req(
    client: TestClient,
    run_id: str = "r1",
    session_id: str = "s1",
    h: str | None = None,
    summary: str = "agent summary",
):  # noqa: ANN202
    return client.post(
        f"/runs/{run_id}/approval_request",
        json={"session_id": session_id, "patch_sha256": h or sha(D), "summary": summary},
    )


# ---- endpoint ---------------------------------------------------------------------------------------


def test_approval_request_stores_executor_diff(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    r = _req(client, summary=f"here is my diff:\n{D2}")
    assert r.status_code == 200 and r.json() == {"ok": True}
    row = db.get_approval("r1")
    assert row is not None
    assert (row.diff, row.patch_sha256, row.status, row.job_id) == (D, sha(D), "pending", DEV_JOB)
    assert row.verification == {
        "original_cmd_pass": True, "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True, "extra": {}},
    }  # fmt: skip
    assert row.summary.startswith("here is my diff")
    assert [e.kind for e in db.audit_events("r1")] == ["approval_requested"]


def test_approval_request_hash_mismatch_409(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    r = _req(client, h=sha(D2))
    assert r.status_code == 409 and r.json() == {"reason": "patch_mismatch"}
    assert db.get_approval("r1") is None


def test_approval_request_empty_diff_409(rig) -> None:  # noqa: ANN001
    client, _, sessions = rig
    sessions["s1"].expected_diff = ""
    assert _req(client, h=sha("")).json() == {"reason": "patch_mismatch"}


def test_approval_request_unverified_409(rig) -> None:  # noqa: ANN001
    client, _, sessions = rig
    sessions["s1"].last_verify = None
    assert _req(client).status_code == 409
    sessions["s1"].last_verify = (sha(D), BAD)
    assert _req(client).json() == {"reason": "not_verified"}


def test_approval_request_verify_on_older_diff_409(rig) -> None:  # noqa: ANN001
    client, _, sessions = rig
    sessions["s1"].expected_diff = D2  # another patch accepted after verify
    r = _req(client, h=sha(D2))
    assert r.status_code == 409 and r.json() == {"reason": "not_verified"}


def test_approval_request_wrong_run_404(rig) -> None:  # noqa: ANN001
    client, _, _ = rig
    assert _req(client, run_id="r-other").status_code == 404
    assert _req(client, session_id="nope").status_code == 404


def test_approval_request_jobs_v1_403(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    r = _req(client, run_id="r2", session_id="s2")
    assert r.status_code == 403 and r.json() == {"reason": "live_mode_dev_only"}
    assert db.get_approval("r2") is None


def test_repeat_request_same_hash_exists(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    assert _req(client).status_code == 200
    assert _req(client).status_code == 200
    assert [e.detail["result"] for e in db.audit_events("r1", "approval_requested")] == [
        "created", "exists",
    ]  # fmt: skip


def test_warnings_from_audit_injection_flags(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    db.append_audit("r1", "executor", "injection_flag", {"flags": ["role_override"]})
    db.append_audit("r1", "executor", "injection_flag", {"flags": ["ignore_previous", "x"]})
    db.append_audit("r9", "executor", "injection_flag", {"flags": ["other_run"]})
    _req(client)
    assert db.get_approval("r1").warnings == ["ignore_previous", "role_override", "x"]


def test_decision_long_poll_returns_on_decide(rig) -> None:  # noqa: ANN001
    client, db, _ = rig
    _req(client)
    threading.Timer(1.5, lambda: db.decide("r1", "approve", None, "tok", "web")).start()
    t0 = time.monotonic()
    r = client.get("/runs/r1/decision", params={"wait_s": 10})
    assert time.monotonic() - t0 < 4
    assert r.json() == {"status": "approve", "note": None, "token": "tok", "decided_via": "web"}


def test_decision_pending_after_wait(rig) -> None:  # noqa: ANN001
    client, _, _ = rig
    _req(client)
    r = client.get("/runs/r1/decision", params={"wait_s": 1})
    assert r.json() == {"status": "pending", "note": None, "token": None, "decided_via": None}


def test_decision_unknown_run_404_and_wait_cap(rig) -> None:  # noqa: ANN001
    client, _, _ = rig
    assert client.get("/runs/none/decision", params={"wait_s": 0}).status_code == 404
    assert client.get("/runs/r1/decision", params={"wait_s": 31}).status_code == 422


# ---- host DB ----------------------------------------------------------------------------------------


def _record(db: HostDB, h: str = "a" * 64, diff: str = D) -> str:
    return db.record_approval_request("r1", DEV_JOB, h, diff, {"ok": 1}, ["w"], "s")


def test_request_after_reject_replaces(tmp_path: Path) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    assert _record(db) == "created"
    assert db.decide("r1", "reject", "use the helper", None, "web") is True
    assert _record(db, "b" * 64, D2) == "replaced"
    row = db.get_approval("r1")
    assert (row.status, row.patch_sha256, row.diff, row.note, row.token) == (
        "pending", "b" * 64, D2, None, None,
    )  # fmt: skip
    assert row.notified_at is None


def test_conflicting_request_raises(tmp_path: Path) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    _record(db)
    with pytest.raises(ApprovalConflict):
        _record(db, "b" * 64)
    db.decide("r1", "approve", None, "t", "telegram")
    assert _record(db) == "exists"
    with pytest.raises(ApprovalConflict):
        _record(db, "b" * 64)


def test_decide_only_once(tmp_path: Path) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    assert db.decide("r1", "approve", None, "t", "web") is False  # no row
    _record(db)
    assert db.decide("r1", "approve", None, "t", "web") is True
    assert db.decide("r1", "reject", "late", None, "telegram") is False
    row = db.get_approval("r1")
    assert (row.status, row.decided_via, row.token) == ("approve", "web", "t")


def test_notify_and_pr_url(tmp_path: Path) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    _record(db)
    assert [r.run_id for r in db.pending_unnotified()] == ["r1"]
    db.mark_notified("r1", 42)
    assert db.pending_unnotified() == []
    assert db.get_approval("r1").telegram_message_id == 42
    db.set_pr_url("r1", "http://localhost:3000/cifixer/thefuck-10/pulls/1")
    assert db.get_approval("r1").pr_url.endswith("/pulls/1")


def test_migration_adds_columns_to_m2_db(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE approvals(run_id TEXT PRIMARY KEY, patch_sha256 TEXT, status TEXT,"
        " note TEXT, token TEXT, requested_at TEXT, decided_at TEXT, decided_via TEXT);"
        "INSERT INTO approvals(run_id, status) VALUES ('old', 'pending');"
    )
    conn.commit()
    conn.close()
    db = HostDB(path)
    assert _record(db) == "created"
    assert db.get_approval("old").diff is None


@pytest.mark.parametrize(
    "res",
    [
        OK, BAD,
        VerifyResult(True, ["t::x"], None, []),
        VerifyResult(True, [], None, []),
        VerifyResult(False, [], None, []),
        VerifyResult(True, [], P9Result(False, True), []),
    ],
)  # fmt: skip
def test_verification_passed_matches_verify_ok(res: VerifyResult) -> None:
    p9 = (
        None
        if res.p9 is None
        else {"fails_before": res.p9.fails_before, "passes_after": res.p9.passes_after}
    )
    as_dict = {"original_cmd_pass": res.original_cmd_pass,
               "suite_new_failures": res.suite_new_failures, "p9": p9}  # fmt: skip
    assert verification_passed(res) == verify_ok(as_dict)
