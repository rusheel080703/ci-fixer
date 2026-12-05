"""revise: count one revision and record why the last attempt failed (one LLM call that
summarizes the evidence for the next visit). Routing back to localize or patch is decided by the
graph from `last_trigger`, not by the model."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages, parse_json_object
from cifixer.agent.state import Deps, RunState

SUMMARY_CHARS = 2000


def _evidence(state: RunState) -> dict[str, Any]:
    trigger = state.get("last_trigger")
    if trigger == "test_failure":
        return {"verification": state.get("verification")}
    if trigger in ("checker", "apply_error"):
        return {"last_apply": state.get("last_apply")}
    if trigger == "rejected":  # M4 (R8): the human reviewer's note is the revision hint
        approval = state.get("approval") or {}
        return {"note": approval.get("note"), "rejected_patch_sha256": approval.get("patch_sha256")}
    return {}


def revise(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    n = state.get("revisions", 0) + 1
    reply = deps.llm.complete(build_messages("revise", state, deps.job), [], "revise", budget)
    obj = parse_json_object(reply.content)
    summary = str(obj.get("summary")) if obj and "summary" in obj else (reply.content or "")
    entry = {
        "n": n,
        "trigger": state.get("last_trigger"),
        "evidence": _evidence(state),
        "summary": summary[:SUMMARY_CHARS],
    }
    deps.trace.emit("node_output", node="revise", data=entry)
    return {
        "revisions": n,
        "revision_log": [*state.get("revision_log", []), entry],
        "budget": budget.as_state(),
    }
