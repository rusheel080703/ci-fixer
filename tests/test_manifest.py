"""Offline tests for the M1 manifest freeze (selection, evaluation order, dev subset, schema)."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from benchmark.m1_filter import (
    FilterResult,
    build_job,
    dev_manifest,
    failing_command,
    freeze_manifest,
    round_robin_select,
)
from benchmark.m1_metadata_count import load_bug
from cifixer.schemas import JobManifest

FUNNEL = Path(__file__).parent / "fixtures" / "bugsinpy" / "funnel"
TF = "tests/rules/test_pip_unknown_command.py"


def thefuck_1():
    return load_bug(FUNNEL, "thefuck", 1)


def usable(job_id: str) -> FilterResult:
    return FilterResult(
        job_id=job_id,
        offline_ok=True,
        stable=True,
        runtime_ok=True,
        fix_valid=True,
        signature=[(f"{TF}::t2", "KeyError"), (f"{TF}::t1", "IndexError")],
        provided_failing_tests=[f"{TF}::t1", f"{TF}::t2"],
        baseline_failures_on_fixed=[f"{TF}::t9"],
        runtime_s_median=1.5,
    )


def pool(sizes: dict[str, int]):
    """Synthetic usable pool: {project: n bugs} -> (results, builds, bugs)."""
    results, builds, bugs = [], {}, {}
    for project, n in sizes.items():
        for i in range(1, n + 1):
            job_id = f"bugsinpy:{project}-{i}"
            bugs[job_id] = replace(thefuck_1(), project=project, bug_id=i)
            results.append(usable(job_id))
            builds[job_id] = {
                "job_id": job_id,
                "ok": True,
                "image_tag": f"cifixer-bugs/{project.lower()}-{i}:buggy",
                "image_id": f"sha256:{i:064x}",
                "size_mb": 700,
            }
    return results, builds, bugs


SIZES = {"youtube-dl": 39, "thefuck": 27, "black": 16, "tornado": 16, "fastapi": 15, "tqdm": 9}
SIZES |= {"luigi": 20, "sanic": 2, "httpie": 3, "cookiecutter": 3}


def test_failing_command_single_and_multi_line() -> None:
    bug = thefuck_1()
    assert failing_command(replace(bug, test_commands=(("pytest", "a.py::t"),))) == [
        "pytest",
        "a.py::t",
    ]
    # Multi-line: embed the (tox-rewritten) commands; the image's run_test.sh still says tox.
    two = replace(
        bug,
        test_commands=(("python", "-m", "pytest", "a.py::t1"), ("python", "-m", "pytest", "b.py")),
    )
    assert failing_command(two) == [
        "bash",
        "-e",
        "-c",
        "python -m pytest a.py::t1\npython -m pytest b.py",
    ]


def test_manifest_carries_provided_tests() -> None:
    results, builds, bugs = pool({"thefuck": 1})
    job = build_job(bugs["bugsinpy:thefuck-1"], results[0], builds["bugsinpy:thefuck-1"])
    assert job.provided_failing_tests == [f"{TF}::t1", f"{TF}::t2"]
    assert job.baseline_failures_on_fixed == [f"{TF}::t9"]
    assert job.failure_signature.test_id == f"{TF}::t1"  # first of the sorted signature
    assert job.failure_signature.exception_type == "IndexError"
    assert job.failure_class_hint == "code"
    assert job.image_digest == builds["bugsinpy:thefuck-1"]["image_id"]
    assert job.human_fix.diff_path == "benchmark/fixes/thefuck-1.diff"
    assert job.full_suite_command == ["python", "-m", "pytest", TF]


def test_round_robin_caps_projects_and_is_deterministic() -> None:
    ids = [f"bugsinpy:{p}-{i}" for p, n in SIZES.items() for i in range(1, n + 1)]
    picked = round_robin_select(ids, seed=599, per_project_cap=10, max_jobs=60)
    assert len(picked) == 60 and len(set(picked)) == 60
    per_project = Counter(j.removeprefix("bugsinpy:").rsplit("-", 1)[0] for j in picked)
    assert max(per_project.values()) <= 10
    assert per_project["sanic"] == 2 and per_project["httpie"] == 3  # small projects kept whole
    assert picked == round_robin_select(list(reversed(ids)), 599, 10, 60)  # input order irrelevant
    assert picked != round_robin_select(ids, 600, 10, 60)


def test_freeze_caps_at_60_with_seeded_order() -> None:
    results, builds, bugs = pool(SIZES)
    m1 = freeze_manifest(results, builds, bugs, seed=599, created="2026-12-03")
    m2 = freeze_manifest(list(reversed(results)), builds, bugs, seed=599, created="2026-12-03")
    assert len(m1.jobs) == 60
    assert m1.model_dump() == m2.model_dump()
    assert sorted(m1.evaluation_order) == sorted(j.job_id for j in m1.jobs)
    assert m1.evaluation_order != sorted(m1.evaluation_order)
    assert m1.selection.seed == 599 and m1.selection.per_project_cap == 10
    assert m1.selection.usable_pool == sum(SIZES.values())


def test_freeze_skips_rejected() -> None:
    results, builds, bugs = pool({"thefuck": 3})
    results[0] = replace(results[0], reject_reason="fixed_fails")
    m = freeze_manifest(results, builds, bugs, created="2026-12-03")
    assert {j.job_id for j in m.jobs} == {"bugsinpy:thefuck-2", "bugsinpy:thefuck-3"}


def test_dev_subset_is_disjoint_from_frozen_set() -> None:
    results, builds, bugs = pool(SIZES)
    frozen = freeze_manifest(results, builds, bugs, created="2026-12-03")
    dev = dev_manifest(results, builds, bugs, frozen, seed=599, size=10, created="2026-12-03")
    assert len(dev.jobs) == 10
    assert not {j.job_id for j in dev.jobs} & {j.job_id for j in frozen.jobs}
    assert dev.version == "dev.v1"


def test_manifest_roundtrip(tmp_path: Path) -> None:
    results, builds, bugs = pool({"thefuck": 2, "black": 2})
    m = freeze_manifest(results, builds, bugs, created="2026-12-03")
    path = tmp_path / "jobs.v1.json"
    path.write_text(m.model_dump_json(indent=2), encoding="utf-8")
    assert JobManifest.model_validate_json(path.read_text(encoding="utf-8")) == m


def test_freeze_rejects_unknown_fields(tmp_path: Path) -> None:
    results, builds, bugs = pool({"thefuck": 1})
    data = json.loads(
        freeze_manifest(results, builds, bugs, created="2026-12-03").model_dump_json()
    )
    data["jobs"][0]["flaky"] = True
    with pytest.raises(ValidationError):
        JobManifest.model_validate(data)


# ---- jobs.v1 errata (2026-12-04, M2 review decisions 1 and 2) -------------------------------------

REPO_MANIFESTS = [
    Path(__file__).parent.parent / "benchmark" / "manifest" / name
    for name in ("jobs.v1.json", "dev.v1.json")
]


def _frozen_jobs() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for path in REPO_MANIFESTS:
        for job in json.loads(path.read_text(encoding="utf-8"))["jobs"]:
            out[job["job_id"]] = job
    return out


def test_black9_suite_command_has_no_python2_module() -> None:
    job = _frozen_jobs()["bugsinpy:black-9"]
    assert job["full_suite_command"] == ["python", "-m", "unittest", "tests.test_black"]


def test_httpie5_baseline_id_is_whole() -> None:
    job = _frozen_jobs()["bugsinpy:httpie-5"]
    assert (
        "tests/tests.py::TestPrettyFlag::test_pretty_enabled_by_default"
        in job["baseline_failures_on_fixed"]
    )


def test_no_baseline_id_is_truncated() -> None:
    bad = [
        (jid, t)
        for jid, job in _frozen_jobs().items()
        for t in job["baseline_failures_on_fixed"]
        if " - " in t or t.endswith("...")
    ]
    assert bad == []
