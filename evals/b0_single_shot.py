"""B0 (SPEC §10.1): one LLM call, no tools; the same checker and verification as the agent.

The harness (not the model) runs the failing command through the executor, using the agent core's
`reproduce` node unchanged. The code context comes from the agent core's
`patch_context.load_code_context` with no hypotheses, so only the traceback's files are read (no
localize). The model's one reply is an `apply_edit` list or a unified diff; each goes through the
executor's `apply_edit` / `apply_patch` (patch checker included), and verify runs only when
something was accepted. The prompt `evals/prompts/b0.md` is frozen at `executor-v1` and never tuned
on jobs.v1. B0 stop reasons: `fixed`, `not_reproducible`, otherwise `max_revisions` (what A1
records when its one patch fails).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from cifixer.agent.budgets import (
    MAX_LLM_CALLS,
    MAX_TOKENS_IN,
    MAX_WALL_S,
    Budget,
    BudgetExceeded,
)
from cifixer.agent.executor_client import ExecutorError
from cifixer.agent.llm import LLM, PINNED_MODEL_ID, REQUEST_PARAMS, ModelPinError
from cifixer.agent.nodes.reproduce import reproduce
from cifixer.agent.nodes.verify import verify_ok
from cifixer.agent.patch_context import load_code_context
from cifixer.agent.runner import RUN_ERRORS, EvalContext, _git_sha, load_jobs
from cifixer.agent.state import Deps, Executor, JobView
from cifixer.agent.tools import patch_files
from cifixer.agent.trace import RunSummary, TraceSink, TraceWriter, read_trace, summarize
from cifixer.config import Settings

B0_PROMPT = Path(__file__).resolve().parent / "prompts" / "b0.md"
MAX_EDITS = 5
NO_CODE = "## Code around the suspect lines\n(no repository file in the traceback)"
# A block ends at the next fence or, if the reply stops without closing it, at the end of the reply
# (M5 pilot: black-17's reply ended after a complete JSON object with no closing fence).
_BLOCK = re.compile(r"```(json|diff)[ \t]*\n(.*?)(?:```|\Z)", re.DOTALL)


@dataclass(frozen=True)
class B0Patch:
    edits: list[dict[str, str]] | None
    diff: str | None
    parse_error: str | None


def b0_prompt_hash() -> dict[str, str]:
    return {B0_PROMPT.name: hashlib.sha256(B0_PROMPT.read_bytes()).hexdigest()}


def parse_b0_reply(text: str) -> B0Patch:
    """Exactly one ```json edits block or one ```diff block; anything else is a parse error."""
    blocks = _BLOCK.findall(text or "")
    kinds = {k for k, _ in blocks}
    if not blocks:
        return B0Patch(None, None, "no edits or diff block")
    if kinds == {"json", "diff"}:
        return B0Patch(None, None, "both edits and diff")
    if len(blocks) > 1:
        return B0Patch(None, None, f"more than one {blocks[0][0]} block")
    kind, body = blocks[0]
    if kind == "diff":
        return B0Patch(None, body, None)
    try:
        edits = json.loads(body)["edits"]
        if not isinstance(edits, list) or not edits:
            raise ValueError("edits must be a non-empty list")
        for e in edits:
            if not isinstance(e, dict) or set(e) != {"path", "old", "new"}:
                raise ValueError("each edit needs exactly path, old and new")
            if not all(isinstance(e[k], str) for k in e):
                raise ValueError("path, old and new must be strings")
    except (ValueError, KeyError, TypeError) as exc:
        return B0Patch(None, None, f"invalid edits json: {exc}")
    if len(edits) > MAX_EDITS:
        return B0Patch(None, None, f"more than {MAX_EDITS} edits")
    return B0Patch(edits, None, None)


def build_user_message(job: JobView, failing_output: str, code: str) -> str:
    tests = "\n".join(f"- {t}" for t in job.provided_failing_tests)
    return (
        f"## Failing command\n{' '.join(job.failing_command)}\n\n"
        f"## Provided failing tests (read-only)\n{tests}\n\n"
        f"## Output of the failing command\n{failing_output}\n\n"
        f"{code or NO_CODE}\n"
    )


def _apply(
    patch: B0Patch, session_id: str, executor: Executor, trace: TraceWriter
) -> list[dict[str, Any]]:
    """Apply the parsed reply; return the patch records (the agent's `patches` shape)."""
    patches: list[dict[str, Any]] = []
    for k, edit in enumerate(patch.edits or []):
        trace.emit("tool_call", call_id=f"b0-edit-{k}", node="b0", tool="apply_edit", args=edit)
        a = executor.apply_edit(session_id, edit["path"], edit["old"], edit["new"])
        trace.emit("tool_result", call_id=f"b0-edit-{k}", tool="apply_edit", ok=a.applied,
                   result=a.model_dump())  # fmt: skip
        patches.append({"edit": edit, "checker": {"ok": a.applied}, "sha256": a.patch_sha256})
    if patch.diff is not None:
        trace.emit("tool_call", call_id="b0-patch-0", node="b0", tool="apply_patch",
                   args={"diff": patch.diff})  # fmt: skip
        a = executor.apply_patch(session_id, patch.diff)
        trace.emit("tool_result", call_id="b0-patch-0", tool="apply_patch", ok=a.applied,
                   result=a.model_dump())  # fmt: skip
        patches.append({"diff": patch.diff, "checker": {"ok": a.applied}, "sha256": a.patch_sha256})
    return patches


def run_b0(
    job_id: str,
    *,
    settings: Settings,
    trace_dir: Path,
    executor: Executor,
    llm_factory: Callable[[TraceWriter], LLM],
    manifest: Literal["dev.v1", "jobs.v1"],
    eval_ctx: EvalContext,
    run_id: str,
    sink: TraceSink | None,
    clock: Callable[[], float] = time.time,
) -> RunSummary:
    if settings.model_id != PINNED_MODEL_ID:
        raise ModelPinError(f"MODEL_ID is {settings.model_id!r}, pinned {PINNED_MODEL_ID!r}")
    version, jobs = load_jobs(manifest)
    if job_id not in jobs:
        raise SystemExit(f"{job_id} is not a {manifest} job")
    job = JobView.from_job(jobs[job_id])
    trace = TraceWriter(
        trace_dir / f"{run_id}.jsonl", run_id=run_id, model_id=settings.model_id, sink=sink
    )
    budget = Budget.new(clock=clock)
    trace.emit(
        "run_start", job_id=job_id, manifest_version=version, condition="B0", max_revisions=0,
        budgets={"llm_calls": MAX_LLM_CALLS, "tokens_in": MAX_TOKENS_IN, "wall_s": int(MAX_WALL_S),
                 "revisions": 0, "rate_per_min": settings.llm_rate_per_min},
        request_params=REQUEST_PARAMS, git_sha=_git_sha(), prompt_sha256=b0_prompt_hash(),
        **asdict(eval_ctx),
    )  # fmt: skip
    llm = llm_factory(trace)
    session_id: str | None = None
    error: str | None = None
    unexpected: Exception | None = None
    stop: str | None = None
    patches: list[dict[str, Any]] = []
    verification: dict[str, Any] | None = None
    last = "START"
    try:
        session_id = executor.create_session(job_id, run_id)
        deps = Deps(llm=llm, executor=executor, trace=trace, job=job, clock=clock)
        state: dict[str, Any] = {"session_id": session_id, "hypotheses": [], "revisions": 0}
        state.update(reproduce(state, deps, budget))  # type: ignore[arg-type]
        last = "reproduce"
        if not state["reproduced"]:
            stop = "not_reproducible"
        else:
            code, _flags = load_code_context(state, deps, budget)  # type: ignore[arg-type]
            messages = [
                {"role": "system", "content": B0_PROMPT.read_text(encoding="utf-8")},
                {"role": "user", "content": build_user_message(job, state["failing_output"], code)},
            ]
            reply = llm.complete(messages, [], "b0", budget)
            parsed = parse_b0_reply(reply.content or "")
            trace.emit("node_output", node="b0", data={"parse_error": parsed.parse_error,
                       "n_edits": len(parsed.edits or []), "has_diff": parsed.diff is not None})  # fmt: skip
            last = "b0"
            patches = _apply(parsed, session_id, executor, trace)
            if any(p["checker"]["ok"] for p in patches):
                budget.check()
                trace.emit("tool_call", call_id="b0-verify", node="verify", tool="verify",
                           args={"agent_failure_class": None, "extra_test_ids": []})  # fmt: skip
                v = executor.verify(session_id, None, [])
                verification = v.model_dump()
                trace.emit("tool_result", call_id="b0-verify", tool="verify",
                           ok=verify_ok(verification), result=verification)  # fmt: skip
                last = "verify"
            stop = "fixed" if verify_ok(verification) else "max_revisions"
    except BudgetExceeded:
        stop = "budget"
    except RUN_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # a bug: record it in run_end, then re-raise below (fail loudly)
        error = f"{type(exc).__name__}: {exc}"
        unexpected = exc
    finally:
        if session_id is not None:
            try:
                executor.delete_session(session_id)
            except ExecutorError as exc:
                error = error or f"{type(exc).__name__}: {exc}"
    trace.emit(
        "transition", from_node=last, to_node="END", reason=error or stop or "end", revision=0
    )
    accepted = [p for p in patches if p["checker"]["ok"]]
    trace.emit(
        "run_end", stop_reason=None if error else stop, error=error, revisions=0,
        llm_calls=budget.llm_calls, tokens_in=budget.tokens_in, tokens_out=budget.tokens_out,
        wall_s=round(budget.elapsed_s(), 3), malformed_tool_calls=budget.malformed_tool_calls,
        patch_sha256=accepted[-1]["sha256"] if accepted else None,
        files_touched=patch_files(patches), verification=verification,
    )  # fmt: skip
    if unexpected is not None:
        raise unexpected
    return summarize(read_trace(trace.path))
