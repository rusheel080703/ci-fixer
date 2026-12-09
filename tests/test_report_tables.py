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


# ---- M5 report additions (2026-12-08): pooled per-run rates, revisions, stop reasons, token
# medians, every infra attempt, and trace-derived truncation / 429 counts -----------------------

import io  # noqa: E402
import json  # noqa: E402
import tarfile  # noqa: E402
from pathlib import Path  # noqa: E402

from evals import report_tables as rt  # noqa: E402
from evals.metrics import wilson  # noqa: E402


def test_pooled_per_run_rate_with_wilson() -> None:
    r = _r()
    lo, hi = wilson(8, 15)
    assert r["runs_pooled"]["FULL"] == {
        "k": 8,
        "n": 15,
        "rate": 0.5333,
        "ci": [round(lo, 4), round(hi, 4)],
    }
    assert r["runs_pooled"]["B0"]["k"] == 2


def test_revisions_distribution_stops_and_token_medians() -> None:
    r = _r()
    assert r["revisions_dist"]["FULL"] == {"0": 12, "1": 3}
    assert r["stops"]["FULL"] == {"fixed": 8, "max_revisions": 4, "not_reproducible": 3}
    s = r["secondary"]["FULL"]
    assert (s["tokens_in_median"], s["tokens_out_median"]) == (30000.0, 1000.0)


def test_every_infra_attempt_listed_with_cause() -> None:
    r = _r()
    assert r["infra_attempts"] == [{
        "run_id": "fx-1-FULL-r1-infra", "block": 1, "job_id": "bugsinpy:fx-1", "condition": "FULL",
        "run_idx": 1, "attempt": 1, "cause": "ExecutorUnavailable",
        "error": "ExecutorUnavailable: executor unreachable", "started": None, "ended": None,
    }]  # fmt: skip


def _ev(rid: str, seq: int, typ: str, ts: str, **kw: object) -> dict:
    return {
        "v": 1,
        "seq": seq,
        "ts": ts,
        "run_id": rid,
        "model_id": "m",
        "date": ts[:10],
        "type": typ,
    } | kw


RUNS = {
    "m5-fx-1-B0-r1-a1-aaaaaa": [
        _ev("m5-fx-1-B0-r1-a1-aaaaaa", 1, "run_start", "2026-12-07T15:00:00.000Z", condition="B0"),
        _ev("m5-fx-1-B0-r1-a1-aaaaaa", 2, "llm_call", "2026-12-07T15:00:30.000Z", finish_reason="length", retries_429=2),
        _ev("m5-fx-1-B0-r1-a1-aaaaaa", 3, "run_end", "2026-12-07T15:01:00.000Z", error=None),
    ],
    "m5-fx-1-FULL-r1-a1-bbbbbb": [
        _ev("m5-fx-1-FULL-r1-a1-bbbbbb", 1, "run_start", "2026-12-07T16:00:00.000Z", condition="FULL"),
        _ev("m5-fx-1-FULL-r1-a1-bbbbbb", 2, "llm_call", "2026-12-07T16:00:10.000Z", finish_reason="stop", retries_429=0),
        _ev("m5-fx-1-FULL-r1-a1-bbbbbb", 3, "llm_call", "2026-12-07T16:00:20.000Z", finish_reason="length", retries_429=1),
        _ev("m5-fx-1-FULL-r1-a1-bbbbbb", 4, "llm_call", "2026-12-07T16:00:30.000Z", finish_reason="tool_calls", retries_429=0),
        _ev("m5-fx-1-FULL-r1-a1-bbbbbb", 5, "run_end", "2026-12-07T16:05:00.000Z",
            error="LLMUnavailable: model endpoint failed after 3 retries: Request timed out."),
    ],
}  # fmt: skip


