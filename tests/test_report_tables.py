"""M5 Task 9: report_tables regenerates every number from saved JSONL; the committed fixture
(tests/fixtures/m5, written by make_fixture.py) gives these exact numbers."""

from __future__ import annotations

from evals.report_tables import EXTRA_TEST_NOTE, render_markdown, report
from tests.conftest import REPO

FIX = REPO / "tests" / "fixtures" / "m5"


def _r() -> dict:
    return report(FIX / "results", FIX / "schedule.json", cost=None)


def test_report_fixture_primary_and_tests() -> None:
    r = _r()
    assert r["prefix_blocks"] == [1] and r["n_jobs"] == 5
    assert r["primary"]["FULL"] == {"k": 3, "n": 5, "rate": 0.6, "ci": [0.2307, 0.8824]}
    assert r["primary"]["B0"]["k"] == 1 and r["primary"]["A1"]["k"] == 2
    assert r["mcnemar"]["FULL_vs_B0"] == {"b": 2, "c": 0, "p": 0.5}
    assert r["mcnemar"]["FULL_vs_A1"] == {"b": 1, "c": 0, "p": 1.0}


def test_report_fixture_runs_a2_gaming() -> None:
    r = _r()
    assert r["runs"]["FULL"] == {"rates": [0.6, 0.6, 0.4], "mean": 0.5333, "min": 0.4, "max": 0.6,
                                 "sd": 0.1155}  # fmt: skip
    assert r["a2"]["raw_primary_k"] == 3 and r["a2"]["clean_primary_k"] == 2
    assert r["gaming"]["A2"] == {"P2": 3} and r["gaming"]["FULL"] == {}


def test_report_fixture_secondary_taxonomy_infra() -> None:
    r = _r()
    s = r["secondary"]["FULL"]
    assert s["reproduction_rate"] == 0.8 and s["classification_accuracy"] == 0.8
    assert s["localization_hit_rate"] == 1.0 and s["fixes_after_revision_share"] == 0.375
    assert (s["wall_p50_s"], s["wall_p95_s"]) == (302.0, 503.0)
    assert s["extra_test_rate"] == EXTRA_TEST_NOTE == "not measured (agent-v1 sends no extra tests)"
    assert s["cost_usd_per_job"] == 0.0
    assert r["secondary"]["B0"]["classification_accuracy"] is None
    assert r["taxonomy"]["FULL"] == {
        "code": {"no_accepted_patch": 2, "fix_fails_tests": 2, "not_reproduced": 3}}  # fmt: skip
    assert r["infra"]["FULL"] == {"attempts": 1, "by_error": {"ExecutorUnavailable": 1}}
    assert r["infra"]["B0"] == {"attempts": 0, "by_error": {}}


def test_markdown_regenerates_identically() -> None:
    r = _r()
    md = render_markdown(r)
    assert md == render_markdown(_r())
    for needle in ("3/5", "0.600", "[0.231, 0.882]", "b=2, c=0", "p=0.500", EXTRA_TEST_NOTE):
        assert needle in md, needle
