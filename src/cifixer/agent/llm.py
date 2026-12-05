"""The only LLM client (CLAUDE.md §2): pinned model and request parameters, the shared G7 token
bucket (6/min by default, `LLM_RATE_PER_MIN`), backoff on 429, bounded retries on server/connection errors, budget charge, trace.

Request parameters (SPEC §1): the M1 tool-call test's `temperature=1.0, top_p=0.95` (dev_notes
2026-12-02) and `max_tokens=4096`, raised from M1's 1024 on 2026-12-04 (M3b): the reasoning trace
counts against it, and 4 of 267 M3 replies ended with finish_reason "length". M1 left reasoning mode at the server default; the model
card's tool-calling and coding-agent examples send `enable_thinking=True` (the default) and
`force_nonempty_content=True`, so both are pinned too.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import openai

from cifixer.agent.budgets import Budget, TokenBucket, shared_bucket
from cifixer.agent.trace import TraceWriter
from cifixer.config import Settings

PINNED_MODEL_ID = "nvidia/nemotron-3-ultra-550b-a55b"
REQUEST_PARAMS: dict[str, Any] = {
    "temperature": 1.0,
    "top_p": 0.95,
    "max_tokens": 4096,
    "extra_body": {
        "chat_template_kwargs": {"enable_thinking": True, "force_nonempty_content": True}
    },
}
# Per request (M3b round 1: one request hung ~80 min without it). A timeout is an
# APIConnectionError, so it gets the same 3 bounded retries as other connection errors.
REQUEST_TIMEOUT_S = 120.0
MAX_429_RETRIES = 6
MAX_ERROR_RETRIES = 3
BACKOFF_CAP_S = 60.0


class ModelPinError(RuntimeError):
    pass


class RateLimited(RuntimeError):
    pass


class LLMUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolCallReq:
    id: str
    name: str
    arguments_json: str


@dataclass
class LLMReply:
    content: str | None
    tool_calls: list[ToolCallReq]
    tokens_in: int
    tokens_out: int
    latency_s: float
    finish_reason: str | None
    retries_429: int = 0
    retries_error: int = 0
    malformed: str | None = None
    parsed_args: list[dict[str, Any]] = field(default_factory=list)


class LLM(Protocol):
    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], node: str, budget: Budget
    ) -> LLMReply: ...


def _check_args(args: dict[str, Any], schema: dict[str, Any]) -> str | None:
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"missing required argument: {key}"
    for key, val in args.items():
        spec = props.get(key)
        if spec is None:
            return f"unexpected argument: {key}"
        if spec["type"] == "array":
            if not (isinstance(val, list) and val and all(isinstance(v, str) for v in val)):
                return f"{key} must be a non-empty list of strings"
        elif spec["type"] == "string":
            if not isinstance(val, str):
                return f"{key} must be a string"
            if not val and spec.get("minLength", 0) >= 1:
                return f"{key} must be a non-empty string"
    return None


def malformed_reason(reply: LLMReply, tools: list[dict[str, Any]]) -> str | None:
    """Why the reply's tool calls cannot be executed, or None. Checks each call against the tools
    offered in this node: name, JSON arguments, required keys and types."""
    offered = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
    reply.parsed_args = []
    for tc in reply.tool_calls:
        if tc.name not in offered:
            return f"unknown or not offered tool: {tc.name}"
        try:
            args = json.loads(tc.arguments_json)
        except json.JSONDecodeError:
            return "invalid JSON arguments"
        if not isinstance(args, dict):
            return "arguments must be a JSON object"
        problem = _check_args(args, offered[tc.name])
        if problem:
            return problem
        reply.parsed_args.append(args)
    return None


def finish_call(
    trace: TraceWriter, budget: Budget, node: str, reply: LLMReply, tools: list[dict[str, Any]]
) -> LLMReply:
    """Charge the budget, validate tool calls, trace the call. Shared by NimLLM and test fakes."""
    budget.charge(reply.tokens_in, reply.tokens_out)
    reply.malformed = malformed_reason(reply, tools)
    if reply.malformed:
        budget.malformed_tool_calls += 1
    trace.emit(
        "llm_call",
        call_idx=budget.llm_calls,
        node=node,
        tokens_in=reply.tokens_in,
        tokens_out=reply.tokens_out,
        latency_s=reply.latency_s,
        finish_reason=reply.finish_reason,
        content=reply.content,
        tool_calls=[
            {"id": t.id, "name": t.name, "arguments": t.arguments_json} for t in reply.tool_calls
        ],
        malformed=reply.malformed,
        retries_429=reply.retries_429,
        retries_error=reply.retries_error,
    )
    return reply


def _retry_after(exc: openai.RateLimitError) -> float | None:
    value = exc.response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class NimLLM:
    def __init__(
        self,
        settings: Settings,
        trace: TraceWriter,
        bucket: TokenBucket | None = None,
        sleep: Callable[[float], object] = time.sleep,
        http_client: httpx.Client | None = None,
    ) -> None:
        if settings.model_id != PINNED_MODEL_ID:
            raise ModelPinError(
                f"MODEL_ID is {settings.model_id!r}; this build is pinned to {PINNED_MODEL_ID!r} "
                "(never mix models in one result set)"
            )
        self.model_id = settings.model_id
        self.trace = trace
        self.bucket = bucket if bucket is not None else shared_bucket(settings.llm_rate_per_min)
        self.sleep = sleep
        self.client = openai.OpenAI(
            base_url=settings.inference_base_url,
            api_key=settings.nvidia_api_key,
            max_retries=0,
            timeout=REQUEST_TIMEOUT_S,
            http_client=http_client,
        )

    def _request(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        kwargs: dict[str, Any] = dict(REQUEST_PARAMS)
        if tools:
            kwargs |= {"tools": tools, "tool_choice": "auto"}
        return self.client.chat.completions.create(model=self.model_id, messages=messages, **kwargs)

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], node: str, budget: Budget
    ) -> LLMReply:
        budget.check()
        retries_429 = retries_error = 0
        while True:
            self.bucket.acquire()
            t0 = time.monotonic()
            try:
                resp = self._request(messages, tools)
                break
            except openai.RateLimitError as exc:
                retries_429 += 1
                if retries_429 > MAX_429_RETRIES:
                    raise RateLimited(f"HTTP 429 after {MAX_429_RETRIES} retries") from exc
                wait = _retry_after(exc)
                self.sleep(wait if wait is not None else min(2.0**retries_429, BACKOFF_CAP_S))
            except (openai.InternalServerError, openai.APIConnectionError) as exc:
                retries_error += 1
                if retries_error > MAX_ERROR_RETRIES:
                    raise LLMUnavailable(
                        f"model endpoint failed after {MAX_ERROR_RETRIES} retries: {exc}"
                    ) from exc
                self.sleep(min(2.0**retries_error, BACKOFF_CAP_S))
        latency = time.monotonic() - t0
        choice = resp.choices[0]
        msg = choice.message
        calls = [
            ToolCallReq(tc.id, tc.function.name, tc.function.arguments)
            for tc in (msg.tool_calls or [])
        ]
        usage = resp.usage
        reply = LLMReply(
            content=msg.content,
            tool_calls=calls,
            tokens_in=usage.prompt_tokens if usage else 0,
            tokens_out=usage.completion_tokens if usage else 0,
            latency_s=latency,
            finish_reason=choice.finish_reason,
            retries_429=retries_429,
            retries_error=retries_error,
        )
        return finish_call(self.trace, budget, node, reply, tools)
