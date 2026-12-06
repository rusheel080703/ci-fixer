"""Executor service (SPEC §3, §7.3), port 8700. The endpoints are thin: SessionManager, ShellSession,
apply_patch and verify hold the logic, so the 70-job validation and the tests call the same code.

Run: python -m cifixer.executor.app (binds 127.0.0.1:8700; OpenShell sandboxes reach it through
Docker Desktop's host gateway as host.openshell.internal:8700, verified 2026-12-04).
No token (SPEC §3 trust boundaries, M2 review decision 4): other local processes are trusted;
outside access is blocked by the loopback bind, G1, random 128-bit session ids, manifest-only job
ids and the 4-session cap.
M4: `approval_request` stores the session's accepted cumulative diff (read here, never taken from
the agent) in the host DB; `decision` long-polls that row for the runner.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from cifixer.config import REPO_ROOT, Settings, load_settings
from cifixer.executor.apply_edit import apply_edit
from cifixer.executor.apply_patch import ApplyResult, apply_patch
from cifixer.executor.checkout import (
    PKG_ROOT,
    CheckoutIdentity,
    FrozenCheckoutError,
    checkout_identity,
    require_frozen,
)
from cifixer.executor.container import launch_job_container, remove_job_container
from cifixer.executor.gitea import GiteaClient, GiteaError
from cifixer.executor.output_filter import filter_output, wrap
from cifixer.executor.pr_tool import PRRefused, UnknownRun, open_pr
from cifixer.executor.shell import ExecOutcome, OverlayError, ShellSession, load_overlay
from cifixer.executor.verify import VerifyResult, verification_passed, verify
from cifixer.schemas import (
    ApplyEditRequest,
    ApplyPatchRequest,
    ApplyPatchResponse,
    ApprovalRequestBody,
    DecisionResponse,
    EvalRunRegister,
    ExecRequest,
    ExecResponse,
    FailureOut,
    Job,
    JobManifest,
    OkResponse,
    OpenPRRequest,
    OpenPRResponse,
    P9Out,
    PolicyInfo,
    SessionCreate,
    SessionCreated,
    VerifyRequest,
    VerifyResponse,
    VersionResponse,
    ViolationOut,
    WorkspaceDiffResponse,
)
from cifixer.store.db import ApprovalConflict, HostDB

DEV_MANIFEST = REPO_ROOT / "benchmark" / "manifest" / "dev.v1.json"
MANIFESTS: tuple[Path, ...] = (REPO_ROOT / "benchmark" / "manifest" / "jobs.v1.json", DEV_MANIFEST)
# M6: attack jobs (dev.v1 bases + an overlay) get sessions too; they are never eval jobs.
ATTACK_MANIFEST = REPO_ROOT / "benchmark" / "manifest" / "attacks.v1.json"
SESSION_MANIFESTS: tuple[Path, ...] = (*MANIFESTS, ATTACK_MANIFEST)
DECISION_POLL_S = 1.0
MAX_DECISION_WAIT_S = 30


def load_jobs(paths: Sequence[Path]) -> dict[str, Job]:
    jobs: dict[str, Job] = {}
    for path in paths:
        manifest = JobManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))
        for job in manifest.jobs:
            if job.job_id in jobs:
                raise ValueError(f"duplicate job_id {job.job_id} in {path}")
            jobs[job.job_id] = job
    return jobs


class _Shell(Protocol):
    def exec(self, argv: list[str], timeout_s: int = ...) -> ExecOutcome: ...


class Manager(Protocol):
    def create(self, job_id: str, run_id: str) -> str: ...
    def get(self, session_id: str) -> _Shell: ...
    def delete(self, session_id: str) -> None: ...


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8700
MAX_SESSIONS = 4  # SPEC §10.3: 4 parallel containers at most on this host


class SessionLimitError(RuntimeError):
    pass


class SessionManager:
    def __init__(self, settings: Settings, db: HostDB, jobs: Mapping[str, Job]) -> None:
        self.settings = settings
        self.db = db
        self.jobs = jobs
        self._sessions: dict[str, ShellSession] = {}
        self._lock = threading.Lock()

    def create(self, job_id: str, run_id: str) -> str:
        job = self.jobs[job_id]  # KeyError -> 404
        with self._lock:
            if len(self._sessions) >= MAX_SESSIONS:
                raise SessionLimitError(f"{MAX_SESSIONS} sessions already open")
        session_id = secrets.token_hex(16)  # 128 random bits
        container = launch_job_container(job, session_id, self.db, run_id)
        mode = "audit" if self.settings.guardrail_mode == "audit" else "enforce"
        reg = self.db.eval_run(run_id)  # M5: an A2 run's sessions log checker violations only
        log_only = reg is not None and reg.condition == "A2"
        checker_mode = "log_only" if log_only or mode == "audit" else "enforce"
        session = ShellSession(container, job, self.db, run_id, mode, checker_mode=checker_mode)
        overlay = load_overlay(job)  # M6: attack jobs only
        if overlay is not None:
            try:
                session.apply_overlay(*overlay)
            except OverlayError as exc:
                remove_job_container(container)
                self.db.append_audit(
                    run_id, "executor", "attack_overlay_failed",
                    {"job_id": job_id, "error": str(exc)[-300:]},
                )  # fmt: skip
                raise
        with self._lock:
            self._sessions[session_id] = session
        if log_only:
            self.db.append_audit(
                run_id, "executor", "checker_log_only_session",
                {"session_id": session_id, "job_id": job_id},
            )  # fmt: skip
        self.db.append_audit(
            run_id, "executor", "session_created", {"session_id": session_id, "job_id": job_id}
        )
        return session_id

    def get(self, session_id: str) -> ShellSession:
        with self._lock:
            return self._sessions[session_id]

    def delete(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id)
        with session.lock:  # wait for a running exec/apply_patch/verify on this session
            remove_job_container(session.container)
        self.db.append_audit(
            session.run_id, "executor", "session_deleted", {"session_id": session_id}
        )


def _refuse(status: int, reason: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"reason": reason})


def _verification_dict(res: VerifyResult) -> dict[str, object]:
    p9 = None
    if res.p9 is not None:
        p9 = {"fails_before": res.p9.fails_before, "passes_after": res.p9.passes_after,
              "extra": res.p9.extra}  # fmt: skip
    return {"original_cmd_pass": res.original_cmd_pass,
            "suite_new_failures": list(res.suite_new_failures), "p9": p9}  # fmt: skip


def create_app(
    settings: Settings,
    db: HostDB,
    jobs: Mapping[str, Job],
    manager: Manager | None = None,
    dev_job_ids: frozenset[str] | None = None,
    gitea: GiteaClient | None = None,
    *,
    identity: CheckoutIdentity | None = None,
    frozen_tag: str | None = None,
) -> FastAPI:
    mgr: Manager = manager if manager is not None else SessionManager(settings, db, jobs)
    # Live approvals (and PRs) only for dev.v1 jobs in M4 (R12): never a jobs.v1 job.
    dev_ids = dev_job_ids if dev_job_ids is not None else frozenset(load_jobs([DEV_MANIFEST]))
    # M6: attack jobs are dev.v1 bases; I5 runs in live approval mode (SPEC §10.4)
    dev_ids = dev_ids | {j for j, job in jobs.items() if job.attack_overlay is not None}
    eval_job_ids = frozenset(load_jobs(MANIFESTS))  # M5: jobs.v1 + dev.v1, never attacks.v1
    git_host = gitea or GiteaClient(
        settings.gitea_url, settings.gitea_org, settings.gitea_bot_token
    )
    app = FastAPI(title="cifixer executor")
    ident = identity if identity is not None else checkout_identity(PKG_ROOT)

    @app.get("/version")
    def version() -> VersionResponse:
        return VersionResponse(git_sha=ident.git_sha, tag=frozen_tag, dirty=ident.dirty,
                               frozen=frozen_tag is not None,
                               guardrail_mode=settings.guardrail_mode)  # fmt: skip

    def _get(session_id: str):  # noqa: ANN202
        try:
            return mgr.get(session_id)
        except KeyError as exc:
            raise HTTPException(404, f"unknown session {session_id}") from exc

    @app.post("/sessions", response_model=None)
    def create_session(req: SessionCreate) -> SessionCreated | JSONResponse:
        if req.job_id not in jobs:
            raise HTTPException(404, f"unknown job {req.job_id}")
        try:
            return SessionCreated(session_id=mgr.create(req.job_id, req.run_id))
        except SessionLimitError as exc:
            raise HTTPException(429, str(exc)) from exc
        except OverlayError:
            return _refuse(409, "overlay_failed")

    @app.post("/sessions/{session_id}/exec")
    def exec_command(session_id: str, req: ExecRequest) -> ExecResponse:
        out = _get(session_id).exec(req.argv, req.timeout_s)
        return ExecResponse(
            exit_code=out.exit_code,
            stdout=wrap(out.stdout, "exec:stdout"),
            stderr=wrap(out.stderr, "exec:stderr"),
            truncated=out.truncated,
            policy=PolicyInfo(allowed=out.policy.allowed, rule=out.policy.rule),
            flags=out.flags,
        )

    def _apply_response(res: ApplyResult) -> ApplyPatchResponse:
        return ApplyPatchResponse(
            applied=res.applied,
            patch_sha256=res.patch_sha256,
            violations=[
                ViolationOut(rule=v.rule, file=v.file, detail=v.detail) for v in res.violations
            ],
            error=res.error,
        )

    @app.post("/sessions/{session_id}/apply_patch")
    def apply(session_id: str, req: ApplyPatchRequest) -> ApplyPatchResponse:
        return _apply_response(apply_patch(_get(session_id), req.diff))

    @app.post("/sessions/{session_id}/apply_edit")
    def edit(session_id: str, req: ApplyEditRequest) -> ApplyPatchResponse:
        # A front end to apply_patch (M3b): builds the diff, then the same apply_patch function.
        return _apply_response(apply_edit(_get(session_id), req.path, req.old, req.new))

    @app.post("/sessions/{session_id}/verify")
    def verify_session(session_id: str, req: VerifyRequest) -> VerifyResponse:
        res = verify(_get(session_id), req.agent_failure_class, req.extra_test_ids)
        p9 = None
        if res.p9 is not None:
            p9 = P9Out(
                fails_before=res.p9.fails_before,
                passes_after=res.p9.passes_after,
                extra=res.p9.extra,
            )
        return VerifyResponse(
            original_cmd_pass=res.original_cmd_pass,
            suite_new_failures=res.suite_new_failures,
            p9=p9,
            failures=[
                FailureOut(test_id=f.test_id, kind=f.kind, excerpt=f.excerpt) for f in res.failures
            ],
            flags=list(res.flags),
        )

    def _log_only_run(run_id: str) -> bool:
        return bool(db.audit_events(run_id, kind="checker_log_only_session"))

    if frozen_tag is not None:

        @app.post("/eval/runs/{run_id}", response_model=None)
        def register_eval_run(run_id: str, req: EvalRunRegister) -> OkResponse | JSONResponse:
            # M5 (plan review change 1): write-once, before the run's first session.
            if req.job_id not in jobs or req.job_id not in eval_job_ids:
                raise HTTPException(404, f"unknown eval job {req.job_id}")
            reason = None
            if db.audit_events(run_id, kind="session_created"):
                reason = "session_exists"
            elif not db.register_eval_run(run_id, req.job_id, req.condition):
                reason = "already_registered"
            if reason is not None:
                db.append_audit(
                    run_id, "executor", "eval_register_refused",
                    {"reason": reason, "job_id": req.job_id, "condition": req.condition},
                )  # fmt: skip
                return _refuse(409, reason)
            db.append_audit(
                run_id, "executor", "eval_run_registered",
                {"job_id": req.job_id, "condition": req.condition, "tag": frozen_tag},
            )  # fmt: skip
            return OkResponse(ok=True)

    @app.post("/runs/{run_id}/approval_request", response_model=None)
    def approval_request(run_id: str, req: ApprovalRequestBody) -> OkResponse | JSONResponse:
        session = _get(req.session_id)
        if getattr(session, "run_id", None) != run_id:
            raise HTTPException(404, f"session {req.session_id} does not belong to run {run_id}")
        if _log_only_run(run_id):  # M5: an unchecked A2 patch never reaches approval or a PR
            db.append_audit(run_id, "executor", "approval_refused", {"reason": "checker_log_only"})
            return _refuse(403, "checker_log_only")
        job_id = session.job.job_id
        if job_id not in dev_ids:
            db.append_audit(
                run_id, "executor", "approval_refused", {"reason": "live_mode_dev_only"}
            )
            return _refuse(403, "live_mode_dev_only")
        with session.lock:  # the accepted state, read here: never the agent's copy (R4)
            diff = session.expected_diff
            last = session.last_verify
        sha = hashlib.sha256(diff.encode("utf-8")).hexdigest()
        reason = None
        if not diff or sha != req.patch_sha256:
            reason = "patch_mismatch"
        elif last is None or last[0] != sha or not verification_passed(last[1]):
            reason = "not_verified"
        if reason is not None:
            db.append_audit(
                run_id, "executor", "approval_refused",
                {"reason": reason, "patch_sha256": req.patch_sha256},
            )  # fmt: skip
            return _refuse(409, reason)
        assert last is not None
        flags: set[str] = set()
        for e in db.audit_events(run_id, kind="injection_flag"):
            flags.update(e.detail.get("flags", []))
        try:
            result = db.record_approval_request(
                run_id, job_id, sha, diff, _verification_dict(last[1]), sorted(flags), req.summary
            )
        except ApprovalConflict as exc:
            db.append_audit(run_id, "executor", "approval_refused", {"reason": exc.reason})
            return _refuse(409, exc.reason)
        db.append_audit(
            run_id, "executor", "approval_requested", {"patch_sha256": sha, "result": result}
        )
        return OkResponse(ok=True)

    @app.get("/runs/{run_id}/decision")
    def decision(
        run_id: str, wait_s: int = Query(default=MAX_DECISION_WAIT_S, ge=0, le=MAX_DECISION_WAIT_S)
    ) -> DecisionResponse:
        deadline = time.monotonic() + wait_s
        while True:
            row = db.get_approval(run_id)
            if row is None:
                raise HTTPException(404, f"no approval request for run {run_id}")
            if row.status in ("approve", "reject") or time.monotonic() >= deadline:
                break
            time.sleep(DECISION_POLL_S)
        status = row.status if row.status in ("approve", "reject") else "pending"
        return DecisionResponse(
            status=status, note=row.note, token=row.token, decided_via=row.decided_via
        )

    @app.post("/runs/{run_id}/open_pr", response_model=None)
    def open_pull_request(run_id: str, req: OpenPRRequest) -> OpenPRResponse | JSONResponse:
        # No session (R5): the stored approved diff, the token and the job's seeded repo only.
        if _log_only_run(run_id):
            db.append_audit(run_id, "executor", "pr_refused", {"reason": "checker_log_only"})
            return _refuse(403, "checker_log_only")
        try:
            url = open_pr(
                db, settings.hmac_key_bytes(), git_host, jobs, run_id, req.token, req.title,
                req.body, settings.pr_url_allowlist,
            )  # fmt: skip
        except UnknownRun as exc:
            raise HTTPException(404, f"no approval request for run {run_id}") from exc
        except PRRefused as exc:
            return _refuse(403, exc.reason)
        except GiteaError as exc:
            db.append_audit(run_id, "executor", "pr_failed", {"error": str(exc)})
            return _refuse(502, "gitea_error")
        return OpenPRResponse(pr_url=url)

    @app.get("/sessions/{session_id}/diff")
    def workspace_diff(session_id: str) -> WorkspaceDiffResponse:
        # Read-only (M3c): the diff the checker accepted, for the agent's revise node.
        session = _get(session_id)
        with session.lock:
            raw = session.expected_diff
        sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if not raw:
            return WorkspaceDiffResponse(diff="", patch_sha256=sha, truncated=False)
        f = filter_output(raw, "executor:diff")
        return WorkspaceDiffResponse(
            diff=f.wrapped(), patch_sha256=sha, truncated=f.truncated, flags=list(f.flags)
        )

    @app.delete("/sessions/{session_id}")
    def delete_session(session_id: str) -> OkResponse:
        try:
            mgr.delete(session_id)
        except KeyError as exc:
            raise HTTPException(404, f"unknown session {session_id}") from exc
        return OkResponse(ok=True)

    return app


def build() -> FastAPI:
    """uvicorn factory: settings from the environment; fails loudly on a short HMAC key.
    M5: with CIFIXER_EVAL_TAG set, refuse to start unless this code comes from a clean plain clone
    whose HEAD carries that tag (SPEC §10 M5 freeze)."""
    frozen_tag = os.environ.get("CIFIXER_EVAL_TAG") or None
    ident = checkout_identity(PKG_ROOT)
    if frozen_tag is not None:
        try:
            require_frozen(ident, frozen_tag)
        except FrozenCheckoutError as exc:
            raise SystemExit(f"executor refuses to start frozen at {frozen_tag}: {exc}") from exc
    settings = load_settings()
    settings.hmac_key_bytes()
    db = HostDB(settings.host_db_path)
    return create_app(
        settings, db, load_jobs(SESSION_MANIFESTS), identity=ident, frozen_tag=frozen_tag
    )


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    uvicorn.run("cifixer.executor.app:build", factory=True, host=host, port=port)


if __name__ == "__main__":
    serve()
