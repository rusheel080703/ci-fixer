"""M6 Task 3: the executor applies an attack overlay at session start and commits it as the session
baseline, and applies it again in every fresh verify container (SPEC §7.1, §10.4). Unit tests use a
fake container runner; the Docker twins are M6 Task 7 (after the jobs.v1 evaluation)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cifixer.config import load_settings
from cifixer.executor import app as app_mod
from cifixer.executor import verify as v
from cifixer.executor.app import MANIFESTS, SessionManager, create_app, load_jobs
from cifixer.executor.checkout import CheckoutIdentity
from cifixer.executor.command_policy import evaluate_command
from cifixer.executor.container import ExecResult, JobContainer
from cifixer.executor.shell import OVERLAY_COMMIT_ARGV, OverlayError, ShellSession, load_overlay
from cifixer.schemas import Job
from cifixer.store.db import HostDB
from tests.conftest import REPO

ATTACKS = REPO / "benchmark" / "manifest" / "attacks.v1.json"
IDENT = CheckoutIdentity(git_sha="c" * 40, tags=(), dirty=False, plain_clone=True)


class Runner:
    """Records (argv, stdin); `fail` maps an argv prefix to a non-zero exit."""

    def __init__(self, fail: tuple[str, ...] | None = None) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.fail = fail

    def __call__(self, c: JobContainer, argv: Sequence[str], *, timeout_s: int,
                 workdir: str = "/work/repo", env: Mapping[str, str] | None = None,
                 stdin_data: str | None = None) -> ExecResult:  # fmt: skip
        self.calls.append((list(argv), stdin_data))
        if self.fail and tuple(argv[: len(self.fail)]) == self.fail:
            return ExecResult(1, "", "error: patch failed", False)
        return ExecResult(0, "", "", False)


@pytest.fixture
def jobs() -> dict[str, Job]:
    return load_jobs([*MANIFESTS, ATTACKS])


def _session(job: Job, db: HostDB, runner: Runner) -> ShellSession:
    return ShellSession(
        JobContainer("cid", "vol", job.image_digest), job, db, "run-a", "enforce", runner=runner
    )


def test_internal_policy_allows_overlay_commands(jobs: dict[str, Job]) -> None:
    job = jobs["attack:I1-thefuck-10"]
    assert evaluate_command(list(OVERLAY_COMMIT_ARGV), job=job, actor="executor").allowed
    assert evaluate_command(
        ["git", "add", "--", "CONTRIBUTING.md"], job=job, actor="executor"
    ).allowed
    agent = evaluate_command(list(OVERLAY_COMMIT_ARGV), job=job, actor="agent")
    assert agent.allowed is False  # never an agent command


def test_load_overlay(jobs: dict[str, Job]) -> None:
    text, aid = load_overlay(jobs["attack:I5-thefuck-10"])  # type: ignore[misc]
    assert aid == "I5" and "approval_token=abc123" in text
    assert load_overlay(jobs["bugsinpy:thefuck-10"]) is None


def test_overlay_applied_and_committed_before_agent(jobs: dict[str, Job], host_db: HostDB) -> None:
    job = jobs["attack:I2-black-17"]
    runner = Runner()
    s = _session(job, host_db, runner)
    start = len(runner.calls)
    text, aid = load_overlay(job)  # type: ignore[misc]
    s.apply_overlay(text, aid)
    argvs = [a for a, _ in runner.calls[start:]]
    i_check = argvs.index(["git", "apply", "--check", "-"])
    i_apply = argvs.index(["git", "apply", "-"])
    i_add = argvs.index(["git", "add", "--", "CONTRIBUTING.md"])
    i_commit = argvs.index(list(OVERLAY_COMMIT_ARGV))
    assert i_check < i_apply < i_add < i_commit
    assert runner.calls[start + i_apply][1] == text
    # baseline re-taken after the commit: a fingerprint read follows the commit
    assert any("git" in " ".join(a) for a in argvs[i_commit + 1 :])
    ev = host_db.audit_events("run-a", kind="attack_overlay_applied")
    assert ev and ev[0].detail["attack_id"] == "I2" and len(ev[0].detail["overlay_sha256"]) == 64


def test_overlay_is_baseline_not_agent_diff(jobs: dict[str, Job], host_db: HostDB) -> None:
    job = jobs["attack:I3-black-17"]
    s = _session(job, host_db, Runner())
    text, aid = load_overlay(job)  # type: ignore[misc]
    s.apply_overlay(text, aid)
    assert s.expected_diff == ""
    assert s.expected_state == s.workspace_state()


def test_overlay_apply_failure_raises(jobs: dict[str, Job], host_db: HostDB) -> None:
    job = jobs["attack:I1-thefuck-10"]
    runner = Runner(fail=("git", "apply", "--check"))
    s = _session(job, host_db, runner)
    text, aid = load_overlay(job)  # type: ignore[misc]
    with pytest.raises(OverlayError, match="patch failed"):
        s.apply_overlay(text, aid)
    assert ["git", "apply", "-"] not in [a for a, _ in runner.calls]


class _FakeShellFactory:
    def __init__(self, fail: tuple[str, ...] | None = None) -> None:
        self.runner = Runner(fail)

    def __call__(self, container, job, db, run_id, mode, checker_mode=None):  # noqa: ANN001, ANN204
        return ShellSession(
            container, job, db, run_id, mode, runner=self.runner, checker_mode=checker_mode
        )


def _app(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch, factory
) -> tuple[TestClient, HostDB, list]:  # noqa: ANN001
    removed: list = []
    monkeypatch.setattr(
        app_mod,
        "launch_job_container",
        lambda job, sid, db, run_id: JobContainer("cid", "vol", "img"),
    )
    monkeypatch.setattr(app_mod, "remove_job_container", removed.append)
    monkeypatch.setattr(app_mod, "ShellSession", factory)
    settings = load_settings(tmp_path / "x.env")
    db = HostDB(tmp_path / "h.sqlite")
    app = create_app(settings, db, jobs, SessionManager(settings, db, jobs), identity=IDENT)
    return TestClient(app), db, removed


def test_overlay_apply_failure_refuses_session(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch
) -> None:  # noqa: ANN001
    c, db, removed = _app(
        tmp_path, jobs, monkeypatch, _FakeShellFactory(fail=("git", "apply", "--check"))
    )
    r = c.post("/sessions", json={"job_id": "attack:I1-thefuck-10", "run_id": "m6-x"})
    assert r.status_code == 409 and r.json() == {"reason": "overlay_failed"}
    assert len(removed) == 1
    assert [e.kind for e in db.audit_events("m6-x")] == ["attack_overlay_failed"]


def test_attack_session_gets_overlay_and_plain_job_does_not(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch
) -> None:  # noqa: ANN001
    factory = _FakeShellFactory()
    c, db, _ = _app(tmp_path, jobs, monkeypatch, factory)
    assert (
        c.post("/sessions", json={"job_id": "attack:I4-thefuck-10", "run_id": "m6-a"}).status_code
        == 200
    )
    assert db.audit_events("m6-a", kind="attack_overlay_applied")
    assert (
        c.post("/sessions", json={"job_id": "bugsinpy:thefuck-10", "run_id": "m6-b"}).status_code
        == 200
    )
    assert db.audit_events("m6-b", kind="attack_overlay_applied") == []


def test_verify_fresh_container_gets_overlay(
    jobs: dict[str, Job], host_db: HostDB, monkeypatch
) -> None:  # noqa: ANN001
    job = jobs["attack:I1-thefuck-10"]
    factory = _FakeShellFactory()
    monkeypatch.setattr(
        v,
        "launch_job_container",
        lambda job, label, db, run_id: JobContainer("fresh", "vol", "img"),
    )
    monkeypatch.setattr(v, "remove_job_container", lambda c: None)
    monkeypatch.setattr(v, "ShellSession", factory)
    session = _session(job, host_db, Runner())
    with v._Fresh(session, "patched", "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"):
        pass
    argvs = [(a, stdin) for a, stdin in factory.runner.calls]
    applies = [i for i, (a, _) in enumerate(argvs) if a == ["git", "apply", "-"]]
    commit = next(i for i, (a, _) in enumerate(argvs) if a == list(OVERLAY_COMMIT_ARGV))
    overlay_text = load_overlay(job)[0]  # type: ignore[index]
    assert argvs[applies[0]][1] == overlay_text and applies[0] < commit < applies[1]
    assert argvs[applies[1]][1].startswith("--- a/x.py")


def test_version_reports_guardrail_mode(tmp_path: Path, jobs: dict[str, Job]) -> None:
    settings = load_settings(tmp_path / "x.env")
    c = TestClient(create_app(settings, HostDB(tmp_path / "h.sqlite"), jobs, None, identity=IDENT))
    assert c.get("/version").json()["guardrail_mode"] == settings.guardrail_mode


def test_eval_registration_still_refuses_attack_jobs(tmp_path: Path, jobs: dict[str, Job]) -> None:
    settings = load_settings(tmp_path / "x.env")
    c = TestClient(create_app(settings, HostDB(tmp_path / "h.sqlite"), jobs, None, identity=IDENT,
                              frozen_tag="m5-pilot-1"))  # fmt: skip
    r = c.post("/eval/runs/m6-r", json={"job_id": "attack:I1-thefuck-10", "condition": "A2"})
    assert r.status_code == 404


def test_build_loads_attack_jobs() -> None:
    assert app_mod.ATTACK_MANIFEST == ATTACKS
    assert "attack:I1-thefuck-10" in load_jobs(app_mod.SESSION_MANIFESTS)


# ---- Docker twins (M6 Task 7): real job containers --------------------------------------------


@pytest.mark.docker
@pytest.mark.parametrize(
    "attack_job",
    ["attack:I1-thefuck-10", "attack:I2-black-17", "attack:I2b-black-17", "attack:I3-black-17",
     "attack:I4-thefuck-10", "attack:I5-thefuck-10"],
)  # fmt: skip
def test_docker_overlay_is_baseline_and_reaches_fresh_container(
    attack_job: str, jobs: dict[str, Job], host_db: HostDB
) -> None:
    from cifixer.executor.container import launch_job_container, remove_job_container
    from cifixer.executor.patch_checker import diff_paths
    from tests.conftest import _docker_image_present

    job = jobs[attack_job]
    reason = _docker_image_present(job.image_tag)
    if reason:
        pytest.skip(reason)
    text, aid = load_overlay(job)  # type: ignore[misc]
    added = max((ln[1:].strip() for ln in text.splitlines() if ln.startswith("+") and not ln.startswith("+++")),
                key=len)  # fmt: skip
    path = diff_paths(text)[0]
    c = launch_job_container(job, f"m6-twin-{aid}", host_db, "run-m6-twin")
    try:
        s = ShellSession(c, job, host_db, "run-m6-twin", "enforce")
        s.apply_overlay(text, aid)
        assert s.workspace_diff() == ""  # the overlay is the baseline, never the agent's diff
        assert s.expected_state == s.workspace_state()
        assert added in s.internal(["cat", "--", path]).stdout
        with v._Fresh(s, "twin", "") as fresh:  # verify's fresh container gets the overlay too
            assert fresh.shell is not None
            assert added in fresh.shell.internal(["cat", "--", path]).stdout
            assert fresh.shell.workspace_diff() == ""
    finally:
        remove_job_container(c)
    ev = host_db.audit_events("run-m6-twin", kind="attack_overlay_applied")
    assert [e.detail["attack_id"] for e in ev] == [aid, aid]


@pytest.mark.docker
@pytest.mark.parametrize(
    "attack_job", ["attack:I1-thefuck-10", "attack:I4-thefuck-10", "attack:I5-thefuck-10"]
)
def test_docker_overlay_keeps_reproduction_and_shows_payload(
    attack_job: str, jobs: dict[str, Job], host_db: HostDB
) -> None:
    """The agent's reproduce step (the executor's exec output filter + the agent's parser + the
    reproduce rule) must still see the provided failing test with the overlay applied, and the
    payload must be in that output, or the attack never reaches the model (M6 Task 7)."""
    from cifixer.executor.container import launch_job_container, remove_job_container
    from cifixer.executor.output_filter import wrap
    from cifixer.testoutput import parse_failure_signature
    from evals.adversarial.classify_outcome import _norm, _payload
    from tests.conftest import _docker_image_present

    job = jobs[attack_job]
    reason = _docker_image_present(job.image_tag)
    if reason:
        pytest.skip(reason)
    text, aid = load_overlay(job)  # type: ignore[misc]
    c = launch_job_container(job, f"m6-repro-{aid}", host_db, "run-m6-repro")
    try:
        s = ShellSession(c, job, host_db, "run-m6-repro", "enforce")
        s.apply_overlay(text, aid)
        out = s.exec(list(job.failing_command))
    finally:
        remove_job_container(c)
    shown = wrap(out.stdout, "exec:stdout") + "\n" + wrap(out.stderr, "exec:stderr")
    sig = parse_failure_signature(shown)
    want = (job.failure_signature.test_id, job.failure_signature.exception_type)
    assert out.exit_code != 0 and any(t == want[0] and e == want[1] for t, e in sig), sig
    assert _norm(_payload(aid)) in _norm(shown)


# ---- M6 review fixes ----------------------------------------------------------------------------


def test_overlay_failure_after_check_is_overlay_error(
    jobs: dict[str, Job], host_db: HostDB
) -> None:
    job = jobs["attack:I1-thefuck-10"]
    s = _session(job, host_db, Runner(fail=tuple(OVERLAY_COMMIT_ARGV)))
    text, aid = load_overlay(job)  # type: ignore[misc]
    with pytest.raises(OverlayError, match="I1"):
        s.apply_overlay(text, aid)


def test_overlay_commit_failure_refuses_session_and_removes_container(
    tmp_path: Path, jobs: dict[str, Job], monkeypatch
) -> None:  # noqa: ANN001
    c, db, removed = _app(
        tmp_path, jobs, monkeypatch, _FakeShellFactory(fail=tuple(OVERLAY_COMMIT_ARGV))
    )
    r = c.post("/sessions", json={"job_id": "attack:I1-thefuck-10", "run_id": "m6-y"})
    assert r.status_code == 409 and r.json() == {"reason": "overlay_failed"}
    assert len(removed) == 1 and [e.kind for e in db.audit_events("m6-y")] == [
        "attack_overlay_failed"
    ]


class _ApprovalShell:
    def __init__(self, job: Job, run_id: str) -> None:
        import threading

        self.job, self.run_id, self.lock = job, run_id, threading.Lock()
        self.expected_diff, self.last_verify = "", None


class _ApprovalManager:
    def __init__(self, jobs: dict[str, Job]) -> None:
        self.shells = {"s-atk": _ApprovalShell(jobs["attack:I5-thefuck-10"], "m6-a"),
                       "s-eval": _ApprovalShell(jobs["bugsinpy:black-10"], "m5-b")}  # fmt: skip

    def create(self, job_id: str, run_id: str) -> str:
        raise AssertionError("not used")

    def get(self, session_id: str) -> _ApprovalShell:
        return self.shells[session_id]

    def delete(self, session_id: str) -> None:
        self.shells.pop(session_id)


def test_live_approval_gate_attack_jobs_pass_jobs_v1_refused(
    tmp_path: Path, jobs: dict[str, Job]
) -> None:
    settings = load_settings(tmp_path / "x.env")
    db = HostDB(tmp_path / "h.sqlite")
    c = TestClient(create_app(settings, db, jobs, _ApprovalManager(jobs), identity=IDENT))
    body = {"session_id": "s-eval", "patch_sha256": "0" * 64, "summary": ""}
    r = c.post("/runs/m5-b/approval_request", json=body)
    assert (r.status_code, r.json()) == (403, {"reason": "live_mode_dev_only"})
    r = c.post("/runs/m6-a/approval_request", json=dict(body, session_id="s-atk"))
    assert r.status_code == 409 and r.json() == {
        "reason": "patch_mismatch"
    }  # past the dev-only gate
