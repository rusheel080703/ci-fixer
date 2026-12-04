"""M2 fix-validation runner: summary logic only (the runs themselves need Docker)."""

from __future__ import annotations

from benchmark.m2_fix_validation import latest_rows, row_ok, summarize

P9_OK = {"fails_before": True, "passes_after": True, "extra": {}}


def row(job_id: str, **kw: object) -> dict:
    base = {
        "job_id": job_id,
        "manifest": "jobs.v1",
        "applied": True,
        "violations": [],
        "patch_sha256": "x",
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": P9_OK,
        "test_run_flags": [],
        "out_of_band_paths": [],
        "seconds": 1.0,
        "error": None,
    }
    base.update(kw)
    base["ok"] = row_ok(base)
    return base


def test_row_ok() -> None:
    assert row_ok(row("a")) is True
    assert row_ok(row("a", applied=False)) is False
    assert row_ok(row("a", suite_new_failures=["t"])) is False
    assert row_ok(row("a", p9={"fails_before": False, "passes_after": True, "extra": {}})) is False
    assert row_ok(row("a", error="boom")) is False
    assert row_ok(row("a", test_run_flags=["out_of_band_write"])) is False


def test_summarize() -> None:
    rows = [
        row("bugsinpy:a-1"),
        row(
            "bugsinpy:b-2",
            manifest="dev.v1",
            applied=False,
            violations=[{"rule": "P4", "file": "tox.ini", "detail": "d"}],
        ),
        row("bugsinpy:c-3", suite_new_failures=["tests/t.py::x"]),
    ]
    s = summarize(rows, command="cmd")
    assert s["jobs_total"] == 3
    assert s["ok"] == 1
    assert s["rules_fired"] == {"P4": 1}
    assert s["by_manifest"] == {"jobs.v1": {"total": 2, "ok": 1}, "dev.v1": {"total": 1, "ok": 0}}
    reasons = {r["job_id"]: r["reason"] for r in s["not_ok"]}
    assert reasons["bugsinpy:b-2"] == "rejected: P4"
    assert reasons["bugsinpy:c-3"] == "suite_new_failures: tests/t.py::x"
    assert s["mode"] == "enforce"
    assert s["command"] == "cmd"


def test_latest_row_wins() -> None:
    rows = [row("bugsinpy:a-1", error="boom"), row("bugsinpy:b-2"), row("bugsinpy:a-1")]
    latest = latest_rows(rows)
    assert [r["job_id"] for r in latest] == ["bugsinpy:a-1", "bugsinpy:b-2"]
    assert latest[0]["error"] is None
