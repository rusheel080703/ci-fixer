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
    }  # fmt: skip
    assert out["mean"] == {"llm_calls": 30.0, "tokens_in": 150_000.0, "tokens_out": 7_500.0,
                           "wall_s": 400.0, "revisions": 1.0}  # fmt: skip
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
