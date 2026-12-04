"""M3 calibration: per-job LLM calls, tokens and wall time from M3 traces (SPEC §10.3).

    python scripts/m3_calibrate.py evals/traces/m3 > evals/m3_calibration.json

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
from cifixer.schemas import RunEnd, RunStart

FIELDS = ("llm_calls", "tokens_in", "tokens_out", "wall_s", "revisions")


def calibrate(trace_dir: Path) -> dict[str, Any]:
    version, dev_jobs = load_dev_jobs()
    runs: list[dict[str, Any]] = []
    for path in sorted(trace_dir.glob("*.jsonl")):
        events = read_trace(path)
        start = next(e for e in events if isinstance(e, RunStart))
        end = next(e for e in events if isinstance(e, RunEnd))
        if start.job_id not in dev_jobs:
            raise SystemExit(f"{path.name}: {start.job_id} is not a dev.v1 job")
        if start.model_id != PINNED_MODEL_ID:
            raise SystemExit(f"{path.name}: model {start.model_id} is not {PINNED_MODEL_ID}")
        runs.append(
            {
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
            }
        )
    if not runs:
        raise SystemExit(f"no traces in {trace_dir}")
    return {
        "model_id": PINNED_MODEL_ID,
        "manifest": version,
        "n": len(runs),
        "completed": sum(r["stop_reason"] is not None and r["error"] is None for r in runs),
        "runs_with_revision": sum(r["revisions"] >= 1 for r in runs),
        "mean": {f: round(mean(float(r[f]) for r in runs), 1) for f in FIELDS},
        "max": {f: max(r[f] for r in runs) for f in FIELDS},
        "runs": runs,
    }


def main() -> None:
    print(json.dumps(calibrate(Path(sys.argv[1])), indent=1))


if __name__ == "__main__":
    main()
