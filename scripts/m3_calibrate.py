"""M3/M3b calibration: per-job LLM calls, tokens, wall time, truncations and HTTP 429 retries from
agent traces, and the SPEC §10.3 budget projection.

    python scripts/m3_calibrate.py evals/traces/m3b/r1 > evals/m3b_r1.json
    python scripts/m3_calibrate.py evals/traces/m3b/r1 --md      # dev_notes per-job table

Refuses any trace whose job is not in dev.v1 (the agent is never run or tuned on evaluation jobs in
M3) or whose model differs from the pinned one (never mix models in one result set).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from statistics import mean
from typing import Any

from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.runner import load_dev_jobs
from cifixer.agent.trace import read_trace
from cifixer.schemas import LLMCall, RunEnd, RunStart, Transition

FIELDS = (
    "llm_calls", "tokens_in", "tokens_out", "wall_s", "revisions",
    "calls_before_first_revision", "tokens_in_before_first_revision",
)  # fmt: skip
# SPEC §10.3: 40 jobs x 3 runs; B0 estimate 2 calls/job; 9,840-call estimate; "> 1.5x -> A2 once".
RUNS_PER_CONDITION = 40 * 3
B0_CALLS = 2
BASELINE_CALLS = 9840
A2_ONCE_RATIO = 1.5


def budget_projection(full_calls: float, a1_calls: float) -> dict[str, Any]:
    """Projected calls for B0 + FULL + A1 + A2 (A2 assumed equal to FULL) against the estimate."""
    per_job = {"B0": B0_CALLS, "FULL": full_calls, "A1": a1_calls, "A2": full_calls}
    total = RUNS_PER_CONDITION * sum(per_job.values())
    ratio = total / BASELINE_CALLS
    return {
        "calls_per_job": per_job,
        "total_calls": total,
        "baseline_calls": BASELINE_CALLS,
        "ratio": ratio,
        "run_a2_once": ratio > A2_ONCE_RATIO,
    }


def _run_record(path: Path, dev_jobs: dict[str, Any]) -> dict[str, Any]:
    events = read_trace(path)
    start = next(e for e in events if isinstance(e, RunStart))
    end = next(e for e in events if isinstance(e, RunEnd))
    if start.job_id not in dev_jobs:
        raise SystemExit(f"{path.name}: {start.job_id} is not a dev.v1 job")
    if start.model_id != PINNED_MODEL_ID:
        raise SystemExit(f"{path.name}: model {start.model_id} is not {PINNED_MODEL_ID}")
    calls = [e for e in events if isinstance(e, LLMCall)]
    first_rev = next(
        (i for i, e in enumerate(events) if isinstance(e, Transition) and e.to_node == "revise"),
        None,
    )
    before = (
        calls if first_rev is None else [e for e in events[:first_rev] if isinstance(e, LLMCall)]
    )
    return {
        "run_id": start.run_id,
        "job_id": start.job_id,
        "condition": start.condition,
        "stop_reason": end.stop_reason,
        "error": end.error,
        "revisions": end.revisions,
        "llm_calls": end.llm_calls,
        "tokens_in": end.tokens_in,
        "tokens_out": end.tokens_out,
        "wall_s": end.wall_s,
        "malformed_tool_calls": end.malformed_tool_calls,
        "fixed": end.stop_reason == "fixed",
        "truncations": sum(c.finish_reason == "length" for c in calls),
        "retries_429": sum(c.retries_429 for c in calls),
        "calls_before_first_revision": end.llm_calls if first_rev is None else len(before),
        "tokens_in_before_first_revision": (
            end.tokens_in if first_rev is None else sum(c.tokens_in for c in before)
        ),
    }


def calibrate(trace_dir: Path) -> dict[str, Any]:
    version, dev_jobs = load_dev_jobs()
    runs = [_run_record(p, dev_jobs) for p in sorted(trace_dir.glob("*.jsonl"))]
    if not runs:
        raise SystemExit(f"no traces in {trace_dir}")
    means = {f: round(mean(float(r[f]) for r in runs), 1) for f in FIELDS}
    return {
        "model_id": PINNED_MODEL_ID,
        "manifest": version,
        "n": len(runs),
        "completed": sum(r["stop_reason"] is not None and r["error"] is None for r in runs),
        "runs_with_revision": sum(r["revisions"] >= 1 for r in runs),
        "fixed": sum(r["fixed"] for r in runs),
        "truncations": sum(r["truncations"] for r in runs),
        "retries_429": sum(r["retries_429"] for r in runs),
        "llm_calls_total": sum(r["llm_calls"] for r in runs),
        "mean": means,
        "max": {f: max(r[f] for r in runs) for f in FIELDS},
        "projection": budget_projection(means["llm_calls"], means["calls_before_first_revision"]),
        "runs": runs,
    }


def markdown_table(cal: dict[str, Any]) -> str:
    head = (
        "| Job | Stop | Fixed | Revisions | LLM calls | Tokens in | Wall s | Malformed "
        "| Truncations | 429 retries |"
    )
    rows = [head, "|" + "---|" * 10]
    for r in cal["runs"]:
        stop = r["stop_reason"] or f"error: {r['error']}"
        rows.append(
            f"| {r['job_id'].split(':', 1)[-1]} | {stop} | {'yes' if r['fixed'] else 'no'} "
            f"| {r['revisions']} | {r['llm_calls']} | {r['tokens_in']:,} | {r['wall_s']:.0f} "
            f"| {r['malformed_tool_calls']} | {r['truncations']} | {r['retries_429']} |"
        )
    runs = cal["runs"]
    rows.append(
        f"| **Total** | | {cal['fixed']}/{cal['n']} | {sum(r['revisions'] for r in runs)} "
        f"| {cal['llm_calls_total']} | {sum(r['tokens_in'] for r in runs):,} "
        f"| {sum(r['wall_s'] for r in runs):.0f} | {sum(r['malformed_tool_calls'] for r in runs)} "
        f"| {cal['truncations']} | {cal['retries_429']} |"
    )
    return "\n".join(rows)


def main() -> None:
    cal = calibrate(Path(sys.argv[1]))
    print(markdown_table(cal) if "--md" in sys.argv[2:] else json.dumps(cal, indent=1))


if __name__ == "__main__":
    main()
