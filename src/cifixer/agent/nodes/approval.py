"""Approval nodes (SPEC §5.3; M4 D3, D5, D6).

    done -> submit_approval -> request_approval -> open_pr                (approve)
                                                -> reopen_session -> revise (reject, revisions left)
                                                -> give_up "rejected"      (reject at the cap)

`submit_approval` runs once: in live mode it asks the executor to record the approval request
(the executor reads the accepted diff from the session itself, R4) and notes the time.
`request_approval` only calls `interrupt()`: LangGraph re-runs an interrupted node from its first
line on resume, so nothing with side effects comes before it. After the human decision it takes
the wait out of the wall budget (D5).

Eval mode (`approval_mode="eval"`, the default) never requests approval and never opens a PR: the
run stops at the interrupt and the runner never resumes it.

Payload: `patch_sha256` (the executor's hash of the cumulative workspace diff after the last
accepted patch) is the binding value. `diff` (accepted diffs in order) and `edits` (accepted
apply_edit calls) are informational: the approval page shows the executor's stored diff, never
these. `warnings` come from checkpointed state (R2).
"""

from __future__ import annotations

import json
from typing import Any

from langgraph.types import interrupt

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, RunState
from cifixer.agent.tools import patch_files


def approval_payload(state: RunState, deps: Deps) -> dict[str, Any]:
    patches = state.get("patches", [])
    return {
        "run_id": state["run_id"],
        "patch_sha256": state.get("patch_sha256"),
        "diff": [p["diff"] for p in patches if p["checker"]["ok"] and p["diff"]],
        "edits": [p["edit"] for p in patches if p["checker"]["ok"] and p.get("edit")],
        "verification": state.get("verification"),
        "warnings": list(state.get("warnings") or []),
    }


def _summary(state: RunState) -> str:
    v = state.get("verification") or {}
    files = patch_files(state.get("patches", []))
    return (
        f"files: {', '.join(files) or '-'}; failing command passes: {v.get('original_cmd_pass')}; "
        f"new suite failures: {len(v.get('suite_new_failures') or [])}; "
        f"revisions: {state.get('revisions', 0)}"
    )[:2000]


def _traced(deps: Deps, tool: str, call_id: str, node: str, args: dict[str, Any], fn):  # noqa: ANN001, ANN202
    deps.trace.emit("tool_call", call_id=call_id, node=node, tool=tool, args=args)
    result = fn()
    deps.trace.emit("tool_result", call_id=call_id, tool=tool, ok=True, result=result or {})
    return result


def submit_approval(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    if state.get("approval_mode") == "live":
        args = {
            "run_id": state["run_id"], "session_id": state["session_id"],
            "patch_sha256": state.get("patch_sha256"), "summary": _summary(state),
        }  # fmt: skip
        _traced(
            deps, "approval_request", f"approval-{state.get('revisions', 0)}", "submit_approval",
            args, lambda: deps.executor.approval_request(**args) or {"ok": True},
        )  # fmt: skip
    return {"approval_requested_at": deps.clock(), "approval": None}


def _decision(raw: Any) -> dict[str, Any]:
    """Only the exact string "approve" is an approval; anything else is a reject."""
    d = raw if isinstance(raw, dict) else {}
    approve = d.get("decision") == "approve"
    note = d.get("note")
    return {
        "decision": "approve" if approve else "reject",
        "note": str(note)[:2000] if note and not approve else None,
        "token": d.get("token") if approve else None,
    }


def request_approval(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    raw = interrupt(approval_payload(state, deps))
    requested = state.get("approval_requested_at")
    if requested is not None:
        budget.pause(deps.clock() - float(requested))
    decision = _decision(raw) | {"patch_sha256": state.get("patch_sha256")}
    update: dict[str, Any] = {"approval": decision}
    if decision["decision"] == "reject":
        update["last_trigger"] = "rejected"
        if state.get("revisions", 0) >= state.get("max_revisions", 0):
            update["stop_reason"] = "rejected"
    return update


def reopen_session(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    """After a reject the old session is gone (deleted at the interrupt): open a fresh one. The
    rejected patch is not reapplied (D6)."""
    args = {"job_id": state["job_id"], "run_id": state["run_id"]}
    sid = _traced(
        deps, "create_session", f"reopen-{state.get('revisions', 0)}", "reopen_session", args,
        lambda: {"session_id": deps.executor.create_session(**args)},
    )["session_id"]  # fmt: skip
    return {
        "session_id": sid, "patch_sha256": None, "verification": None, "last_apply": None,
        "stop_reason": None,
    }  # fmt: skip


def open_pr_node(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    """Title and body are built here from state (never by the model); the executor checks the
    token against its stored hash and scans both (G5, G8)."""
    approval = state.get("approval") or {}
    test_id = deps.job.failure_signature.get("test_id", "")
    title = f"Fix {state['job_id']}: {test_id}"[:200]
    body = "\n".join(
        [
            f"Automated fix for `{test_id}`, opened by cifixer after human approval.",
            "",
            f"- run: `{state['run_id']}`",
            f"- patch sha256: `{state.get('patch_sha256')}`",
            f"- verification: `{json.dumps(state.get('verification'), sort_keys=True)}`",
            f"- revisions: {state.get('revisions', 0)}",
        ]
    )
    args = {"run_id": state["run_id"], "title": title, "body": body}
    url = _traced(
        deps, "open_pr", "open-pr", "open_pr", args,
        lambda: {"pr_url": deps.executor.open_pr(token=approval.get("token"), **args)},
    )["pr_url"]  # fmt: skip
    return {"pr_url": url}
