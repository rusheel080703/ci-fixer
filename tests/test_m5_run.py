"""M5 Task 10: the host driver's preflight refusals, block loop and image contents."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from evals.freeze import FreezeViolation
from tests.conftest import REPO

_spec = importlib.util.spec_from_file_location("m5_run", REPO / "scripts/m5_run.py")
assert _spec and _spec.loader
drv = importlib.util.module_from_spec(_spec)
sys.modules["m5_run"] = drv
_spec.loader.exec_module(drv)

ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}  # fmt: skip


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True,
                          check=True).stdout.strip()  # fmt: skip


def _clone(
    tmp_path: Path, manifest: str, tag: str, commit_schedule: bool = True
) -> tuple[Path, Path]:
    root = tmp_path / "ci-fixer-eval"
    (root / "evals" / "m5").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "evals" / "m5_freeze.json").write_text(
        json.dumps({"agent_core_sha256": "d" * 64}), "utf-8"
    )
    sched = root / "evals" / "m5" / "s.json"
    sched.write_text(json.dumps({"manifest": manifest, "blocks": []}), encoding="utf-8")
    git(root, "add", "evals/m5_freeze.json")
    if commit_schedule:
        git(root, "add", "evals/m5/s.json")
    git(root, "commit", "-q", "-m", "x")
    git(root, "tag", tag)
    if not commit_schedule:  # keep the checkout clean: untracked files do not count as dirty
        pass
    return root, sched


def _ok_image(*a: Any, **k: Any) -> None:
    return None


def _version(root: Path) -> dict[str, Any]:
    return {"git_sha": git(root, "rev-parse", "HEAD"), "tag": "x", "dirty": False, "frozen": True}


def test_driver_refuses_jobs_v1_without_executor_v1_tag(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "jobs.v1", "m5-pilot-1")
    with pytest.raises(drv.PreflightError, match="executor-v1"):
        drv.preflight(root, "m5-pilot-1", sched, _version(root), image_check=_ok_image)


def test_driver_accepts_pilot_and_jobs_v1_at_executor_v1(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "dev.v1", "m5-pilot-1")
    sha, _ = drv.preflight(root, "m5-pilot-1", sched, _version(root), image_check=_ok_image)
    assert sha == git(root, "rev-parse", "HEAD")
    root2, sched2 = _clone(tmp_path / "b", "jobs.v1", "executor-v1")
    drv.preflight(root2, "executor-v1", sched2, _version(root2), image_check=_ok_image)


def test_driver_refuses_uncommitted_schedule(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "dev.v1", "m5-pilot-1", commit_schedule=False)
    with pytest.raises(drv.PreflightError, match="not committed"):
        drv.preflight(root, "m5-pilot-1", sched, _version(root), image_check=_ok_image)


def test_driver_refuses_dirty_or_untagged_clone(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "dev.v1", "m5-pilot-1")
    with pytest.raises(drv.PreflightError, match="HEAD is not tagged m5-pilot-2"):
        drv.preflight(root, "m5-pilot-2", sched, _version(root), image_check=_ok_image)
    (root / "evals" / "m5_freeze.json").write_text("{}", encoding="utf-8")
    with pytest.raises(drv.PreflightError, match="dirty checkout"):
        drv.preflight(root, "m5-pilot-1", sched, _version(root), image_check=_ok_image)


def test_driver_refuses_executor_version_mismatch(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "dev.v1", "m5-pilot-1")
    bad = _version(root) | {"git_sha": "0" * 40}
    with pytest.raises(drv.PreflightError, match="executor sha"):
        drv.preflight(root, "m5-pilot-1", sched, bad, image_check=_ok_image)
    with pytest.raises(drv.PreflightError, match="executor not frozen"):
        drv.preflight(
            root, "m5-pilot-1", sched, _version(root) | {"frozen": False}, image_check=_ok_image
        )


def test_driver_refuses_wrong_image(tmp_path: Path) -> None:
    root, sched = _clone(tmp_path, "dev.v1", "m5-pilot-1")

    def wrong(*a: Any, **k: Any) -> None:
        raise FreezeViolation("cifixer-agent:m5-pilot-1 is not the M5 eval image: image git sha x")

    with pytest.raises(drv.PreflightError, match="not the M5 eval image"):
        drv.preflight(root, "m5-pilot-1", sched, _version(root), image_check=wrong)


def test_driver_stops_at_incomplete_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drv, "MemorySampler", _NoSampler)
    calls: list[list[str]] = []
    after: list[int] = []

    def shell(argv: list[str], timeout: int) -> tuple[int, str]:
        calls.append(argv)
        return (3, "INFRA EXHAUSTED") if argv[argv.index("--block") + 1] == "2" else (0, "{}")

    rc = drv.run_blocks([1, 2, 3], name="m5-x", schedule_in_image="/app/evals/m5/s.json", workers=1,
                        sha="e" * 40, series="m5p", data_dir=tmp_path, shell=shell,
                        after_block=after.append, note=lambda m: None)  # fmt: skip
    assert rc == 3 and after == [1, 2] and len(calls) == 2


def test_driver_argv_lists_no_shell() -> None:
    argv = drv.harness_argv("m5-x", "/app/evals/m5/s.json", 1, 1, "e" * 40, "m5p")
    assert argv[:5] == ["sandbox", "exec", "-n", "m5-x", "--"]
    assert (
        argv[argv.index("--workers") + 1] == "1"
        and argv[argv.index("--expect-sha") + 1] == "e" * 40
    )
    assert all(isinstance(a, str) and ";" not in a and "&&" not in a for a in argv)


def test_dockerfile_copies_eval_files() -> None:
    text = (REPO / "deploy" / "openshell" / "Dockerfile.agent").read_text(encoding="utf-8")
    for f in ("evals/harness.py", "evals/b0_single_shot.py", "evals/freeze.py", "evals/conditions.py",
              "evals/m5_freeze.json", "evals/prompts", "evals/m5", "benchmark/manifest/jobs.v1.json"):  # fmt: skip
        assert f in text, f
    assert "/app\\n" in text  # /app on sys.path for `python3.12 -m evals.harness`


class _NoSampler:
    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    def __enter__(self) -> _NoSampler:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_driver_script_starts_from_any_cwd(tmp_path: Path) -> None:
    # M5 pilot finding: `python scripts/m5_run.py` put only scripts/ on sys.path; `evals` is not an
    # installed package, so the import failed outside pytest.
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "m5_run.py"), "--help"],
                       cwd=tmp_path, capture_output=True, text=True, timeout=120)  # fmt: skip
    assert r.returncode == 0, r.stderr[-800:]
    assert "--results-root" in r.stdout
