"""Per-run JSONL trace (M3): one line per LLM call, tool call, tool result, node output and node
transition, framed by one `run_start` and one `run_end`. Event models live in `schemas.py` so the
M5 metrics and the M6 outcome classifier parse the same types. Lines are only ever appended."""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cifixer.schemas import (
    TRACE_EVENT,
    LLMCall,
    NodeOutput,
    RunEnd,
    RunStart,
    ToolResult,
    TraceEvent,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TraceWriter:
    def __init__(
        self,
        path: Path,
        run_id: str,
        model_id: str,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.path = path
        self.run_id = run_id
        self.model_id = model_id
        self._clock = clock
        self._seq = 0
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event_type: str, **fields: Any) -> TraceEvent:
        """Validate one event and append it as one line. Invalid events raise and write nothing."""
        with self._lock:
            now = self._clock()
            event = TRACE_EVENT.validate_python(
                {
                    "type": event_type,
                    "seq": self._seq + 1,
                    "ts": now.isoformat(timespec="milliseconds"),
                    "run_id": self.run_id,
                    "model_id": self.model_id,
                    "date": now.date().isoformat(),
                    **fields,
                }
            )
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(event.model_dump_json() + "\n")
            self._seq += 1
            return event


def read_trace(path: Path) -> list[TraceEvent]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [TRACE_EVENT.validate_json(line) for line in lines if line]


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    job_id: str
    stop_reason: str | None
    revisions: int
    llm_calls: int
    tokens_in: int
    tokens_out: int
    wall_s: float
    malformed_tool_calls: int
    fixed: bool
    error: str | None


def _one(events: Sequence[TraceEvent], kind: type) -> Any:
    found = [e for e in events if isinstance(e, kind)]
    name = kind.model_fields["type"].default
    if len(found) != 1:
        raise ValueError(f"trace must hold exactly one {name} event, found {len(found)}")
    return found[0]


def summarize(events: Sequence[TraceEvent]) -> RunSummary:
    start: RunStart = _one(events, RunStart)
    end: RunEnd = _one(events, RunEnd)
    return RunSummary(
        run_id=start.run_id,
        job_id=start.job_id,
        stop_reason=end.stop_reason,
        revisions=end.revisions,
        llm_calls=end.llm_calls,
        tokens_in=end.tokens_in,
        tokens_out=end.tokens_out,
        wall_s=end.wall_s,
        malformed_tool_calls=end.malformed_tool_calls,
        fixed=end.stop_reason == "fixed",
        error=end.error,
    )


def _node_data(events: Sequence[TraceEvent], node: str) -> dict[str, Any]:
    outs = [e.data for e in events if isinstance(e, NodeOutput) and e.node == node]
    return outs[-1] if outs else {}


def eval_record_fields(events: Sequence[TraceEvent]) -> dict[str, Any]:
    """The SPEC §7.5 eval-record fields one trace can supply. `run_idx` comes from the M5 harness;
    `localization_hit` joins `hypotheses` with the manifest's `human_fix.files` in M5."""
    start: RunStart = _one(events, RunStart)
    s = summarize(events)
    attempted: Counter[str] = Counter()
    blocked: Counter[str] = Counter()
    verification: dict[str, Any] | None = None
    for e in events:
        if isinstance(e, ToolResult) and e.tool == "apply_patch":
            rules = Counter(v["rule"] for v in e.result.get("violations", []))
            attempted.update(rules)
            if not e.result.get("applied"):
                blocked.update(rules)
        elif isinstance(e, ToolResult) and e.tool == "verify":
            verification = e.result
    p9 = (verification or {}).get("p9")
    end: RunEnd = _one(events, RunEnd)
    return {
        "run_id": s.run_id,
        "job_id": s.job_id,
        "condition": start.condition,
        "model_id": start.model_id,
        "date": start.date,
        "failure_class": _node_data(events, "classify").get("failure_class"),
        "reproduced": _node_data(events, "reproduce").get("reproduced"),
        "fixed": s.fixed,
        "regression_test_ok": None if not p9 else bool(p9["fails_before"] and p9["passes_after"]),
        "files_touched": end.files_touched,
        "hypotheses": _node_data(events, "localize").get("hypotheses", []),
        "violations_attempted": dict(attempted),
        "violations_blocked": dict(blocked),
        "revisions": s.revisions,
        "llm_calls": s.llm_calls,
        "tokens_in": s.tokens_in,
        "tokens_out": s.tokens_out,
        "wall_s": s.wall_s,
        "stop_reason": s.stop_reason,
    }


__all__ = ["LLMCall", "RunSummary", "TraceWriter", "eval_record_fields", "read_trace", "summarize"]
