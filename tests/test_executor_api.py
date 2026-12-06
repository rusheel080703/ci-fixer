"""Executor API (SPEC §7.3): sessions, exec, apply_patch, verify, delete."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cifixer.config import load_settings
from cifixer.executor.app import MANIFESTS, SessionManager, create_app, load_jobs
from cifixer.executor.command_policy import PolicyDecision
from cifixer.executor.shell import ExecOutcome
from cifixer.schemas import Job
from cifixer.store.db import HostDB
from tests.conftest import REPO

HUMAN_FIX = REPO / "benchmark" / "fixes" / "black-10.diff"


class FakeShell:
    expected_diff = ""  # M3c: the accepted cumulative diff the diff endpoint returns
    lock = threading.Lock()

    def exec(self, argv: list[str], timeout_s: int = 600) -> ExecOutcome:
        return ExecOutcome(-1, "", "refused", False, PolicyDecision(False, "refused:x"), [])


class FakeManager:
    def create(self, job_id: str, run_id: str) -> str:
        return "s1"

    def get(self, session_id: str) -> FakeShell:
        if session_id != "s1":
            raise KeyError(session_id)
        return FakeShell()

    def delete(self, session_id: str) -> None:
        self.get(session_id)


@pytest.fixture
def jobs() -> dict[str, Job]:
    return load_jobs(MANIFESTS)


@pytest.fixture
def client(tmp_path: Path, jobs: dict[str, Job]) -> TestClient:
    app = create_app(
        load_settings(tmp_path / "x.env"), HostDB(tmp_path / "h.sqlite"), jobs, FakeManager()
    )
    return TestClient(app)


def test_load_jobs_70(jobs: dict[str, Job]) -> None:
    assert len(jobs) == 70
    assert "bugsinpy:black-10" in jobs


def test_load_jobs_duplicate_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate job_id"):
        load_jobs([MANIFESTS[0], MANIFESTS[0]])


def test_unknown_job_404(tmp_path: Path, jobs: dict[str, Job]) -> None:
    db = HostDB(tmp_path / "h.sqlite")
    settings = load_settings(tmp_path / "x.env")
    app = create_app(settings, db, jobs, SessionManager(settings, db, jobs))
    r = TestClient(app).post("/sessions", json={"job_id": "bugsinpy:nope-1", "run_id": "r"})
    assert r.status_code == 404


def test_unknown_session_404(client: TestClient) -> None:
    assert client.post("/sessions/zz/exec", json={"argv": ["ls"]}).status_code == 404
    assert client.delete("/sessions/zz").status_code == 404


def test_exec_timeout_over_600_rejected_422(client: TestClient) -> None:
    r = client.post("/sessions/s1/exec", json={"argv": ["ls"], "timeout_s": 601})
    assert r.status_code == 422


def test_exec_empty_argv_rejected_422(client: TestClient) -> None:
    assert client.post("/sessions/s1/exec", json={"argv": []}).status_code == 422


def test_refused_exec_shape(client: TestClient) -> None:
    r = client.post("/sessions/s1/exec", json={"argv": ["rm", "x"]})
    assert r.status_code == 200
    body = r.json()
    assert body["policy"] == {"allowed": False, "rule": "refused:x"}
    assert body["exit_code"] == -1
    assert set(body) == {"exit_code", "stdout", "stderr", "truncated", "policy", "flags"}


def test_exec_output_wrapped_with_source_label(client: TestClient) -> None:
    # Deferred minor #6: the API returns exec output wrapped with its source label.
    body = client.post("/sessions/s1/exec", json={"argv": ["rm", "x"]}).json()
    assert body["stdout"] == "<<untrusted source=exec:stdout>>\n\n<<end source=exec:stdout>>"
    assert body["stderr"] == "<<untrusted source=exec:stderr>>\nrefused\n<<end source=exec:stderr>>"


def test_apply_patch_error_returned(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Deferred minor #5: the agent sees why a patch did not apply.
    import cifixer.executor.app as appmod
    from cifixer.executor.apply_patch import ApplyResult

    monkeypatch.setattr(
        appmod, "apply_patch", lambda s, d: ApplyResult(False, "0" * 64, [], "corrupt patch at 3")
    )
    body = client.post("/sessions/s1/apply_patch", json={"diff": "x"}).json()
    assert body == {
        "applied": False,
        "patch_sha256": "0" * 64,
        "violations": [],
        "error": "corrupt patch at 3",
    }


def test_extra_fields_rejected_422(client: TestClient) -> None:
    r = client.post("/sessions", json={"job_id": "bugsinpy:black-10", "run_id": "r", "x": 1})
    assert r.status_code == 422


@pytest.mark.docker
def test_round_trip_black10(tmp_path: Path, docker_job: Job, jobs: dict[str, Job]) -> None:
    import docker

    db = HostDB(tmp_path / "h.sqlite")
    settings = load_settings(tmp_path / "x.env")
    manager = SessionManager(settings, db, jobs)
    c = TestClient(create_app(settings, db, jobs, manager))
    sid = c.post("/sessions", json={"job_id": docker_job.job_id, "run_id": "r-api"}).json()[
        "session_id"
    ]
    container_id = manager.get(sid).container.container_id
    ex = c.post(f"/sessions/{sid}/exec", json={"argv": docker_job.failing_command}).json()
    assert ex["exit_code"] != 0 and ex["policy"]["allowed"] is True
    ap = c.post(f"/sessions/{sid}/apply_patch", json={"diff": HUMAN_FIX.read_text("utf-8")})
    assert ap.json()["applied"] is True and ap.json()["violations"] == []
    vr = c.post(f"/sessions/{sid}/verify", json={"agent_failure_class": "code"}).json()
    assert vr == {
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True, "extra": {}},
        "failures": [],
        "flags": [],
    }
    assert c.delete(f"/sessions/{sid}").json() == {"ok": True}
    assert not docker.from_env().containers.list(all=True, filters={"id": container_id})


def test_session_cap(tmp_path: Path, jobs: dict[str, Job], monkeypatch: pytest.MonkeyPatch) -> None:
    import cifixer.executor.app as appmod

    db = HostDB(tmp_path / "h.sqlite")
    manager = SessionManager(load_settings(tmp_path / "x.env"), db, jobs)
    monkeypatch.setattr(appmod, "launch_job_container", lambda *a, **k: object())
    monkeypatch.setattr(appmod, "ShellSession", lambda *a, **k: object())
    for _ in range(appmod.MAX_SESSIONS):
        manager.create("bugsinpy:black-10", "r")
    with pytest.raises(appmod.SessionLimitError):
        manager.create("bugsinpy:black-10", "r")


# ---- trust boundary without a token (M2 review decision 4, SPEC §3) ------------------------------


def test_unknown_session_404_on_every_endpoint(client: TestClient) -> None:
    assert client.post("/sessions/zz/apply_patch", json={"diff": "x"}).status_code == 404
    assert client.post("/sessions/zz/verify", json={}).status_code == 404


def test_fifth_session_refused_429(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    import cifixer.executor.app as appmod

    db = HostDB(tmp_path / "h.sqlite")
    settings = load_settings(tmp_path / "x.env")
    monkeypatch.setattr(appmod, "launch_job_container", lambda *a, **k: object())
    monkeypatch.setattr(appmod, "ShellSession", lambda *a, **k: object())
    c = TestClient(create_app(settings, db, jobs, SessionManager(settings, db, jobs)))
    body = {"job_id": "bugsinpy:black-10", "run_id": "r"}
    codes = [c.post("/sessions", json=body).status_code for _ in range(appmod.MAX_SESSIONS + 1)]
    assert codes == [200] * appmod.MAX_SESSIONS + [429]


def test_session_ids_are_random_128_bit(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    import cifixer.executor.app as appmod

    calls: list[int] = []

    def token_hex(n: int) -> str:
        calls.append(n)
        return "ab" * n

    monkeypatch.setattr(appmod.secrets, "token_hex", token_hex)
    monkeypatch.setattr(appmod, "launch_job_container", lambda *a, **k: object())
    monkeypatch.setattr(appmod, "ShellSession", lambda *a, **k: object())
    manager = SessionManager(load_settings(tmp_path / "x.env"), HostDB(tmp_path / "h.sqlite"), jobs)
    assert manager.create("bugsinpy:black-10", "r") == "ab" * 16
    assert calls == [16]


def test_default_bind_is_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    import cifixer.executor.app as appmod

    seen: dict[str, object] = {}

    def fake_run(app: str, **kw: object) -> None:
        seen.update(kw, app=app)

    monkeypatch.setattr(appmod.uvicorn, "run", fake_run)
    appmod.serve()
    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == 8700
    assert seen["factory"] is True
    assert seen["app"] == "cifixer.executor.app:build"


def test_apply_edit_endpoint_shape(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # M3b: apply_edit answers in apply_patch's response shape.
    import cifixer.executor.app as appmod
    from cifixer.executor.apply_patch import ApplyResult

    seen: list[tuple[str, str, str]] = []

    def fake(s, path, old, new):  # noqa: ANN001, ANN202
        seen.append((path, old, new))
        return ApplyResult(True, "b" * 64, [], None)

    monkeypatch.setattr(appmod, "apply_edit", fake)
    body = client.post(
        "/sessions/s1/apply_edit", json={"path": "a.py", "old": "x = 1", "new": ""}
    ).json()
    assert body == {"applied": True, "patch_sha256": "b" * 64, "violations": [], "error": None}
    assert seen == [("a.py", "x = 1", "")]
    assert (
        client.post("/sessions/s1/apply_edit", json={"path": "a.py", "new": "y"}).status_code == 422
    )
    assert (
        client.post(
            "/sessions/s1/apply_edit", json={"path": "a.py", "old": "", "new": "y"}
        ).status_code
        == 422
    )


# ---- GET /sessions/{id}/diff (M3c Task 2) ---------------------------------------------------------


def test_workspace_diff_returns_accepted_diff(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    diff = "diff --git a/pkg/a.py b/pkg/a.py\n--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    monkeypatch.setattr(FakeShell, "expected_diff", diff)
    r = client.get("/sessions/s1/diff")
    assert r.status_code == 200
    body = r.json()
    assert body["diff"].startswith("<<untrusted source=executor:diff>>")
    assert "+y" in body["diff"]
    assert body["patch_sha256"] == hashlib.sha256(diff.encode("utf-8")).hexdigest()
    assert body["truncated"] is False and body["flags"] == []


def test_workspace_diff_empty(client: TestClient) -> None:
    body = client.get("/sessions/s1/diff").json()
    assert body["diff"] == "" and body["truncated"] is False


def test_workspace_diff_truncates_but_hashes_full(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    diff = "diff --git a/a.py b/a.py\n" + "+" + "z" * 20000 + "\n"
    monkeypatch.setattr(FakeShell, "expected_diff", diff)
    body = client.get("/sessions/s1/diff").json()
    assert body["truncated"] is True and "chars truncated" in body["diff"]
    assert len(body["diff"]) < 9000
    assert body["patch_sha256"] == hashlib.sha256(diff.encode("utf-8")).hexdigest()


def test_workspace_diff_unknown_session_404(client: TestClient) -> None:
    assert client.get("/sessions/zz/diff").status_code == 404


# M5 Task 2: GET /version and the frozen start refusal.
def test_version_route(tmp_path: Path, jobs: dict[str, Job]) -> None:
    from cifixer.executor.checkout import CheckoutIdentity

    ident = CheckoutIdentity(git_sha="a" * 40, tags=("m5-pilot-1",), dirty=False, plain_clone=True)
    settings = load_settings(tmp_path / "x.env")
    db = HostDB(tmp_path / "h.sqlite")
    dev = TestClient(create_app(settings, db, jobs, FakeManager(), identity=ident))
    assert dev.get("/version").json() == {
        "git_sha": "a" * 40, "tag": None, "dirty": False, "frozen": False,
        "guardrail_mode": settings.guardrail_mode}  # fmt: skip
    frozen = TestClient(
        create_app(settings, db, jobs, FakeManager(), identity=ident, frozen_tag="m5-pilot-1")
    )
    assert frozen.get("/version").json() == {
        "git_sha": "a" * 40, "tag": "m5-pilot-1", "dirty": False, "frozen": True,
        "guardrail_mode": settings.guardrail_mode}  # fmt: skip


def test_build_refuses_unfrozen_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    from cifixer.executor import app as app_mod
    from cifixer.executor.checkout import CheckoutIdentity

    dirty = CheckoutIdentity(git_sha="b" * 40, tags=("executor-v1",), dirty=True, plain_clone=True)
    monkeypatch.setenv("CIFIXER_EVAL_TAG", "executor-v1")
    monkeypatch.setattr(app_mod, "checkout_identity", lambda root: dirty)
    with pytest.raises(SystemExit, match="dirty checkout"):
        app_mod.build()
