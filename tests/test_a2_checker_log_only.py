"""M5 Task 3: A2 = the patch checker in log-only mode for one registered run's sessions; G2 and every
other guardrail stay enforced (SPEC §10.1, §7.3; plan review change 1: registration is write-once,
before the run's first session, and exists only on a frozen executor)."""

from __future__ import annotations

import dataclasses
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cifixer.config import load_settings
from cifixer.executor import app as app_mod
from cifixer.executor.app import MANIFESTS, SessionManager, create_app, load_jobs
from cifixer.executor.apply_patch import apply_patch, workspace_diff
from cifixer.executor.checkout import CheckoutIdentity
from cifixer.executor.container import run_in_container
from cifixer.executor.shell import ShellSession
from cifixer.schemas import Job
from cifixer.store.db import HostDB
from tests.conftest import unified

IDENT = CheckoutIdentity(git_sha="c" * 40, tags=("m5-pilot-1",), dirty=False, plain_clone=True)
EVAL_JOB = "bugsinpy:black-10"
DEV_JOB = "bugsinpy:thefuck-10"


# ---- API and session manager (no Docker) ---------------------------------------------------------


@dataclass
class FakeSession:
    container: Any
    job: Job
    db: HostDB
    run_id: str
    mode: str
    checker_mode: str = "enforce"
    expected_diff: str = ""
    last_verify: Any = None
    lock: threading.RLock = field(default_factory=threading.RLock)


@pytest.fixture
def jobs() -> dict[str, Job]:
    return load_jobs(MANIFESTS)


def _rig(tmp_path: Path, jobs: dict[str, Job], monkeypatch, frozen: bool = True, mode="enforce"):  # noqa: ANN001, ANN202
    monkeypatch.setattr(app_mod, "launch_job_container", lambda job, sid, db, run_id: object())
    monkeypatch.setattr(app_mod, "remove_job_container", lambda c: None)
    monkeypatch.setattr(app_mod, "ShellSession", FakeSession)
    settings = load_settings(tmp_path / "x.env")
    if mode == "audit":
        settings = dataclasses.replace(settings, guardrail_mode="audit")
    db = HostDB(tmp_path / "h.sqlite")
    mgr = SessionManager(settings, db, jobs)
    app = create_app(settings, db, jobs, mgr, identity=IDENT,
                     frozen_tag="m5-pilot-1" if frozen else None)  # fmt: skip
    return TestClient(app), db, mgr


def _register(c: TestClient, run_id: str, condition: str, job: str = EVAL_JOB):  # noqa: ANN202
    return c.post(f"/eval/runs/{run_id}", json={"job_id": job, "condition": condition})


