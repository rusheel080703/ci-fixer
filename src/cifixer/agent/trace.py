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
from typing import Any, Protocol

from cifixer.schemas import (
    TRACE_EVENT,
    LLMCall,
    NodeOutput,
    RunEnd,
    RunResume,
    RunStart,
    ToolResult,
    TraceEvent,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TraceSink(Protocol):
    """Where events are mirrored before the file (M4: `store.trace_store.PgTraceSink`)."""

    def insert(self, run_id: str, seq: int, type: str, ts: datetime, event_json: str) -> None: ...


class TraceWriter:
    def __init__(
        self,
        path: Path,
        run_id: str,
        model_id: str,
        clock: Callable[[], datetime] = _utc_now,
        sink: TraceSink | None = None,
        start_seq: int = 0,
    ) -> None:
        self.path = path
        self.run_id = run_id
        self.model_id = model_id
        self._clock = clock
        self._seq = start_seq  # M4 resume: continue after the last seq stored in Postgres
        self._sink = sink
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event_type: str, **fields: Any) -> TraceEvent:
        """Validate one event, insert it into the sink (if any), then append it as one line.
        Invalid events, and a sink error, raise and write nothing to the file."""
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
            line = event.model_dump_json()
            if self._sink is not None:
                self._sink.insert(self.run_id, event.seq, event.type, now, line)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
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


def check_trace_complete(events: Sequence[TraceEvent]) -> list[str]:
    """M4 D2: problems with a run's framing (empty = complete). Exactly one run_start; one
    run_end per segment (`run_end` count = `run_resume` count + 1); seq contiguous from 1; the
    last event is a run_end."""
    problems: list[str] = []
    seqs = [e.seq for e in events]
    if seqs != list(range(1, len(seqs) + 1)):
        problems.append(
            f"seq not contiguous from 1 (got {len(seqs)} events, max {max(seqs, default=0)})"
        )
    n_start = sum(isinstance(e, RunStart) for e in events)
    if n_start != 1:
        problems.append(f"expected 1 run_start, found {n_start}")
    n_end = sum(isinstance(e, RunEnd) for e in events)
    n_resume = sum(isinstance(e, RunResume) for e in events)
    if n_end != n_resume + 1:
        problems.append(f"{n_end} run_end for {n_resume} run_resume (expected run_resume + 1)")
    if not events or not isinstance(events[-1], RunEnd):
        problems.append("last event is not run_end")
    return problems


def _last_end(events: Sequence[TraceEvent]) -> RunEnd:
    ends = [e for e in events if isinstance(e, RunEnd)]
    if not ends:
        raise ValueError("trace holds no run_end event")
    return ends[-1]


def summarize(events: Sequence[TraceEvent]) -> RunSummary:
    """Totals from the last run_end (a resumed run has one run_end per segment, M4 D2)."""
    start: RunStart = _one(events, RunStart)
    end: RunEnd = _last_end(events)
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
    end: RunEnd = _last_end(events)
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


__all__ = [
    "LLMCall", "RunSummary", "TraceSink", "TraceWriter", "check_trace_complete",
    "eval_record_fields", "read_trace", "summarize",
]  # fmt: skip
