"""verify: ask the executor to verify the accepted diff (fresh containers, manifest class, P9).
No LLM call. SPEC §5.2: success needs the original command to pass, no new suite failures and,
when P9 applies (the executor returns `p9`), the provided tests failing before and passing after."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, RunState


def verify_ok(verification: dict[str, Any] | None) -> bool:
    if not verification:
        return False
    p9 = verification.get("p9")
    p9_ok = p9 is None or bool(p9["fails_before"] and p9["passes_after"])
    return (
        bool(verification["original_cmd_pass"]) and not verification["suite_new_failures"] and p9_ok
    )


def verify(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    budget.check()
    call_id = f"verify-{budget.llm_calls}-{state.get('revisions', 0)}"
    fc = state.get("failure_class")
    deps.trace.emit(
        "tool_call", call_id=call_id, node="verify", tool="verify",
        args={"agent_failure_class": fc, "extra_test_ids": []},
    )  # fmt: skip
    v = deps.executor.verify(state["session_id"], fc, [])
    result = v.model_dump()
    ok = verify_ok(result)
    deps.trace.emit("tool_result", call_id=call_id, tool="verify", ok=ok, result=result)
    return {
        "verification": result,
        "last_trigger": None if ok else "test_failure",
        "budget": budget.as_state(),
        "warnings": sorted(v.flags),  # M3c: injection flags in the failure excerpts
    }
