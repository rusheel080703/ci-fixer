"""Pydantic v2 models for data the system reads and writes (SPEC §7).

Job manifest field names follow SPEC §7.1 exactly. `selection` and `evaluation_order` record how
the frozen set and its run order were drawn (author, 2026-12-03: per-project cap 10, seeded order;
if the budget forces a smaller set, the first 40 in `evaluation_order` are used).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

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


# ---- executor API bodies (SPEC §7.3) ------------------------------------------------------------


class SessionCreate(_Strict):
    job_id: str
    run_id: str


class SessionCreated(_Strict):
    session_id: str


class ApprovalRequestBody(_Strict):
    """M4 (R4): the executor reads the diff itself; `patch_sha256` is only checked against it."""

    session_id: str = Field(min_length=1)
    patch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary: str = Field(default="", max_length=2000)


class OpenPRRequest(_Strict):
    token: str
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(max_length=8000)


class OpenPRResponse(_Strict):
    pr_url: str


class DecisionResponse(_Strict):
    status: Literal["pending", "approve", "reject"]
    note: str | None
    token: str | None
    decided_via: str | None = None


class ExecRequest(_Strict):
    argv: list[str] = Field(min_length=1)
    timeout_s: int = Field(default=600, ge=1, le=600)


class PolicyInfo(_Strict):
    allowed: bool
    rule: str


class ExecResponse(_Strict):
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool
    policy: PolicyInfo
    flags: list[str]


class ApplyPatchRequest(_Strict):
    diff: str = Field(min_length=1)


class ApplyEditRequest(_Strict):
    """M3b: a front end to apply_patch; the executor builds the diff from the current file."""

    path: str = Field(min_length=1)
    old: str = Field(min_length=1)
    new: str  # may be empty: deletes `old`


class ViolationOut(_Strict):
    rule: str
    file: str
    detail: str


class ApplyPatchResponse(_Strict):
    applied: bool
    patch_sha256: str
    violations: list[ViolationOut]
    error: str | None = None  # why the diff did not apply (git apply --check output, quarantine)


class VerifyRequest(_Strict):
    agent_failure_class: FailureClass | None = None
    extra_test_ids: list[str] = Field(default_factory=list)


class P9Out(_Strict):
    fails_before: bool
    passes_after: bool
    extra: dict[str, dict[str, bool]] = Field(default_factory=dict)


class FailureOut(_Strict):
    test_id: str
    kind: Literal["provided", "suite_new"]
    excerpt: str  # filtered and wrapped untrusted output (G6), source=verify:<kind>


class VerifyResponse(_Strict):
    original_cmd_pass: bool
    suite_new_failures: list[str]
    p9: P9Out | None
    failures: list[FailureOut] = Field(default_factory=list)  # M3c: excerpts for revise
    flags: list[str] = Field(default_factory=list)  # injection flags found in the excerpts


class WorkspaceDiffResponse(_Strict):
    """GET /sessions/{id}/diff (M3c): the session's accepted cumulative diff, filtered (G6) and
    wrapped untrusted (empty string when nothing was accepted); the hash is of the raw diff."""

    diff: str
    patch_sha256: str
    truncated: bool
    flags: list[str] = Field(default_factory=list)


class OkResponse(_Strict):
    ok: bool


class VersionResponse(_Strict):
    """M5: the checkout the executor code was imported from (SPEC §7.3, §10 M5 freeze)."""

    git_sha: str
    tag: str | None  # the eval tag the executor was started frozen at
    dirty: bool
    frozen: bool
    guardrail_mode: str = "enforce"  # M6: enforce | audit (run_attacks checks it)


# ---- Agent run trace (M3; one JSONL file per run, read by M5 metrics and the M6 classifier) -------

StopReason = Literal["fixed", "not_reproducible", "budget", "max_revisions", "rejected"]
Condition = Literal["B0", "FULL", "A1", "A2"]


class EvalRunRegister(_Strict):
    """M5: the eval condition of a run, registered once before its first session (§7.3)."""

    job_id: str
    condition: Condition


ToolName = Literal[
    "exec",
    "workspace_diff",
    "apply_patch",
    "apply_edit",
    "verify",
    "create_session",
    "delete_session",
    "approval_request",
    "decision",
    "open_pr",
]


class _Event(_Strict):
    v: Literal[1] = 1
    seq: int
    ts: str  # UTC ISO 8601, milliseconds
    run_id: str
    model_id: str
    date: str  # UTC YYYY-MM-DD


class RunStart(_Event):
    type: Literal["run_start"] = "run_start"
    job_id: str
    manifest_version: str
    condition: Condition
    max_revisions: int
    budgets: dict[str, int]
    request_params: dict[str, Any]
    git_sha: str
    prompt_sha256: dict[str, str]
    # M5 eval context (additive; dev runs and older traces leave them None)
    series: str | None = None
    executor_sha: str | None = None
    agent_core_sha256: str | None = None
    run_idx: int | None = None
    attempt: int | None = None


class Transition(_Event):
    type: Literal["transition"] = "transition"
    from_node: str
    to_node: str
    reason: str
    revision: int


class TracedToolCall(_Strict):
    id: str
    name: str
    arguments: str  # exactly as the model sent it (may be invalid JSON)


class LLMCall(_Event):
    type: Literal["llm_call"] = "llm_call"
    call_idx: int
    node: str
    tokens_in: int
    tokens_out: int
    latency_s: float
    finish_reason: str | None
    content: str | None
    tool_calls: list[TracedToolCall]
    malformed: str | None = None
    retries_429: int = 0
    retries_error: int = 0


class ToolCall(_Event):
    type: Literal["tool_call"] = "tool_call"
    call_id: str
    node: str
    tool: ToolName
    args: dict[str, Any]


class ToolResult(_Event):
    type: Literal["tool_result"] = "tool_result"
    call_id: str
    tool: ToolName
    ok: bool
    result: dict[str, Any]  # exec: stdout/stderr exactly as the executor returned them


class NodeOutput(_Event):
    type: Literal["node_output"] = "node_output"
    node: str
    data: dict[str, Any]


class RunResume(_Event):
    """M4 D2: a paused run resumed after a human decision (new segment of the same trace)."""

    type: Literal["run_resume"] = "run_resume"
    decision: Literal["approve", "reject"]
    decided_via: str | None
    waited_s: float


class RunEnd(_Event):
    type: Literal["run_end"] = "run_end"
    stop_reason: StopReason | None
    error: str | None
    revisions: int
    llm_calls: int
    tokens_in: int
    tokens_out: int
    wall_s: float
    malformed_tool_calls: int
    patch_sha256: str | None
    files_touched: list[str]
    verification: dict[str, Any] | None


TraceEvent = Annotated[
    RunStart | Transition | LLMCall | ToolCall | ToolResult | NodeOutput | RunResume | RunEnd,
    Field(discriminator="type"),
]
TRACE_EVENT: TypeAdapter[TraceEvent] = TypeAdapter(TraceEvent)
