"""reproduce: run the job's failing command through the executor and compare the failure
signature with the manifest's. No LLM call."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, RunState
from cifixer.testoutput import parse_failure_signature

OUTPUT_KEEP_CHARS = 6000


def reproduce(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    budget.check()
    argv = deps.job.failing_command
    call_id = f"reproduce-{budget.llm_calls}"
    deps.trace.emit(
        "tool_call", call_id=call_id, node="reproduce", tool="exec", args={"argv": argv}
    )
    r = deps.executor.exec(state["session_id"], argv)
    deps.trace.emit(
        "tool_result", call_id=call_id, tool="exec", ok=r.policy.allowed, result=r.model_dump()
    )
    text = f"{r.stdout}\n{r.stderr}"
    sig = parse_failure_signature(text)
    want_id = deps.job.failure_signature["test_id"]
    want_exc = deps.job.failure_signature["exception_type"]
    reproduced = r.exit_code != 0 and any(
        t == want_id and (e == want_exc or "Unknown" in (e, want_exc)) for t, e in sig
    )
    observed = {"exit_code": r.exit_code, "tests": sorted([t, e] for t, e in sig)}
    deps.trace.emit(
        "node_output", node="reproduce",
        data={"reproduced": reproduced, "observed_signature": observed},
    )  # fmt: skip
    update: dict[str, Any] = {
        "reproduced": reproduced,
        "observed_signature": observed,
        "failing_output": text[-OUTPUT_KEEP_CHARS:],
        "budget": budget.as_state(),
        "warnings": sorted(r.flags),
    }
    if not reproduced:
        update["stop_reason"] = "not_reproducible"
    return update