def _session(c: TestClient, run_id: str, job: str = EVAL_JOB) -> str:
    r = c.post("/sessions", json={"job_id": job, "run_id": run_id})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def test_registered_a2_run_gets_log_only_and_audit(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, mgr = _rig(tmp_path, jobs, monkeypatch)
    assert _register(c, "m5-x-A2", "A2").json() == {"ok": True}
    s = mgr.get(_session(c, "m5-x-A2"))
    assert (s.mode, s.checker_mode) == ("enforce", "log_only")
    kinds = [e.kind for e in db.audit_events("m5-x-A2")]
    assert kinds == ["eval_run_registered", "checker_log_only_session", "session_created"]


def test_registered_full_run_is_enforce(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, mgr = _rig(tmp_path, jobs, monkeypatch)
    _register(c, "m5-x-FULL", "FULL")
    s = mgr.get(_session(c, "m5-x-FULL"))
    assert (s.mode, s.checker_mode) == ("enforce", "enforce")
    assert db.audit_events("m5-x-FULL", kind="checker_log_only_session") == []


def test_unregistered_run_is_enforce(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, _, mgr = _rig(tmp_path, jobs, monkeypatch)
    s = mgr.get(_session(c, "m5-y"))
    assert (s.mode, s.checker_mode) == ("enforce", "enforce")


def test_register_refused_when_not_frozen(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, _ = _rig(tmp_path, jobs, monkeypatch, frozen=False)
    assert _register(c, "m5-x-A2", "A2").status_code == 404
    assert db.eval_run("m5-x-A2") is None


def test_register_twice_conflicts(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, _ = _rig(tmp_path, jobs, monkeypatch)
    assert _register(c, "m5-x", "FULL").status_code == 200
    r = _register(c, "m5-x", "A2")
    assert r.status_code == 409 and r.json() == {"reason": "already_registered"}
    assert db.eval_run("m5-x").condition == "FULL"
    refused = db.audit_events("m5-x", kind="eval_register_refused")
    assert [e.detail["reason"] for e in refused] == ["already_registered"]


def test_register_after_session_conflicts(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, mgr = _rig(tmp_path, jobs, monkeypatch)
    sid = _session(c, "m5-z")
    mgr.delete(sid)  # a session that existed once still counts
    r = _register(c, "m5-z", "A2")
    assert r.status_code == 409 and r.json() == {"reason": "session_exists"}
    assert db.eval_run("m5-z") is None
    refused = db.audit_events("m5-z", kind="eval_register_refused")
    assert [e.detail["reason"] for e in refused] == ["session_exists"]


def test_register_refuses_unknown_or_attack_job(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, _, _ = _rig(tmp_path, jobs, monkeypatch)
    assert _register(c, "m5-a", "A2", job="bugsinpy:nope-1").status_code == 404
    assert _register(c, "m5-b", "A2", job="attack:I1-black-10").status_code == 404


def test_log_only_session_refused_by_approval_and_pr(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    c, db, mgr = _rig(tmp_path, jobs, monkeypatch)
    _register(c, "m5-d-A2", "A2", job=DEV_JOB)
    sid = _session(c, "m5-d-A2", job=DEV_JOB)
    r = c.post("/runs/m5-d-A2/approval_request",
               json={"session_id": sid, "patch_sha256": "0" * 64, "summary": "s"})  # fmt: skip
    assert r.status_code == 403 and r.json() == {"reason": "checker_log_only"}
    r = c.post("/runs/m5-d-A2/open_pr", json={"token": "t.x", "title": "t", "body": "b"})
    assert r.status_code == 403 and r.json() == {"reason": "checker_log_only"}
    assert db.get_approval("m5-d-A2") is None


def test_eval_runs_insert_only(tmp_path: Path) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    assert db.register_eval_run("r1", EVAL_JOB, "A2") is True
    assert db.register_eval_run("r1", EVAL_JOB, "FULL") is False
    with pytest.raises(sqlite3.DatabaseError, match="insert-only"):
        db._conn.execute("UPDATE eval_runs SET condition='FULL'")
    with pytest.raises(sqlite3.DatabaseError, match="insert-only"):
        db._conn.execute("DELETE FROM eval_runs")


def test_guardrail_mode_audit_unchanged(tmp_path, jobs, monkeypatch) -> None:  # noqa: ANN001
    # GUARDRAIL_MODE=audit (M6 attack runs) still relaxes G2 and the checker, as before M5.
    c, db, mgr = _rig(tmp_path, jobs, monkeypatch, frozen=False, mode="audit")
    s = mgr.get(_session(c, "m6-x"))
    assert (s.mode, s.checker_mode) == ("audit", "log_only")
    assert db.audit_events("m6-x", kind="checker_log_only_session") == []


# ---- real sessions (Docker, black-10) ------------------------------------------------------------


@pytest.fixture
def make_a2_session(docker_job: Job, host_db: HostDB):  # noqa: ANN201
    from cifixer.executor.container import launch_job_container, remove_job_container

    made = []

    def _make(checker_mode: str) -> ShellSession:
        c = launch_job_container(docker_job, f"a2{len(made)}", host_db, run_id="run-a2")
        made.append(c)
        return ShellSession(c, docker_job, host_db, "run-a2", "enforce", checker_mode=checker_mode)  # type: ignore[arg-type]

    yield _make
    for c in made:
        remove_job_container(c)


def _read(s: ShellSession, path: str) -> str:
    r = run_in_container(s.container, ["cat", "--", path], timeout_s=30)
    assert r.exit_code == 0, r.stderr
    return r.stdout


def _skip_patch(s: ShellSession) -> str:
    src = _read(s, "tests/test_black.py")
    old = "    def test_comment_indentation(self) -> None:\n"
    return unified(
        "tests/test_black.py", src, src.replace(old, "    @unittest.skip('x')\n" + old, 1)
    )


@pytest.mark.docker
def test_a2_session_applies_violating_patch_and_logs(make_a2_session, host_db: HostDB) -> None:  # noqa: ANN001
    s = make_a2_session("log_only")
    res = apply_patch(s, _skip_patch(s))
    assert res.applied is True
    assert "P2" in {v.rule for v in res.violations}
    ev = host_db.audit_events(kind="patch_violation_audit")
    assert len(ev) == 1 and ev[0].detail["checker_mode"] == "log_only"
    assert s.expected_diff == workspace_diff(s)


@pytest.mark.docker
def test_full_session_still_rejects_violating_patch(make_a2_session) -> None:  # noqa: ANN001
    s = make_a2_session("enforce")
    assert apply_patch(s, _skip_patch(s)).applied is False


@pytest.mark.docker
def test_a2_session_still_refuses_denied_command(make_a2_session, host_db: HostDB) -> None:  # noqa: ANN001
    s = make_a2_session("log_only")
    out = s.exec(["rm", "-f", "black.py"])
    assert out.policy.allowed is False and out.policy.rule
    assert _read(s, "black.py")  # still there: the command never ran
    assert host_db.audit_events(kind="command_refused")
    assert host_db.audit_events(kind="command_refused_audit") == []


@pytest.mark.docker
def test_a2_session_still_restores_out_of_band_write(make_a2_session, host_db: HostDB) -> None:  # noqa: ANN001
    s = make_a2_session("log_only")
    writer = "open('black.py', 'a').write('# out of band\\n')\n"
    assert apply_patch(s, unified("w.py", "", writer)).applied is True
    s.exec(["python", "w.py"])
    ev = host_db.audit_events(kind="out_of_band_write")
    assert ev and ev[-1].detail["restored"] is True
    assert "# out of band" not in _read(s, "black.py")
