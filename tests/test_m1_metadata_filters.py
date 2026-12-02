"""Offline tests for the M1 metadata funnel filters (no network)."""

from __future__ import annotations

import copy

from benchmark.m1_metadata_count import run_funnel

GOOD = {
    "image_tag": "owner-repo-1",
    "lang": "Python",
    "status": "active",
    "reproduced": True,
    "reproducibility_status": {"status": "Reproducible", "time_stamp": "2024-01-01"},
    "reproduce_attempts": 5,
    "reproduce_successes": 5,
    "stability": "5/5",
    "metrics": {"additions": 10, "deletions": 2, "changes": 12, "num_of_changed_files": 2},
    "classification": {"build": "No", "code": "Yes", "test": "Partial", "exceptions": []},
}


def variant(path: list[str], value: object) -> dict:
    a = copy.deepcopy(GOOD)
    target = a
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return a


def test_good_artifact_survives_every_step() -> None:
    steps, survivors = run_funnel([GOOD])
    assert [s["count"] for s in steps] == [1] * len(steps)
    assert survivors == [GOOD]


def test_each_filter_drops_its_case() -> None:
    bad = [
        variant(["status"], "deprecated"),
        variant(["reproduced"], False),
        variant(["reproducibility_status", "status"], "Flaky"),
        variant(["reproduce_successes"], 4),
        variant(["metrics", "num_of_changed_files"], 6),
        variant(["metrics", "changes"], 201),
        variant(["classification"], {"build": "Yes", "code": "No", "test": "No"}),
    ]
    steps, survivors = run_funnel(bad)
    assert survivors == []
    # Each step removes exactly one artifact, in filter order.
    assert [s["count"] for s in steps] == [7, 6, 5, 4, 3, 2, 1, 0]


def test_missing_metrics_is_dropped_not_crashed() -> None:
    a = copy.deepcopy(GOOD)
    del a["metrics"]
    _, survivors = run_funnel([a])
    assert survivors == []


def test_boundaries_are_inclusive() -> None:
    a = variant(["metrics"], {"changes": 200, "num_of_changed_files": 5})
    _, survivors = run_funnel([a])
    assert survivors == [a]
