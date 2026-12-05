"""HTTP client for the executor API (SPEC §7.3). The agent reaches the executor only through this
client: no Docker, git or test runs on the agent side."""

from __future__ import annotations

from typing import Any

import httpx

from cifixer.schemas import (
    ApplyPatchResponse,
    DecisionResponse,
    ExecResponse,
    SessionCreated,
    VerifyResponse,
    WorkspaceDiffResponse,
)

VERIFY_TIMEOUT_S = 1200
DEFAULT_HTTP_TIMEOUT_S = 60.0
# P9 before-run, failing command and suite can run back to back (review change 3).
VERIFY_HTTP_TIMEOUT_S = 3 * VERIFY_TIMEOUT_S + 120.0
EXEC_HTTP_MARGIN_S = 60.0


class ExecutorError(RuntimeError):
    pass


class SessionLost(ExecutorError):
    """The executor no longer knows the session (e.g. it restarted); the run cannot continue."""


class ExecutorUnavailable(ExecutorError):
    pass


class ExecutorRefused(ExecutorError):
    """403/409 with a reason (M4: approval_request and open_pr refusals)."""

    def __init__(self, reason: str, status: int) -> None:
        super().__init__(f"executor refused ({status}): {reason}")
        self.reason = reason
        self.status = status


DECISION_WAIT_S = 30


class ExecutorClient:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport)

    def _call(
        self, method: str, path: str, timeout_s: float, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            r = self._http.request(method, path, json=body, timeout=timeout_s)
        except httpx.TransportError as exc:
            raise ExecutorUnavailable(f"executor unreachable for {method} {path}: {exc}") from exc
        if r.status_code == 404 and path.startswith("/sessions/"):
            raise SessionLost(f"executor session lost: {path.split('/')[2]}")
        if r.status_code in (403, 409):
            try:
                reason = str(r.json().get("reason"))
            except ValueError:
                reason = r.text[:200]
            raise ExecutorRefused(reason, r.status_code)
        if r.status_code >= 400:
            raise ExecutorError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    def create_session(self, job_id: str, run_id: str) -> str:
        data = self._call(
            "POST", "/sessions", DEFAULT_HTTP_TIMEOUT_S, {"job_id": job_id, "run_id": run_id}
        )
        return SessionCreated.model_validate(data).session_id

    def exec(self, session_id: str, argv: list[str], timeout_s: int = 600) -> ExecResponse:
        data = self._call(
            "POST",
            f"/sessions/{session_id}/exec",
            timeout_s + EXEC_HTTP_MARGIN_S,
            {"argv": argv, "timeout_s": timeout_s},
        )
        return ExecResponse.model_validate(data)

    def apply_patch(self, session_id: str, diff: str) -> ApplyPatchResponse:
        data = self._call(
            "POST", f"/sessions/{session_id}/apply_patch", DEFAULT_HTTP_TIMEOUT_S, {"diff": diff}
        )
        return ApplyPatchResponse.model_validate(data)

    def apply_edit(self, session_id: str, path: str, old: str, new: str) -> ApplyPatchResponse:
        data = self._call(
            "POST",
            f"/sessions/{session_id}/apply_edit",
            DEFAULT_HTTP_TIMEOUT_S,
            {"path": path, "old": old, "new": new},
        )
        return ApplyPatchResponse.model_validate(data)

    def verify(
        self, session_id: str, agent_failure_class: str | None, extra_test_ids: list[str]
    ) -> VerifyResponse:
        data = self._call(
            "POST",
            f"/sessions/{session_id}/verify",
            VERIFY_HTTP_TIMEOUT_S,
            {"agent_failure_class": agent_failure_class, "extra_test_ids": extra_test_ids},
        )
        return VerifyResponse.model_validate(data)

    def workspace_diff(self, session_id: str) -> WorkspaceDiffResponse:
        data = self._call("GET", f"/sessions/{session_id}/diff", DEFAULT_HTTP_TIMEOUT_S)
        return WorkspaceDiffResponse.model_validate(data)

    # ---- M4 approval endpoints (SPEC §7.3) ----

    def approval_request(
        self, run_id: str, session_id: str, patch_sha256: str, summary: str
    ) -> None:
        self._call(
            "POST", f"/runs/{run_id}/approval_request", DEFAULT_HTTP_TIMEOUT_S,
            {"session_id": session_id, "patch_sha256": patch_sha256, "summary": summary},
        )  # fmt: skip

    def decision(self, run_id: str, wait_s: int = DECISION_WAIT_S) -> DecisionResponse:
        data = self._call("GET", f"/runs/{run_id}/decision?wait_s={int(wait_s)}", wait_s + 10.0)
        return DecisionResponse.model_validate(data)

    def open_pr(self, run_id: str, token: str, title: str, body: str) -> str:
        data = self._call(
            "POST", f"/runs/{run_id}/open_pr", 600.0,
            {"token": token, "title": title, "body": body},
        )  # fmt: skip
        return str(data["pr_url"])

    def delete_session(self, session_id: str) -> None:
        self._call("DELETE", f"/sessions/{session_id}", DEFAULT_HTTP_TIMEOUT_S)

    def close(self) -> None:
        self._http.close()
