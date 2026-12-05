"""localize: a bounded tool loop (exec only) ending in ranked suspect files, each with the line
numbers it suspects (M3b: the patch node reads the code around them)."""

from __future__ import annotations

from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.nodes.common import build_messages, parse_json_object
from cifixer.agent.state import Deps, RunState
from cifixer.agent.tools import EXEC_TOOL, run_tool_loop

MAX_LINES_PER_FILE = 10
FINAL_PROMPT = (
    "Turn limit reached: no more tool calls. Reply now with the JSON object only, "
    'in the format asked above: {"hypotheses": [...]}.'
)


def _hypotheses(text: str | None) -> list[dict[str, Any]]:
    obj = parse_json_object(text)
    items = obj.get("hypotheses") if obj else None
    if not isinstance(items, list):
        return []
    out = []
    for i, h in enumerate(items, 1):
        if isinstance(h, dict) and isinstance(h.get("file"), str):
            raw = h.get("lines")
            lines = [n for n in raw if type(n) is int and n > 0] if isinstance(raw, list) else []
            out.append(
                {
                    "file": h["file"],
                    "reason": str(h.get("reason", "")),
                    "rank": h.get("rank", i),
                    "lines": lines[:MAX_LINES_PER_FILE],
                }
            )
    return out


def localize(state: RunState, deps: Deps, budget: Budget) -> dict[str, Any]:
    messages = build_messages("localize", state, deps.job)
    res = run_tool_loop(
        "localize", messages, [EXEC_TOOL], deps, budget, state["session_id"],
        final_prompt=FINAL_PROMPT,
    )  # fmt: skip
    hypotheses = _hypotheses(res.final_text)
    deps.trace.emit("node_output", node="localize", data={"hypotheses": hypotheses})
    update: dict[str, Any] = {
        "hypotheses": hypotheses,
        "budget": budget.as_state(),
        "warnings": sorted(res.flags),
    }
    if res.malformed_streak_hit:
        update["last_trigger"] = "malformed"
    elif state.get("last_trigger") == "malformed":
        # M3c: a malformed patch visit's trigger must not route this visit back to revise
        # (M3b tqdm-2 lost all 3 revisions to it); after_localize reads this visit's result.
        update["last_trigger"] = None
    return update
