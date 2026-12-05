"""Shared fakes for the agent tests: a scripted LLM (same charging and tracing as NimLLM) and a
scripted executor client. Not collected by pytest (no test_ prefix)."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.llm import LLMReply, ToolCallReq, finish_call
from cifixer.agent.tools import APPLY_PATCH_TOOL, EXEC_TOOL
from cifixer.agent.trace import TraceWriter
from cifixer.schemas import (
    ApplyPatchResponse,
    DecisionResponse,
    ExecResponse,
    PolicyInfo,
    VerifyResponse,
    WorkspaceDiffResponse,
)

EXEC_TOOL_SCHEMA = EXEC_TOOL
APPLY_PATCH_TOOL_SCHEMA = APPLY_PATCH_TOOL


def reply(
    content: str | None = None,
    calls: Iterable[tuple[str, str]] = (),
    tokens_in: int = 1000,
    tokens_out: int = 50,
) -> LLMReply:
    """A scripted model reply. `calls` are (tool name, raw JSON arguments)."""
    tcs = [ToolCallReq(f"t{i}", name, args) for i, (name, args) in enumerate(calls)]
    return LLMReply(
        content=content,
        tool_calls=tcs,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_s=0.01,
        finish_reason="tool_calls" if tcs else "stop",
    )


class ScriptedLLM:
    def __init__(self, replies: Iterable[LLMReply], trace: TraceWriter) -> None:
        self.replies = list(replies)
        self.trace = trace
        self.seen: list[tuple[str, list[dict[str, Any]]]] = []  # (node, messages sent)
        self.tools_seen: list[list[str]] = []  # tool names offered per call (M3c)

    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], node: str, budget: Budget
    ) -> LLMReply:
        budget.check()
        if not self.replies:
            raise AssertionError(f"script exhausted at node {node}")
        self.seen.append((node, copy.deepcopy(messages)))
        self.tools_seen.append([t["function"]["name"] for t in tools])
        return finish_call(self.trace, budget, node, self.replies.pop(0), tools)

    def assert_done(self) -> None:
        assert not self.replies, f"{len(self.replies)} scripted replies unused"


def exec_out(stdout: str = "", exit_code: int = 0, flags: list[str] | None = None) -> ExecResponse:
    return ExecResponse(
        exit_code=exit_code,
        stdout=f"<<untrusted source=exec:stdout>>\n{stdout}\n<<end source=exec:stdout>>",
        stderr="<<untrusted source=exec:stderr>>\n\n<<end source=exec:stderr>>",
        truncated=False,
        policy=PolicyInfo(allowed=True, rule="allowed:test"),
        flags=flags or [],
    )


def applied(sha: str = "a" * 64) -> ApplyPatchResponse:
    return ApplyPatchResponse(applied=True, patch_sha256=sha, violations=[], error=None)


def rejected(rule: str = "P2", sha: str = "0" * 64) -> ApplyPatchResponse:
    from cifixer.schemas import ViolationOut

    return ApplyPatchResponse(
        applied=False,
        patch_sha256=sha,
        violations=[ViolationOut(rule=rule, file="tests/test_x.py", detail="x")],
        error=None,
    )


def verified(ok: bool) -> VerifyResponse:
    from cifixer.schemas import P9Out

    return VerifyResponse(
        original_cmd_pass=ok,
        suite_new_failures=[] if ok else ["tests/test_x.py::test_a"],
        p9=P9Out(fails_before=True, passes_after=ok),
    )


class FakeExecutor:
    """Scripted executor client: queues per method; records every call."""

    def __init__(
        self,
        execs: Iterable[ExecResponse] = (),
        applies: Iterable[ApplyPatchResponse] = (),
        verifies: Iterable[VerifyResponse] = (),
        edits: Iterable[ApplyPatchResponse] = (),
        context_reads: bool = True,
        decisions: Iterable[DecisionResponse] = (),
        pr_url: str = "http://localhost:3000/cifixer/x/pulls/1",
        session_ids: Iterable[str] = ("s1",),
    ) -> None:
        self.execs = list(execs)
        self.applies = list(applies)
        self.verifies = list(verifies)
        self.edits = list(edits)
        # The patch node's own context reads (M3b: `cd`, `sed -n a,bp file`) get a canned answer
        # without consuming the scripted queue; they are still recorded in `calls`.
        self.context_reads = context_reads
        self.calls: list[tuple[str, Any]] = []
        self.deleted: list[str] = []
        self.decisions = list(decisions)
        self.pr_url = pr_url
        self.session_ids = list(session_ids)
        self.diff_text = ""  # M3c: what workspace_diff returns (wrapped as the executor does)
        self.diff_calls: list[str] = []

    @property
    def model_calls(self) -> list[tuple[str, Any]]:
        """`calls` without the patch node's own context reads."""
        return [
            c for c in self.calls
            if not (c[0] == "exec" and (c[1] == ["cd"] or c[1][:2] == ["sed", "-n"]))
        ]  # fmt: skip

    def create_session(self, job_id: str, run_id: str) -> str:
        self.calls.append(("create_session", job_id))
        return self.session_ids.pop(0) if len(self.session_ids) > 1 else self.session_ids[0]

    # ---- M4 approval endpoints ----
    def approval_request(
        self, run_id: str, session_id: str, patch_sha256: str, summary: str
    ) -> None:
        self.calls.append(
            (
                "approval_request",
                {"run_id": run_id, "session_id": session_id, "patch_sha256": patch_sha256},
            )
        )

    def decision(self, run_id: str, wait_s: int = 30) -> DecisionResponse:
        self.calls.append(("decision", run_id))
        if not self.decisions:
            raise AssertionError("unscripted decision")
        return self.decisions.pop(0)

    def open_pr(self, run_id: str, token: str, title: str, body: str) -> str:
        self.calls.append(("open_pr", {"run_id": run_id, "token": token, "title": title}))
        return self.pr_url

    def exec(self, session_id: str, argv: list[str], timeout_s: int = 600) -> ExecResponse:
        self.calls.append(("exec", argv))
        if self.context_reads and (argv == ["cd"] or argv[:2] == ["sed", "-n"]):
            return exec_out(f"<code {' '.join(argv)}>")
        if not self.execs:
            raise AssertionError(f"unscripted exec {argv}")
        return self.execs.pop(0)

    def apply_patch(self, session_id: str, diff: str) -> ApplyPatchResponse:
        self.calls.append(("apply_patch", diff))
        if not self.applies:
            raise AssertionError("unscripted apply_patch")
        return self.applies.pop(0)

    def apply_edit(self, session_id: str, path: str, old: str, new: str) -> ApplyPatchResponse:
        self.calls.append(("apply_edit", {"path": path, "old": old, "new": new}))
        if not self.edits:
            raise AssertionError("unscripted apply_edit")
        return self.edits.pop(0)

    def verify(
        self, session_id: str, agent_failure_class: str | None, extra_test_ids: list[str]
    ) -> VerifyResponse:
        self.calls.append(("verify", agent_failure_class))
        if not self.verifies:
            raise AssertionError("unscripted verify")
        return self.verifies.pop(0)

    def delete_session(self, session_id: str) -> None:
        self.deleted.append(session_id)

    def workspace_diff(self, session_id: str) -> WorkspaceDiffResponse:
        import hashlib

        self.diff_calls.append(session_id)
        text = f"<<untrusted source=executor:diff>>\n{self.diff_text}\n<<end source=executor:diff>>"
        return WorkspaceDiffResponse(
            diff=text if self.diff_text else "",
            patch_sha256=hashlib.sha256(self.diff_text.encode("utf-8")).hexdigest(),
            truncated=False,
        )


def decided(status: str = "approve", note: str | None = None, token: str | None = "tok",
            via: str | None = "telegram") -> DecisionResponse:  # fmt: skip
    return DecisionResponse(status=status, note=note, token=token if status == "approve" else None,
                            decided_via=via if status != "pending" else None)  # fmt: skip
