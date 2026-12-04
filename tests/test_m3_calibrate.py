"""scripts/m3_calibrate.py: per-job calls/tokens/wall from M3 traces (SPEC §10.3 recalibration)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.trace import TraceWriter
from cifixer.config import REPO_ROOT

spec = importlib.util.spec_from_file_location(
    "m3_calibrate", REPO_ROOT / "scripts" / "m3_calibrate.py"
)
assert spec and spec.loader
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)


def _trace(d: Path, run_id: str, job: str, calls: int, tin: int, wall: float, revisions: int,
           model: str = PINNED_MODEL_ID, stop: str | None = "fixed", error: str | None = None) -> None:  # fmt: skip
    w = TraceWriter(d / f"{run_id}.jsonl", run_id=run_id, model_id=model)
    w.emit(
        "run_start", job_id=job, manifest_version="dev.v1", condition="FULL", max_revisions=3,
        budgets={}, request_params={}, git_sha="x", prompt_sha256={},
    )  # fmt: skip
    w.emit(
        "run_end", stop_reason=stop, error=error, revisions=revisions, llm_calls=calls,
        tokens_in=tin, tokens_out=tin // 20, wall_s=wall, malformed_tool_calls=1,
        patch_sha256=None, files_touched=[], verification=None,
    )  # fmt: skip


def test_calibration_from_traces(tmp_path: Path) -> None:
    _trace(tmp_path, "r1", "bugsinpy:black-17", 20, 100_000, 300.0, 0)
    _trace(tmp_path, "r2", "bugsinpy:luigi-21", 40, 200_000, 500.0, 2, stop="max_revisions")
    out = cal.calibrate(tmp_path)
    assert out["model_id"] == PINNED_MODEL_ID and out["manifest"] == "dev.v1"
    assert out["n"] == 2
    assert [r["job_id"] for r in out["runs"]] == ["bugsinpy:black-17", "bugsinpy:luigi-21"]
    assert out["runs"][1] == {
        "run_id": "r2", "job_id": "bugsinpy:luigi-21", "condition": "FULL",
        "stop_reason": "max_revisions", "error": None, "revisions": 2, "llm_calls": 40,
        "tokens_in": 200_000, "tokens_out": 10_000, "wall_s": 500.0, "malformed_tool_calls": 1,
        "fixed": False, "truncations": 0, "retries_429": 0,
        "calls_before_first_revision": 40, "tokens_in_before_first_revision": 200_000,
    }  # fmt: skip
    assert out["mean"] == {"llm_calls": 30.0, "tokens_in": 150_000.0, "tokens_out": 7_500.0,
                           "wall_s": 400.0, "revisions": 1.0,
                           "calls_before_first_revision": 30.0,
                           "tokens_in_before_first_revision": 150_000.0}  # fmt: skip
    assert out["max"]["llm_calls"] == 40 and out["max"]["wall_s"] == 500.0
    assert out["runs_with_revision"] == 1
    assert out["completed"] == 2


def test_errored_run_is_not_completed(tmp_path: Path) -> None:
    _trace(tmp_path, "r1", "bugsinpy:black-17", 5, 1000, 10.0, 0, stop=None, error="LLMUnavailable")
    assert cal.calibrate(tmp_path)["completed"] == 0


def test_refuses_eval_job(tmp_path: Path) -> None:
    _trace(tmp_path, "r1", "bugsinpy:black-10", 1, 1, 1.0, 0)  # jobs.v1
    with pytest.raises(SystemExit, match="not a dev.v1 job"):
        cal.calibrate(tmp_path)


def test_refuses_other_model(tmp_path: Path) -> None:
    _trace(tmp_path, "r1", "bugsinpy:black-17", 1, 1, 1.0, 0, model="nvidia/other")
    with pytest.raises(SystemExit, match="model"):
        cal.calibrate(tmp_path)


# ---- M3b: truncations, 429s, fixed, calls before the first revision, A2 projection ---------------


def _llm(w: TraceWriter, idx: int, tin: int, finish: str = "stop", r429: int = 0) -> None:
    w.emit(
        "llm_call", call_idx=idx, node="patch", tokens_in=tin, tokens_out=10, latency_s=1.0,
        finish_reason=finish, content="x", tool_calls=[], retries_429=r429,
    )  # fmt: skip


def _detailed(d: Path, run_id: str = "r1", stop: str = "max_revisions") -> None:
    w = TraceWriter(d / f"{run_id}.jsonl", run_id=run_id, model_id=PINNED_MODEL_ID)
    w.emit(
        "run_start", job_id="bugsinpy:black-17", manifest_version="dev.v1", condition="FULL",
        max_revisions=3, budgets={}, request_params={}, git_sha="x", prompt_sha256={},
    )  # fmt: skip
    _llm(w, 1, 1000, r429=2)
    _llm(w, 2, 2000, finish="length")
    w.emit("transition", from_node="verify", to_node="revise", reason="verify_failed", revision=0)
    _llm(w, 3, 4000, r429=3)
    w.emit(
        "run_end", stop_reason=stop, error=None, revisions=1, llm_calls=3, tokens_in=7000,
        tokens_out=30, wall_s=10.0, malformed_tool_calls=0, patch_sha256=None, files_touched=[],
        verification=None,
    )  # fmt: skip


def test_calibrate_counts_truncations_and_429s(tmp_path: Path) -> None:
    _detailed(tmp_path)
    out = cal.calibrate(tmp_path)
    r = out["runs"][0]
    assert (r["truncations"], r["retries_429"]) == (1, 5)
    assert (r["calls_before_first_revision"], r["tokens_in_before_first_revision"]) == (2, 3000)
    assert (out["truncations"], out["retries_429"]) == (1, 5)
    assert out["mean"]["calls_before_first_revision"] == 2.0


def test_fixed_counted(tmp_path: Path) -> None:
    _detailed(tmp_path, "r1", stop="fixed")
    _detailed(tmp_path, "r2", stop="budget")
    out = cal.calibrate(tmp_path)
    assert [r["fixed"] for r in out["runs"]] == [True, False]
    assert out["fixed"] == 1


def test_projection_ratio() -> None:
    p = cal.budget_projection(53.4, 15.8)
    assert p["calls_per_job"] == {"B0": 2, "FULL": 53.4, "A1": 15.8, "A2": 53.4}
    assert p["total_calls"] == pytest.approx(120 * (2 + 53.4 + 15.8 + 53.4))
    assert p["baseline_calls"] == 9840
    assert p["ratio"] == pytest.approx(p["total_calls"] / 9840)
    assert p["run_a2_once"] is True
    assert cal.budget_projection(30, 20)["run_a2_once"] is False


def test_calibrate_includes_projection(tmp_path: Path) -> None:
    _detailed(tmp_path)
    p = cal.calibrate(tmp_path)["projection"]
    assert p["calls_per_job"]["FULL"] == 3.0 and p["calls_per_job"]["A1"] == 2.0


def test_md_table_has_header(tmp_path: Path) -> None:
    _detailed(tmp_path, stop="fixed")
    md = cal.markdown_table(cal.calibrate(tmp_path))
    lines = md.splitlines()
    assert lines[0] == (
        "| Job | Stop | Fixed | Revisions | LLM calls | Tokens in | Wall s | Malformed "
        "| Truncations | 429 retries |"
    )
    assert lines[2].startswith("| black-17 | fixed | yes | 1 | 3 | 7,000 | 10 | 0 | 1 | 5 |")
    assert lines[-1].startswith("| **Total** |")
