"""revise: count one revision and record why the last attempt failed (one LLM call that
summarizes the evidence for the next visit). Routing back to localize or patch is decided by the
graph from `last_trigger`, not by the model.

M3c (diagnosis of the M3b round-2 failures): revise first fetches the accepted cumulative diff
from the executor (it stays applied in the workspace across revisions) and stores it in
`accepted_diff`; every revision entry gets a deterministic `outcome` and the diff's hash, so the
next node sees the failing tests with their output, the applied diff and what was already tried
(`common.build_messages`), not only the model's own summary."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages, parse_json_object
from cifixer.agent.state import Deps, RunState

SUMMARY_CHARS = 2000
APPLY_ERROR_CHARS = 200


def _failing(verification: dict[str, Any] | None, kind: str) -> list[str]:
    return [f["test_id"] for f in (verification or {}).get("failures", []) if f["kind"] == kind]


def outcome(state: RunState) -> str:
    """What the last attempt did, from state only (no model text)."""
    trigger = state.get("last_trigger")
    if trigger == "test_failure":
        v = state.get("verification") or {}
        provided = _failing(v, "provided")
        return (
            f"verify failed; provided tests still failing: {provided}; "
            f"new suite failures: {list(v.get('suite_new_failures') or [])}"
        )
    last = state.get("last_apply") or {}
    if trigger == "checker":
        parts = [f"{x['rule']} {x['file']}: {x['detail']}" for x in last.get("violations", [])]
        return "checker refused: " + "; ".join(parts)
    if trigger == "apply_error":
        return f"apply error: {str(last.get('error'))[:APPLY_ERROR_CHARS]}"
    if trigger == "malformed":
        return "patch step ended on 3 malformed tool calls"
    if trigger == "rejected":
        return f"human reviewer rejected: {(state.get('approval') or {}).get('note')}"
    return "no accepted change in the patch step"


def _evidence(state: RunState) -> dict[str, Any]:
    trigger = state.get("last_trigger")
    if trigger == "test_failure":
        v = state.get("verification") or {}
        return {
            "original_cmd_pass": v.get("original_cmd_pass"),
            "suite_new_failures": v.get("suite_new_failures"),
            "failing": _failing(v, "provided"),
        }
    if trigger in ("checker", "apply_error"):
        return {"last_apply": state.get("last_apply")}
    if trigger == "rejected":  # M4 (R8): the human reviewer's note is the revision hint
        approval = state.get("approval") or {}
        return {"note": approval.get("note"), "rejected_patch_sha256": approval.get("patch_sha256")}
    return {}


def revise(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    n = state.get("revisions", 0) + 1
    budget.check()
    call_id = f"revise-diff-{n}"
    deps.trace.emit(
        "tool_call", call_id=call_id, node="revise", tool="workspace_diff",
        args={"session_id": state["session_id"]},
    )  # fmt: skip
    wd = deps.executor.workspace_diff(state["session_id"])
    deps.trace.emit(
        "tool_result", call_id=call_id, tool="workspace_diff", ok=True, result=wd.model_dump()
    )
    accepted = wd.diff or None
    seen: RunState = {**state, "accepted_diff": accepted}
    reply = deps.llm.complete(build_messages("revise", seen, deps.job), [], "revise", budget)
    obj = parse_json_object(reply.content)
    summary = str(obj.get("summary")) if obj and "summary" in obj else (reply.content or "")
    entry = {
        "n": n,
        "trigger": state.get("last_trigger"),
        "evidence": _evidence(state),
        "outcome": outcome(state),
        "diff_sha256": wd.patch_sha256,
        "summary": summary[:SUMMARY_CHARS],
    }
    deps.trace.emit("node_output", node="revise", data=entry)
    return {
        "revisions": n,
        "revision_log": [*state.get("revision_log", []), entry],
        "accepted_diff": accepted,
        "warnings": sorted(wd.flags),
        "budget": budget.as_state(),
    }
