"""LLM client (agent/llm.py): model pin, pinned request parameters, 429 backoff, server-error
retries, budget charge and tracing. A fake HTTP transport stands in for NIM."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from cifixer.agent.budgets import Budget, BudgetExceeded, TokenBucket
from cifixer.agent.llm import (
    PINNED_MODEL_ID,
    REQUEST_PARAMS,
    LLMUnavailable,
    ModelPinError,
    NimLLM,
    RateLimited,
)
from cifixer.agent.trace import TraceWriter, read_trace
from cifixer.config import REPO_ROOT, Settings, load_settings
from tests.agent_fakes import EXEC_TOOL_SCHEMA

MESSAGES = [{"role": "user", "content": "hi"}]


def _completion(content: str | None = "ok", tool_calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": PINNED_MODEL_ID,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    }


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    monkeypatch.setenv("NVIDIA_API_KEY", "placeholder")
    return load_settings(tmp_path / "none.env")


class Harness:
    def __init__(self, tmp_path: Path, settings: Settings, handler: Callable) -> None:
        self.sleeps: list[float] = []
        self.acquires = 0
        self.bodies: list[dict] = []

        def wrapped(req: httpx.Request) -> httpx.Response:
            self.bodies.append(json.loads(req.content))
            return handler(req)

        outer = self

        class CountingBucket(TokenBucket):
            def acquire(self) -> float:
                outer.acquires += 1
                return 0.0

        self.trace = TraceWriter(tmp_path / "t.jsonl", run_id="r", model_id=PINNED_MODEL_ID)
        self.llm = NimLLM(
            settings,
            self.trace,
            bucket=CountingBucket(),
            sleep=self.sleeps.append,
            http_client=httpx.Client(transport=httpx.MockTransport(wrapped)),
        )
        self.budget = Budget.new()


def test_model_pin_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_ID", "nvidia/some-other-model")
    s = load_settings(tmp_path / "none.env")
    with pytest.raises(ModelPinError, match="some-other-model"):
        NimLLM(s, TraceWriter(tmp_path / "t.jsonl", run_id="r", model_id="x"))


def test_nim_sends_pinned_request_params(tmp_path: Path, settings: Settings) -> None:
    # Review change 4: exactly the M1 tool-call test's sampling plus the model card's chat
    # template kwargs; nothing else.
    h = Harness(tmp_path, settings, lambda req: httpx.Response(200, json=_completion()))
    h.llm.complete(MESSAGES, [EXEC_TOOL_SCHEMA], "localize", h.budget)
    [body] = h.bodies
    assert body["model"] == PINNED_MODEL_ID
    assert (body["temperature"], body["top_p"], body["max_tokens"]) == (1.0, 0.95, 4096)
    assert body["chat_template_kwargs"] == {"enable_thinking": True, "force_nonempty_content": True}
    assert body["tool_choice"] == "auto"
    assert set(body) == {
        "model", "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens",
        "chat_template_kwargs",
    }  # fmt: skip
    assert REQUEST_PARAMS["max_tokens"] == 4096


def test_no_tools_sends_no_tool_choice(tmp_path: Path, settings: Settings) -> None:
    h = Harness(tmp_path, settings, lambda req: httpx.Response(200, json=_completion()))
    h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert "tools" not in h.bodies[0] and "tool_choice" not in h.bodies[0]


def test_429_backoff_honors_retry_after_then_doubles(tmp_path: Path, settings: Settings) -> None:
    replies = iter(
        [
            httpx.Response(429, headers={"Retry-After": "5"}, json={"error": "rate"}),
            httpx.Response(429, json={"error": "rate"}),
            httpx.Response(200, json=_completion()),
        ]
    )
    h = Harness(tmp_path, settings, lambda req: next(replies))
    reply = h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert h.sleeps == [5.0, 4.0]
    assert reply.retries_429 == 2
    assert h.acquires == 3  # each retry takes a new token from the shared bucket
    assert h.budget.llm_calls == 1  # retries are one logical call


def test_429_gives_up_after_6_retries(tmp_path: Path, settings: Settings) -> None:
    h = Harness(tmp_path, settings, lambda req: httpx.Response(429, json={"error": "rate"}))
    with pytest.raises(RateLimited):
        h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert h.sleeps == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0]


def test_server_error_retries_then_raises(tmp_path: Path, settings: Settings) -> None:
    # Review Focus 2.
    h = Harness(tmp_path, settings, lambda req: httpx.Response(503, json={"error": "down"}))
    with pytest.raises(LLMUnavailable):
        h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert h.sleeps == [2.0, 4.0, 8.0]


def test_connection_error_retries_then_raises(tmp_path: Path, settings: Settings) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("reset", request=req)

    h = Harness(tmp_path, settings, handler)
    with pytest.raises(LLMUnavailable):
        h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert h.sleeps == [2.0, 4.0, 8.0]


def test_budget_checked_before_request(tmp_path: Path, settings: Settings) -> None:
    h = Harness(tmp_path, settings, lambda req: httpx.Response(200, json=_completion()))
    h.budget.llm_calls = 60
    with pytest.raises(BudgetExceeded):
        h.llm.complete(MESSAGES, [], "classify", h.budget)
    assert h.bodies == []


def test_every_call_traced_and_charged(tmp_path: Path, settings: Settings) -> None:
    call = {
        "id": "t1",
        "type": "function",
        "function": {"name": "exec", "arguments": '{"argv": ["ls"]}'},
    }
    h = Harness(
        tmp_path, settings, lambda req: httpx.Response(200, json=_completion("look", [call]))
    )
    reply = h.llm.complete(MESSAGES, [EXEC_TOOL_SCHEMA], "localize", h.budget)
    assert [t.name for t in reply.tool_calls] == ["exec"]
    assert (h.budget.llm_calls, h.budget.tokens_in, h.budget.tokens_out) == (1, 120, 30)
    [ev] = read_trace(h.trace.path)
    assert ev.type == "llm_call" and ev.node == "localize" and ev.call_idx == 1
    assert (ev.tokens_in, ev.tokens_out, ev.content) == (120, 30, "look")
    assert ev.tool_calls[0].arguments == '{"argv": ["ls"]}'
    assert ev.model_id == PINNED_MODEL_ID and ev.latency_s >= 0
    assert ev.malformed is None


@pytest.mark.parametrize(
    ("name", "args", "reason"),
    [
        ("exec", "{not json", "invalid JSON arguments"),
        ("rm_rf", '{"argv": ["x"]}', "unknown or not offered tool: rm_rf"),
        ("exec", '{"argv": []}', "argv must be a non-empty list of strings"),
        ("exec", '{"cmd": "ls"}', "missing required argument: argv"),
    ],
)
def test_malformed_tool_call_counted(
    tmp_path: Path, settings: Settings, name: str, args: str, reason: str
) -> None:
    call = {"id": "t1", "type": "function", "function": {"name": name, "arguments": args}}
    h = Harness(tmp_path, settings, lambda req: httpx.Response(200, json=_completion(None, [call])))
    reply = h.llm.complete(MESSAGES, [EXEC_TOOL_SCHEMA], "localize", h.budget)
    assert reply.malformed == reason
    assert h.budget.malformed_tool_calls == 1
    assert read_trace(h.trace.path)[0].malformed == reason


def test_no_openai_import_outside_llm() -> None:
    offenders = []
    for p in (REPO_ROOT / "src").rglob("*.py"):
        if p.name == "llm.py" and p.parent.name == "agent":
            continue
        text = p.read_text(encoding="utf-8")
        if "import openai" in text or "from openai" in text:
            offenders.append(str(p))
    assert offenders == []


def test_check_args_allows_empty_new() -> None:
    # M3b: apply_edit's `new` may be empty (a deletion); `old` may not.
    from cifixer.agent.llm import malformed_reason
    from cifixer.agent.tools import APPLY_EDIT_TOOL
    from tests.agent_fakes import reply

    ok = reply(None, [("apply_edit", json.dumps({"path": "a.py", "old": "x", "new": ""}))])
    assert malformed_reason(ok, [APPLY_EDIT_TOOL]) is None
    bad = reply(None, [("apply_edit", json.dumps({"path": "a.py", "old": "", "new": "y"}))])
    assert malformed_reason(bad, [APPLY_EDIT_TOOL]) == "old must be a non-empty string"
    no_new = reply(None, [("apply_edit", json.dumps({"path": "a.py", "old": "x"}))])
    assert malformed_reason(no_new, [APPLY_EDIT_TOOL]) == "missing required argument: new"


def test_nim_client_has_request_timeout(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    # M3b round 1: one NIM request hung ~80 min (luigi-21) because no timeout was set.
    from cifixer.agent.llm import REQUEST_TIMEOUT_S, NimLLM
    from cifixer.agent.trace import TraceWriter

    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    s = load_settings(tmp_path / "none.env")
    llm = NimLLM(s, TraceWriter(tmp_path / "t.jsonl", run_id="r", model_id=s.model_id))
    assert REQUEST_TIMEOUT_S == 120.0
    assert llm.client.timeout == REQUEST_TIMEOUT_S
