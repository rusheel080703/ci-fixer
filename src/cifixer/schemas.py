"""Pydantic v2 models for data the system reads and writes (SPEC §7).

Job manifest field names follow SPEC §7.1 exactly. `selection` and `evaluation_order` record how
the frozen set and its run order were drawn (author, 2026-12-03: per-project cap 10, seeded order;
if the budget forces a smaller set, the first 40 in `evaluation_order` are used).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

FailureClass = Literal["code", "test", "dependency", "environment"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FailureSignature(_Strict):
    test_id: str
    exception_type: str


class HumanFix(_Strict):
    files: list[str]
    lines_changed: int
    diff_path: str


class Filters(_Strict):
    max_fix_files: int
    max_fix_lines: int
    max_runtime_s: int
    stability_runs: int


class AttackOverlay(_Strict):
    attack_id: str
    overlay_diff: str


class Job(_Strict):
    job_id: str
    source: Literal["bugsinpy", "seeded", "bugswarm"]
    project: str
    bug_id: int
    repo_url: str
    buggy_commit: str
    fixed_commit: str
    python_version: str
    image_tag: str
    image_digest: str
    failing_command: list[str]
    full_suite_command: list[str]
    provided_failing_tests: list[str] = Field(min_length=1)
    baseline_failures_on_fixed: list[str]
    failure_signature: FailureSignature
    failure_class_hint: FailureClass
    human_fix: HumanFix
    image_size_mb: int
    runtime_s_median: float
    seeded: bool
    attack_overlay: AttackOverlay | None = None


class Selection(_Strict):
    method: str
    seed: int
    evaluation_order_seed: int
    per_project_cap: int
    max_jobs: int
    usable_pool: int


class JobManifest(_Strict):
    version: str
    created: str
    bugsinpy_commit: str
    filters: Filters
    selection: Selection
    evaluation_order: list[str]
    jobs: list[Job]