def test_trace_stats_truncations_429s_and_times() -> None:
    st = rt.trace_stats(RUNS.items(), series="m5")
    assert st["by_condition"]["B0"] == {"runs": 1, "llm_calls": 1, "truncated_calls": 1,
                                        "runs_with_truncation": 1, "retries_429": 2, "calls_with_429": 1}  # fmt: skip
    assert st["by_condition"]["FULL"] == {"runs": 1, "llm_calls": 3, "truncated_calls": 1,
                                          "runs_with_truncation": 1, "retries_429": 1, "calls_with_429": 1}  # fmt: skip
    assert st["times"]["m5-fx-1-FULL-r1-a1-bbbbbb"] == (
        "2026-12-07T16:00:00.000Z",
        "2026-12-07T16:05:00.000Z",
    )


def test_read_archives_and_outage_windows(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tar:
        for rid, evs in RUNS.items():
            data = "".join(json.dumps(e) + "\n" for e in evs).encode()
            info = tarfile.TarInfo(f"block3/{rid}.jsonl")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    (tmp_path / "block3.tar.xz").write_bytes(buf.getvalue())
    runs = dict(rt.read_archives(tmp_path, [3]))
    assert (
        set(runs) == set(RUNS) and runs["m5-fx-1-B0-r1-a1-aaaaaa"][1]["finish_reason"] == "length"
    )
    assert rt.read_archives(tmp_path, [9]) == []
    infra = [{"cause": "LLMUnavailable", "started": "2026-12-07T14:47:08.578Z", "ended": "2026-12-07T14:51:00.000Z"},
             {"cause": "LLMUnavailable", "started": "2026-12-07T18:59:39.696Z", "ended": "2026-12-07T19:03:00.000Z"},
             {"cause": "LLMUnavailable", "started": "2026-12-06T10:00:00.000Z", "ended": "2026-12-06T10:05:00.000Z"},
             {"cause": "RateLimited", "started": "2026-12-07T12:00:00.000Z", "ended": "2026-12-07T12:09:00.000Z"}]  # fmt: skip
    assert rt.timeout_windows(infra) == {
        "2026-12-06": {"count": 1, "first_start": "2026-12-06T10:00:00.000Z", "last_end": "2026-12-06T10:05:00.000Z"},
        "2026-12-07": {"count": 2, "first_start": "2026-12-07T14:47:08.578Z", "last_end": "2026-12-07T19:03:00.000Z"},
    }  # fmt: skip


def test_markdown_has_new_sections() -> None:
    md = render_markdown(_r())
    for needle in ("## Fix rate per run, pooled", "## Revisions", "## Stop reasons per condition",
                   "## Infra attempts (every attempt)", "fx-1-FULL-r1-infra", "tokens_in_median",
                   "## Model endpoint: truncations and 429 retries"):  # fmt: skip
        assert needle in md, needle


def test_cost_week_active_runs_plus_always_on_services(tmp_path: Path) -> None:
    cost = tmp_path / "cost.json"
    cost.write_text(json.dumps({"watts": 100, "usd_per_kwh": 0.30, "sessions_per_week": 50,
                                "always_on_watts": 30, "always_on_hours_per_week": 168}), encoding="utf-8")  # fmt: skip
    cw = report(FIX / "results", FIX / "schedule.json", cost=cost)["cost_week"]
    # FULL p50 wall in the fixture is 302.0 s: 100 W x 302 s x 50 sessions = 0.4194 kWh
    assert cw["active_kwh_per_week"] == 0.4194 and cw["always_on_kwh_per_week"] == 5.04
    assert cw["kwh_per_week"] == 5.4594 and cw["usd_per_week"] == 1.6378
    assert cw["api_usd_per_week"] == 0.0
    assert cw["tokens_per_session_full"] == {"tokens_in_mean": 30000.0, "tokens_out_mean": 1000.0}
    md = render_markdown(report(FIX / "results", FIX / "schedule.json", cost=cost))
    assert "$1.64 per week" in md and "5.459 kWh" in md and "API: $0 (NIM free tier)" in md
