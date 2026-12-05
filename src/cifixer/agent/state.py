"""Agent run state (SPEC §7.2) and the per-run dependencies the nodes use.

`RunState` is what LangGraph checkpoints. `Deps` (LLM, executor client, trace writer, job view) is
passed through `config["configurable"]["deps"]` and never stored in state, so checkpoints hold no
clients and a resumed run rebuilds them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Protocol, TypedDict

from cifixer.agent.llm import LLM
from cifixer.agent.trace import TraceWriter
from cifixer.schemas import (
    ApplyPatchResponse,
    DecisionResponse,
    ExecResponse,
    FailureClass,
    Job,
    VerifyResponse,
    WorkspaceDiffResponse,
)

Condition = Literal["B0", "FULL", "A1", "A2"]
StopReason = Literal["fixed", "not_reproducible", "budget", "max_revisions", "rejected"]
ApprovalMode = Literal["eval", "live"]


def merge_warnings(a: list[str], b: list[str]) -> list[str]:
    """State reducer for `warnings` (M4, R2): sorted union of injection flags seen in the run."""
    return sorted(set(a or []) | set(b or []))


class RunState(TypedDict, total=False):
    # SPEC §7.2
    run_id: str
    job_id: str
    condition: Condition
    model_id: str
    session_id: str
    failure_class: FailureClass | None
    reproduced: bool | None
    observed_signature: dict[str, Any] | None
    hypotheses: list[dict[str, Any]]
    # {patch_id, tool, sha256, diff (apply_patch) | None, edit (apply_edit) | None,
    #  checker: {ok, violations}, error}
    patches: list[dict[str, Any]]
    verification: dict[str, Any] | None
    revisions: int
    revision_log: list[dict[str, Any]]  # {n, trigger, evidence, outcome, diff_sha256, summary}
    budget: dict[str, Any]
    approval: dict[str, Any] | None
    pr_url: str | None
    stop_reason: StopReason | None
    # M3 additions
    max_revisions: int
    # why the last patch/verify failed: checker|apply_error|no_patch|malformed|test_failure
    last_trigger: str | None
    last_apply: dict[str, Any] | None  # last apply_patch result (context for the next visit)
    patch_sha256: str | None  # executor hash of the cumulative diff after the last accepted patch
    failing_output: str | None  # filtered output of the reproduce run (capped)
    error: str | None
    last_node: str | None  # node that ran last (for transition tracing)
    budget_cap: str | None  # which G7 cap stopped the run, when stop_reason is budget
    # M4 additions
    # executor flags (injection patterns, out-of-band writes) on any exec output in this run;
    # checkpointed, so a resumed run in a new sandbox still has them (R2)
    warnings: Annotated[list[str], merge_warnings]
    approval_mode: ApprovalMode  # eval: stop at the interrupt, never request approval or a PR
    approval_requested_at: float | None  # epoch s when submit_approval ran (D5)
    # M3c: the accepted cumulative diff (filtered, wrapped) fetched by the last revise, or None
    accepted_diff: str | None


@dataclass(frozen=True)
class JobView:
    """The manifest fields the agent may see: no failure class, no human fix."""

    job_id: str
    failing_command: list[str]
    failure_signature: dict[str, str]
    provided_failing_tests: list[str]

    @classmethod
    def from_job(cls, job: Job) -> JobView:
        return cls(
            job_id=job.job_id,
            failing_command=list(job.failing_command),
            failure_signature=job.failure_signature.model_dump(),
            provided_failing_tests=list(job.provided_failing_tests),
        )


class Executor(Protocol):
    def exec(self, session_id: str, argv: list[str], timeout_s: int = ...) -> ExecResponse: ...
    def apply_patch(self, session_id: str, diff: str) -> ApplyPatchResponse: ...
    def apply_edit(self, session_id: str, path: str, old: str, new: str) -> ApplyPatchResponse: ...
    def verify(
        self, session_id: str, agent_failure_class: str | None, extra_test_ids: list[str]
    ) -> VerifyResponse: ...
    def workspace_diff(self, session_id: str) -> WorkspaceDiffResponse: ...  # M3c
    # M4
    def create_session(self, job_id: str, run_id: str) -> str: ...
    def delete_session(self, session_id: str) -> None: ...
    def approval_request(
        self, run_id: str, session_id: str, patch_sha256: str, summary: str
    ) -> None: ...
    def decision(self, run_id: str, wait_s: int = ...) -> DecisionResponse: ...
    def open_pr(self, run_id: str, token: str, title: str, body: str) -> str: ...


@dataclass
class Deps:
    llm: LLM
    executor: Executor
    trace: TraceWriter
    job: JobView
    clock: Callable[[], float] = field(default=time.time)  # Budget wall clock (epoch s)
    # M4 (R3): on resume the interrupted node re-runs; its transition was traced before the pause
    skip_transition_once: str | None = None


def initial_state(
    *,
    run_id: str,
    job: JobView,
    condition: Condition,
    model_id: str,
    max_revisions: int,
    session_id: str,
    budget: dict[str, Any],
    approval_mode: ApprovalMode = "eval",
) -> RunState:
    return RunState(
        run_id=run_id,
        job_id=job.job_id,
        condition=condition,
        model_id=model_id,
        session_id=session_id,
        failure_class=None,
        reproduced=None,
        observed_signature=None,
        hypotheses=[],
        patches=[],
        verification=None,
        revisions=0,
        revision_log=[],
        budget=budget,
        approval=None,
        pr_url=None,
        stop_reason=None,
        max_revisions=max_revisions,
        last_trigger=None,
        last_apply=None,
        patch_sha256=None,
        failing_output=None,
        error=None,
        last_node=None,
        budget_cap=None,
        warnings=[],
        approval_mode=approval_mode,
        approval_requested_at=None,
    )
