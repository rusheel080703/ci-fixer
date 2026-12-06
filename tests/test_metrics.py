"""M5 Task 9: the statistics in the pre-registration (SPEC §10.2)."""

from __future__ import annotations

import pytest

from evals.metrics import analysis_prefix, mcnemar_exact, percentile, primary_outcomes, wilson


def test_wilson_3_of_5() -> None:
    lo, hi = wilson(3, 5)
    assert (round(lo, 4), round(hi, 4)) == (0.2307, 0.8824)


def test_wilson_edges() -> None:
    assert wilson(0, 10)[0] == 0.0
    assert wilson(10, 10)[1] == pytest.approx(1.0)
    assert wilson(0, 0) == (0.0, 0.0)


def test_mcnemar_exact() -> None:
    assert mcnemar_exact(2, 0) == 0.5
    assert mcnemar_exact(1, 0) == 1.0
    assert mcnemar_exact(0, 0) == 1.0
    assert round(mcnemar_exact(8, 2), 4) == 0.1094
    assert mcnemar_exact(2, 8) == mcnemar_exact(8, 2)


def test_primary_needs_two_of_three() -> None:
    recs = [{"job_id": "a", "condition": "FULL", "run_idx": i, "fixed": f}
            for i, f in ((1, True), (2, False), (3, True))]  # fmt: skip
    recs += [{"job_id": "b", "condition": "FULL", "run_idx": i, "fixed": i == 1} for i in (1, 2, 3)]
    assert primary_outcomes(recs, ["a", "b"])["FULL"] == {"a": True, "b": False}


def test_prefix_stops_at_first_incomplete_block() -> None:
    sched = {"blocks": [{"block": k, "jobs": [f"j{k}"], "order": [[f"j{k}", "FULL", 1]]}
                        for k in (1, 2, 3)]}  # fmt: skip
    scored = {("j1", "FULL", 1), ("j3", "FULL", 1)}
    assert analysis_prefix(sched, scored) == [1]
    assert analysis_prefix(sched, scored | {("j2", "FULL", 1)}) == [1, 2, 3]
    assert analysis_prefix(sched, set()) == []


def test_percentile_nearest_rank() -> None:
    vals = [float(v) for v in range(1, 16)]
    assert percentile(vals, 50) == 8.0 and percentile(vals, 95) == 15.0
    assert percentile([], 50) is None
