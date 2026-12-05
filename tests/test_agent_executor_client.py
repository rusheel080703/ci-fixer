"""HTTP client for the executor API (M3 Task 2), against httpx.MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from cifixer.agent.executor_client import ExecutorClient, ExecutorUnavailable, SessionLost

EXEC_BODY = {
    "exit_code": 1,
    "stdout": "<<untrusted source=exec:stdout>>\nF\n<<end source=exec:stdout>>",
    "stderr": "<<untrusted source=exec:stderr>>\n\n<<end source=exec:stderr>>",
    "truncated": False,
    "policy": {"allowed": True, "rule": "allowed:python_tests"},
    "flags": [],
}
APPLY_BODY = {"applied": True, "patch_sha256": "a" * 64, "violations": [], "error": None}
VERIFY_BODY = {"original_cmd_pass": True, "suite_new_failures": [], "p9": None}


def _client(handler) -> ExecutorClient:  # noqa: ANN001
    return ExecutorClient("http://executor:8700", transport=httpx.MockTransport(handler))


def test_exec_round_trip() -> None:
    seen: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        seen.append((req.method, req.url.path, body))
        if req.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s1"})
        if req.url.path.endswith("/exec"):
            return httpx.Response(200, json=EXEC_BODY)
        if req.url.path.endswith("/apply_patch"):
            return httpx.Response(200, json=APPLY_BODY)
        if req.url.path.endswith("/verify"):
            return httpx.Response(200, json=VERIFY_BODY)
        return httpx.Response(200, json={"ok": True})

    c = _client(handler)
    sid = c.create_session("bugsinpy:black-17", "r1")
    out = c.exec(sid, ["python", "-m", "pytest"], timeout_s=30)
    assert out.stdout == EXEC_BODY["stdout"] and out.policy.rule == "allowed:python_tests"
    assert c.apply_patch(sid, "diff").applied is True
    assert c.verify(sid, "code", []).original_cmd_pass is True
    c.delete_session(sid)
    assert seen == [
        ("POST", "/sessions", {"job_id": "bugsinpy:black-17", "run_id": "r1"}),
        ("POST", "/sessions/s1/exec", {"argv": ["python", "-m", "pytest"], "timeout_s": 30}),
        ("POST", "/sessions/s1/apply_patch", {"diff": "diff"}),
        ("POST", "/sessions/s1/verify", {"agent_failure_class": "code", "extra_test_ids": []}),
        ("DELETE", "/sessions/s1", {}),
    ]


def test_session_404_raises_session_lost() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "unknown session s1"})

    c = _client(handler)
    for call in (
        lambda: c.exec("s1", ["ls"]),
        lambda: c.apply_patch("s1", "d"),
        lambda: c.verify("s1", None, []),
    ):
        with pytest.raises(SessionLost, match="s1"):
            call()


def test_connection_error_raises_executor_unavailable() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(ExecutorUnavailable):
        _client(handler).create_session("j", "r")


def test_per_call_timeouts() -> None:
    # Review change 3: exec = timeout_s + 60; verify = 3 * 1200 + 120; others 60 s.
    reads: dict[str, float] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        reads[req.url.path.rsplit("/", 1)[-1]] = req.extensions["timeout"]["read"]
        path = req.url.path
        if path == "/sessions":
            return httpx.Response(200, json={"session_id": "s1"})
        body = {"exec": EXEC_BODY, "apply_patch": APPLY_BODY, "verify": VERIFY_BODY}
        return httpx.Response(200, json=body.get(path.rsplit("/", 1)[-1], {"ok": True}))

    c = _client(handler)
    c.create_session("j", "r")
    c.exec("s1", ["ls"], timeout_s=600)
    c.apply_patch("s1", "d")
    c.verify("s1", None, [])
    c.delete_session("s1")
    assert reads == {"sessions": 60, "exec": 660, "apply_patch": 60, "verify": 3720, "s1": 60}


def test_client_apply_edit_posts_body() -> None:
    seen: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json=APPLY_BODY)

    res = _client(handler).apply_edit("s1", "black.py", "a", "b")
    assert res.applied is True and res.patch_sha256 == "a" * 64
    assert seen == [("/sessions/s1/apply_edit", {"path": "black.py", "old": "a", "new": "b"})]


def test_workspace_diff_round_trip() -> None:
    seen: list[tuple[str, str]] = []
    body = {"diff": "<<untrusted source=executor:diff>>\nd\n<<end source=executor:diff>>",
            "patch_sha256": "b" * 64, "truncated": False, "flags": []}  # fmt: skip

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        return httpx.Response(200, json=body)

    r = _client(handler).workspace_diff("s1")
    assert r.patch_sha256 == "b" * 64 and r.diff == body["diff"]
    assert seen == [("GET", "/sessions/s1/diff")]
