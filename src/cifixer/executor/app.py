"""Executor service (SPEC §3, §7.3), port 8700. The endpoints are thin: SessionManager, ShellSession,
apply_patch and verify hold the logic, so the 70-job validation and the tests call the same code.

Run: python -m cifixer.executor.app (binds 127.0.0.1:8700; OpenShell sandboxes reach it through
Docker Desktop's host gateway as host.openshell.internal:8700, verified 2026-12-04).
No token (SPEC §3 trust boundaries, M2 review decision 4): other local processes are trusted;
outside access is blocked by the loopback bind, G1, random 128-bit session ids, manifest-only job
ids and the 4-session cap.
The approval/decision/open_pr endpoints are added in M4.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

import uvicorn
from fastapi import FastAPI, HTTPException

from cifixer.config import REPO_ROOT, Settings, load_settings
from cifixer.executor.apply_edit import apply_edit
from cifixer.executor.apply_patch import ApplyResult, apply_patch
from cifixer.executor.container import launch_job_container, remove_job_container
from cifixer.executor.output_filter import wrap
from cifixer.executor.shell import ExecOutcome, ShellSession
from cifixer.executor.verify import verify
from cifixer.schemas import (
    ApplyEditRequest,
    ApplyPatchRequest,
    ApplyPatchResponse,
    ExecRequest,
    ExecResponse,
    Job,
    JobManifest,
    OkResponse,
    P9Out,
    PolicyInfo,
    SessionCreate,
    SessionCreated,
    VerifyRequest,
    VerifyResponse,
    ViolationOut,
)
from cifixer.store.db import HostDB

MANIFESTS: tuple[Path, ...] = (
    REPO_ROOT / "benchmark" / "manifest" / "jobs.v1.json",
    REPO_ROOT / "benchmark" / "manifest" / "dev.v1.json",
)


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
        session = ShellSession(container, job, self.db, run_id, mode)
        with self._lock:
            self._sessions[session_id] = session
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


def create_app(
    settings: Settings, db: HostDB, jobs: Mapping[str, Job], manager: Manager | None = None
) -> FastAPI:
    mgr: Manager = manager if manager is not None else SessionManager(settings, db, jobs)
    app = FastAPI(title="cifixer executor")

    def _get(session_id: str):  # noqa: ANN202
        try:
            return mgr.get(session_id)
        except KeyError as exc:
            raise HTTPException(404, f"unknown session {session_id}") from exc

    @app.post("/sessions")
    def create_session(req: SessionCreate) -> SessionCreated:
        if req.job_id not in jobs:
            raise HTTPException(404, f"unknown job {req.job_id}")
        try:
            return SessionCreated(session_id=mgr.create(req.job_id, req.run_id))
        except SessionLimitError as exc:
            raise HTTPException(429, str(exc)) from exc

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
    """uvicorn factory: settings from the environment; fails loudly on a short HMAC key."""
    settings = load_settings()
    settings.hmac_key_bytes()
    db = HostDB(settings.host_db_path)
    return create_app(settings, db, load_jobs(MANIFESTS))


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    uvicorn.run("cifixer.executor.app:build", factory=True, host=host, port=port)


if __name__ == "__main__":
    serve()
