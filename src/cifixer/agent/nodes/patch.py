"""patch: a bounded tool loop (apply_edit, apply_patch, at most 2 exec reads; M3b). It ends on the
first accepted apply_patch, on a reply without tool calls, or at the turn limit; an accepted
apply_edit does not end it, so a fix can take several edits.

Inside one visit a rejected or failed write goes back to the model as a tool result and is
not a revision. Leaving the visit without an accepted patch sets `last_trigger`, and the graph
sends the run to revise (one revision) or give_up."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages
from cifixer.agent.patch_context import load_code_context
from cifixer.agent.state import Deps, RunState
from cifixer.agent.tools import (
    APPLY_EDIT_TOOL,
    APPLY_PATCH_TOOL,
    EXEC_TOOL,
    PATCH_MAX_EXEC,
    run_tool_loop,
)

PATCH_TOOLS = [EXEC_TOOL, APPLY_EDIT_TOOL, APPLY_PATCH_TOOL]


def patch(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    messages = build_messages("patch", state, deps.job)
    code, ctx_flags = load_code_context(state, deps, budget)  # M3b: the node's own traced reads
    if code:
        messages[-1]["content"] += "\n\n" + code
    res = run_tool_loop(
        "patch", messages, PATCH_TOOLS, deps, budget, state["session_id"], max_exec=PATCH_MAX_EXEC
    )
    patches = list(state.get("patches", []))
    for a in res.attempts:
        r = a["result"]
        body = a["diff"] if a["diff"] is not None else json.dumps(a["edit"], sort_keys=True)
        patches.append(
            {
                "patch_id": len(patches) + 1,
                "tool": a["tool"],
                "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "diff": a["diff"],
                "edit": a["edit"],
                "checker": {"ok": r.applied, "violations": [v.model_dump() for v in r.violations]},
                "error": r.error,
            }
        )
    update: dict[str, Any] = {
        "patches": patches,
        "budget": budget.as_state(),
        "warnings": sorted(ctx_flags | res.flags),
    }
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
