"""patch: a bounded tool loop (exec + apply_patch) that ends on the first accepted patch.

Inside one visit a rejected or failed apply_patch goes back to the model as a tool result and is
not a revision. Leaving the visit without an accepted patch sets `last_trigger`, and the graph
sends the run to revise (one revision) or give_up."""

from __future__ import annotations

import hashlib
from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages
from cifixer.agent.state import Deps, RunState
from cifixer.agent.tools import APPLY_PATCH_TOOL, EXEC_TOOL, run_tool_loop


def patch(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    messages = build_messages("patch", state, deps.job)
    res = run_tool_loop(
        "patch", messages, [EXEC_TOOL, APPLY_PATCH_TOOL], deps, budget, state["session_id"]
    )
    patches = list(state.get("patches", []))
    for a in res.attempts:
        r = a["result"]
        patches.append(
            {
                "patch_id": len(patches) + 1,
                "sha256": hashlib.sha256(a["diff"].encode("utf-8")).hexdigest(),
                "diff": a["diff"],
                "checker": {"ok": r.applied, "violations": [v.model_dump() for v in r.violations]},
                "error": r.error,
            }
        )
    update: dict[str, Any] = {"patches": patches, "budget": budget.as_state()}
    last = res.attempts[-1]["result"] if res.attempts else None
    if last is not None:
        update["last_apply"] = last.model_dump()
    if res.applied is not None:
        update |= {"patch_sha256": res.applied.patch_sha256, "last_trigger": None}
        return update
    update["patch_sha256"] = state.get("patch_sha256")
    if res.malformed_streak_hit:
        update["last_trigger"] = "malformed"
    elif last is None:
        update["last_trigger"] = "no_patch"
    else:
        update["last_trigger"] = "checker" if last.violations else "apply_error"
    return update
