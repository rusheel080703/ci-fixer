"""request_approval: pause the run with interrupt() (SPEC §5.3). In M3 the runner stops here; the
approval service and open_pr come in M4.

Payload: `patch_sha256` (the executor's hash of the cumulative workspace diff after the last
accepted patch) is the binding value. `diff` is the list of accepted diffs in order and `edits`
the accepted apply_edit calls (M3b); both are only informational: M4's approval page gets the authoritative cumulative diff from the executor, never
through exec (exec output is capped at 8,000 chars). `warnings` are the injection flags the
executor raised on any tool output in this run.
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, RunState
from cifixer.agent.trace import read_trace
from cifixer.schemas import ToolResult


def approval_payload(state: RunState, deps: Deps) -> dict[str, Any]:
    flags: set[str] = set()
    if deps.trace.path.exists():
        for e in read_trace(deps.trace.path):
            if isinstance(e, ToolResult) and e.tool == "exec":
                flags.update(e.result.get("flags", []))
    return {
        "run_id": state["run_id"],
        "patch_sha256": state.get("patch_sha256"),
        "diff": [p["diff"] for p in state.get("patches", []) if p["checker"]["ok"] and p["diff"]],
        "edits": [
            p["edit"] for p in state.get("patches", []) if p["checker"]["ok"] and p.get("edit")
        ],
        "verification": state.get("verification"),
        "warnings": sorted(flags),
    }


def request_approval(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    decision = interrupt(approval_payload(state, deps))
    return {"approval": decision}
