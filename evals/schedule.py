"""The M5 block schedule (SPEC §10.2 pre-registration), committed before the first run.

Blocks of 10 jobs in the manifest's `evaluation_order`; within block k every condition × run index
appears once, in an order shuffled by `random.Random(f"{seed}:{k}")`.

    python -m evals.schedule --manifest jobs.v1 --seed 603 --out evals/m5/schedule.json
    python -m evals.schedule --manifest dev.v1 --seed 604 --runs 1 \
        --jobs bugsinpy:thefuck-10 bugsinpy:black-17 --out evals/m5/pilot_schedule.json
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cifixer.config import REPO_ROOT
from evals.conditions import BLOCK_SIZE, CONDITIONS, RUNS


def blocks(order: list[str], size: int = BLOCK_SIZE) -> list[list[str]]:
    return [order[i : i + size] for i in range(0, len(order), size)]


def make_schedule(
    manifest_path: Path,
    seed: int,
    runs: int = RUNS,
    jobs: list[str] | None = None,
    created: str | None = None,
) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    order: list[str] = list(manifest["evaluation_order"])
    if jobs is not None:
        unknown = [j for j in jobs if j not in order]
        if unknown:
            raise SystemExit(f"not in {manifest['version']}: {unknown}")
        order = list(jobs)
    out_blocks = []
    for k, block_jobs in enumerate(blocks(order), 1):
        keys = [[j, c, r] for j in block_jobs for c in CONDITIONS for r in range(1, runs + 1)]
        random.Random(f"{seed}:{k}").shuffle(keys)
        out_blocks.append({"block": k, "jobs": block_jobs, "order": keys})
    return {
        "manifest": manifest["version"],
        "seed": seed,
        "runs": runs,
        "block_size": BLOCK_SIZE,
        "created": created or datetime.now(UTC).date().isoformat(),
        "blocks": out_blocks,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", choices=["jobs.v1", "dev.v1"], required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--runs", type=int, default=RUNS)
    ap.add_argument("--jobs", nargs="*", default=None)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    path = REPO_ROOT / "benchmark" / "manifest" / f"{args.manifest}.json"
    sched = make_schedule(path, args.seed, args.runs, args.jobs)
    if args.out.exists():
        raise SystemExit(f"{args.out} exists; the schedule is written once, before the first run")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(sched, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{args.out}: {len(sched['blocks'])} blocks, seed {args.seed}")


if __name__ == "__main__":
    main()
