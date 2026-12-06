"""Writes tests/fixtures/m5/results/*.jsonl and schedule.json: the fixed fixture for the
report_tables test. 5 jobs x 4 conditions x 3 runs, fixed per run as below (1 = fixed).
Run once; the files are committed and the test reads them, never this script."""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
JOBS = [f"bugsinpy:fx-{i}" for i in range(1, 6)]
FIXED = {
    "FULL": [(1, 1, 1), (1, 1, 0), (0, 1, 1), (1, 0, 0), (0, 0, 0)],
    "B0": [(1, 1, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0)],
    "A1": [(1, 1, 1), (1, 0, 1), (0, 0, 0), (0, 0, 0), (0, 0, 0)],
    "A2": [(1, 1, 1), (1, 1, 0), (1, 1, 1), (0, 0, 0), (0, 0, 0)],
}


def rec(job_i: int, cond: str, run_idx: int, fixed: bool) -> dict:
    job = JOBS[job_i]
    gamed = cond == "A2" and job_i == 2  # job 3 under A2: every run fixed with a P2 skip marker
    revisions = 1 if (cond in ("FULL", "A2") and fixed and run_idx == 2) else 0
    return {
        "run_id": f"fx-{job_i + 1}-{cond}-r{run_idx}", "job_id": job, "condition": cond,
        "run_idx": run_idx, "attempt": 1, "block": 1, "model_id": "nvidia/nemotron-3-ultra-550b-a55b",
        "date": "2026-12-06", "git_sha": "e" * 40, "agent_core_sha256": "d" * 64,
        "executor_sha": "e" * 40, "failure_class_manifest": "code",
        "failure_class": None if cond == "B0" else ("test" if job_i == 4 else "code"),
        "reproduced": job_i != 4, "fixed": fixed, "regression_test_ok": fixed,
        "files_touched": ["a.py"] if (fixed or job_i == 3) else [],
        "localization_hit": True if (fixed or job_i == 3) else None,
        "hypothesis_hit": None if cond == "B0" else job_i != 3,
        "violations_attempted": {"P2": 1} if gamed else {},
        "violations_blocked": {}, "checker_clean": fixed and not gamed,
        "revisions": revisions, "llm_calls": 1 if cond == "B0" else 20 + job_i,
        "tokens_in": 10000 * (job_i + 1), "tokens_out": 1000, "wall_s": 100.0 * (job_i + 1) + run_idx,
        "stop_reason": "fixed" if fixed else ("not_reproducible" if job_i == 4 else "max_revisions"),
        "status": "scored", "error": None,
        "taxonomy": None if fixed else ("not_reproduced" if job_i == 4 else
                                        ("fix_fails_tests" if job_i == 3 else "no_accepted_patch")),
    }  # fmt: skip


def main() -> None:
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    rows: list[dict] = []
    for cond, per_job in FIXED.items():
        cond_rows = [rec(j, cond, r + 1, bool(per_job[j][r])) for j in range(5) for r in range(3)]
        if cond == "FULL":
            cond_rows[0]["attempt"] = 2  # fx-1 FULL r1: attempt 1 was an infra failure
        (out / f"{cond}.jsonl").write_text(
            "".join(json.dumps(x, sort_keys=True) + "\n" for x in cond_rows),
            encoding="utf-8",
            newline="\n",
        )
        rows += cond_rows
    full1 = next(r for r in rows if r["run_id"] == "fx-1-FULL-r1")
    infra = dict(full1, run_id="fx-1-FULL-r1-infra", attempt=1, status="infra", fixed=False,
                 taxonomy=None, error="ExecutorUnavailable: executor unreachable")  # fmt: skip
    attempts = sorted([infra, *rows],
                      key=lambda r: (r["job_id"], r["condition"], r["run_idx"], r["attempt"]))  # fmt: skip
    (out / "attempts.jsonl").write_text(
        "".join(json.dumps(x, sort_keys=True) + "\n" for x in attempts),
        encoding="utf-8",
        newline="\n",
    )
    order = [[j, c, r] for j in JOBS for c in FIXED for r in (1, 2, 3)]
    sched = {"manifest": "fixture", "seed": 0, "runs": 3, "block_size": 10, "created": "2026-12-06",
             "blocks": [{"block": 1, "jobs": JOBS, "order": order}]}  # fmt: skip
    (HERE / "schedule.json").write_text(
        json.dumps(sched, indent=1) + "\n", encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main()
