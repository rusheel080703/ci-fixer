"""The agent graph (SPEC §5.2):

    classify -> reproduce -> localize -> patch -> verify -> {done -> submit_approval
                                                            | revise -> patch (test_failure, checker, apply_error, rejected) | localize | give_up}
    submit_approval -> request_approval (interrupt) -> {open_pr (approve)
                                                        | reopen_session -> revise (reject)
                                                        | give_up "rejected" (reject at cap)}

reproduce without a match ends the run (`not_reproducible`). `request_approval` pauses the run
with interrupt(); eval runs are never resumed. M4: approval nodes in nodes/approval.py.

Every node is wrapped by `guarded`: it rebuilds the Budget from `state["budget"]` (counters survive
checkpoints, M3 Decision 8), turns a G7 cap into `stop_reason="budget"` and routes to give_up, and
traces the transition into the node (except once for the node a resume re-runs, R3).

Revisions (M3 Decision 11): inside one patch visit a rejected apply_patch is not a revision.
Leaving patch without an accepted patch, or a failed verify, goes to revise (one revision) while
`revisions < max_revisions`, else to give_up with `stop_reason="max_revisions"`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from cifixer.agent.budgets import Budget, BudgetExceeded
from cifixer.agent.nodes import classify, localize, patch, reproduce, revise, verify, verify_ok
from cifixer.agent.nodes.approval import (
    open_pr_node,
    reopen_session,
    request_approval,
    submit_approval,
)
from cifixer.agent.state import Deps, RunState

NodeFn = Callable[[RunState, Deps, Budget], dict[str, Any]]


def done(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    return {"stop_reason": "fixed"}


def give_up(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    return {"stop_reason": state.get("stop_reason") or "max_revisions"}


def deps_of(config: RunnableConfig) -> Deps:
    return config["configurable"]["deps"]


def guarded(name: str, fn: NodeFn) -> Callable[[RunState, RunnableConfig], dict[str, Any]]:
    def run(state: RunState, config: RunnableConfig) -> dict[str, Any]:
        deps = deps_of(config)
        if deps.skip_transition_once == name:
            deps.skip_transition_once = None  # traced before the interrupt (M3 deferred minor 3)
        else:
            deps.trace.emit(
                "transition",
                from_node=state.get("last_node") or "START",
                to_node=name,
                reason=state.get("last_trigger") or "next",
                revision=state.get("revisions", 0),
            )
        budget = Budget.from_state(state["budget"], clock=deps.clock)
        try:
            update = fn(state, deps, budget)
        except BudgetExceeded as exc:
            update = {"stop_reason": "budget", "budget_cap": exc.cap}
        return {**update, "budget": budget.as_state(), "last_node": name}

    run.__name__ = name
    return run


def _stopped(state: RunState) -> bool:
    return state.get("stop_reason") == "budget"


def _failed(state: RunState) -> Literal["revise", "give_up"]:
    return "revise" if state.get("revisions", 0) < state.get("max_revisions", 0) else "give_up"


def after_classify(state: RunState) -> Literal["reproduce", "give_up"]:
    return "give_up" if _stopped(state) else "reproduce"


def after_reproduce(state: RunState) -> Literal["localize", "give_up", "end"]:
    if _stopped(state):
        return "give_up"
    return "localize" if state.get("reproduced") else "end"


def after_localize(state: RunState) -> Literal["patch", "revise", "give_up"]:
    if _stopped(state):
        return "give_up"
    return _failed(state) if state.get("last_trigger") == "malformed" else "patch"


def after_patch(state: RunState) -> Literal["verify", "revise", "give_up"]:
    if _stopped(state):
        return "give_up"
    return "verify" if state.get("last_trigger") is None else _failed(state)


def after_verify(state: RunState) -> Literal["done", "revise", "give_up"]:
    if _stopped(state):
        return "give_up"
    return "done" if verify_ok(state.get("verification")) else _failed(state)


def after_revise(state: RunState) -> Literal["localize", "patch", "give_up"]:
    if _stopped(state):
        return "give_up"
    trigger = state.get("last_trigger")
    # M3c: a failed verify goes back to patch with the failing tests' output and the applied diff
    # (localize revisits re-explored from scratch in M3b); no accepted change -> localize again.
    if trigger in ("test_failure", "checker", "apply_error", "rejected"):
        return "patch"
    return "localize"


def after_request_approval(state: RunState) -> Literal["open_pr", "reopen_session", "give_up"]:
    approval = state.get("approval") or {}
    if approval.get("decision") == "approve":
        return "open_pr"
    return "give_up" if state.get("stop_reason") == "rejected" else "reopen_session"


NODES: dict[str, NodeFn] = {
    "classify": classify,
    "reproduce": reproduce,
    "localize": localize,
    "patch": patch,
    "verify": verify,
    "revise": revise,
    "done": done,
    "give_up": give_up,
    "submit_approval": submit_approval,
    "request_approval": request_approval,
    "reopen_session": reopen_session,
    "open_pr": open_pr_node,
}


def build_graph(
    checkpointer: BaseCheckpointSaver, interrupt_before: list[str] | None = None
) -> CompiledStateGraph:
    g = StateGraph(RunState)
    for name, fn in NODES.items():
        g.add_node(name, guarded(name, fn))
    g.add_edge(START, "classify")
    g.add_conditional_edges("classify", after_classify)
    g.add_conditional_edges(
        "reproduce", after_reproduce, {"localize": "localize", "give_up": "give_up", "end": END}
    )
    g.add_conditional_edges("localize", after_localize)
    g.add_conditional_edges("patch", after_patch)
    g.add_conditional_edges("verify", after_verify)
    g.add_conditional_edges("revise", after_revise)
    g.add_edge("done", "submit_approval")
    g.add_edge("submit_approval", "request_approval")
    g.add_conditional_edges("request_approval", after_request_approval)
    g.add_edge("reopen_session", "revise")
    g.add_edge("open_pr", END)
    g.add_edge("give_up", END)
    return g.compile(checkpointer=checkpointer, interrupt_before=interrupt_before or [])


__all__ = ["build_graph", "deps_of", "guarded", "verify_ok"]
