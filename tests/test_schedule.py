"""M5 Task 7: the seeded block schedule (SPEC §10.2 pre-registration: blocks of 10 in jobs.v1
evaluation_order; within a block every condition × 3 runs, shuffled with seed 603)."""

from __future__ import annotations

import json
from collections import Counter

from evals.conditions import CONDITIONS, RunKey
from evals.schedule import blocks, make_schedule
from tests.conftest import REPO

JOBS_V1 = REPO / "benchmark" / "manifest" / "jobs.v1.json"
DEV_V1 = REPO / "benchmark" / "manifest" / "dev.v1.json"


def test_blocks_split_in_order() -> None:
    order = [f"j{i}" for i in range(25)]
    bs = blocks(order, 10)
    assert [len(b) for b in bs] == [10, 10, 5]
    assert sum(bs, []) == order


def test_schedule_deterministic_and_complete() -> None:
    a = make_schedule(JOBS_V1, seed=603, created="2026-12-06")
    b = make_schedule(JOBS_V1, seed=603, created="2026-12-06")
    assert json.dumps(a) == json.dumps(b)
    order = json.loads(JOBS_V1.read_text(encoding="utf-8"))["evaluation_order"]
    assert len(a["blocks"]) == 6
    for k, blk in enumerate(a["blocks"], 1):
        assert blk["block"] == k and blk["jobs"] == order[10 * (k - 1) : 10 * k]
        keys = [RunKey(*x) for x in blk["order"]]
        assert len(keys) == 120 and len(set(keys)) == 120
        assert Counter(key.condition for key in keys) == {c: 30 for c in CONDITIONS}
        assert {key.job_id for key in keys} == set(blk["jobs"])
        assert {key.run_idx for key in keys} == {1, 2, 3}
    assert a["blocks"][0]["order"] != sorted(a["blocks"][0]["order"])  # shuffled
    other = make_schedule(JOBS_V1, seed=604, created="2026-12-06")
    assert other["blocks"][0]["order"] != a["blocks"][0]["order"]


def test_schedule_seed_recorded() -> None:
    s = make_schedule(JOBS_V1, seed=603, created="2026-12-06")
    assert (s["seed"], s["manifest"], s["runs"], s["block_size"]) == (603, "jobs.v1", 3, 10)


def test_pilot_schedule_shape() -> None:
    jobs = ["bugsinpy:thefuck-10", "bugsinpy:black-17"]
    s = make_schedule(DEV_V1, seed=604, runs=1, jobs=jobs, created="2026-12-06")
    assert s["manifest"] == "dev.v1" and len(s["blocks"]) == 1
    assert s["blocks"][0]["jobs"] == jobs and len(s["blocks"][0]["order"]) == 8


def test_committed_schedules_match_seed() -> None:
    for name, kw in (
        ("schedule.json", {"manifest_path": JOBS_V1, "seed": 603}),
        ("pilot_schedule.json", {"manifest_path": DEV_V1, "seed": 604, "runs": 1,
                                 "jobs": ["bugsinpy:thefuck-10", "bugsinpy:black-17"]}),
    ):  # fmt: skip
        committed = json.loads((REPO / "evals" / "m5" / name).read_text(encoding="utf-8"))
        assert make_schedule(**kw, created=committed["created"]) == committed
