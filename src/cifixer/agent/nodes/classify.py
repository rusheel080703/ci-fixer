"""classify: the agent's own failure class (one LLM call). A metric only: verify and P9 use the
manifest's class. Anything other than one of the 4 classes is recorded as None."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages, parse_json_object
from cifixer.agent.state import Deps, RunState

CLASSES = frozenset({"code", "test", "dependency", "environment"})


def classify(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    reply = deps.llm.complete(build_messages("classify", state, deps.job), [], "classify", budget)
    obj = parse_json_object(reply.content)
    value = obj.get("failure_class") if obj else None
    failure_class = value if value in CLASSES else None
    data: dict[str, Any] = {"failure_class": failure_class}
    if failure_class is None:
        data["raw"] = reply.content
    deps.trace.emit("node_output", node="classify", data=data)
    return {"failure_class": failure_class, "budget": budget.as_state()}
