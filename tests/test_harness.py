"""M5 Task 7: the eval harness (resume from the trace mirror, infra retries, per-run executor sha
check, condition registration before the session, model-alive check, one shared bucket)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

import pytest

from cifixer.agent.trace import RunSummary
from cifixer.store.trace_store import RunEndInfo
from evals import harness
from evals.conditions import RunKey
from evals.freeze import FreezeViolation

SHA = "e" * 40
RECORD = {"agent_core_sha256": "d" * 64, "executor_tag": "m5-pilot-1"}
JOBS = ["bugsinpy:thefuck-10", "bugsinpy:black-17"]
BLOCK = {"block": 1, "jobs": JOBS,
         "order": [[j, c, 1] for j in JOBS for c in ("B0", "FULL", "A1", "A2")]}  # fmt: skip
OK_VERSION = {"git_sha": SHA, "tag": "m5-pilot-1", "dirty": False, "frozen": True}


def _summary(run_id: str, stop: str | None = "fixed", error: str | None = None) -> RunSummary:
    return RunSummary(run_id, "j", stop, 0, 1, 1, 1, 1.0, 0, stop == "fixed", error)


@dataclass
class FakeDeps:
    """Records calls; `outcomes` maps (condition, attempt) -> error string or None (scored)."""

    outcomes: dict[tuple[str, int], str | None] = field(default_factory=dict)
    versions: list[dict[str, Any]] = field(default_factory=list)
    alive_results: list[bool] = field(default_factory=list)
    calls: list[tuple] = field(default_factory=list)
    ends: dict[str, RunEndInfo | None] = field(default_factory=dict)
    slept: list[float] = field(default_factory=list)
    buckets: list[int] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def version(self) -> dict[str, Any]:
        return (
            self.versions.pop(0) if len(self.versions) > 1 else (self.versions or [OK_VERSION])[0]
        )

    def register(self, run_id: str, job_id: str, condition: str) -> None:
        with self.lock:
            self.calls.append(("register", run_id, condition))

    def _run(self, run_id: str, condition: str, attempt: int) -> RunSummary:
        from cifixer.agent.budgets import shared_bucket

        err = self.outcomes.get((condition, attempt))
        with self.lock:
            self.calls.append(("run", run_id, condition))
            self.buckets.append(id(shared_bucket()))
            self.ends[run_id] = RunEndInfo(err, None if err else "fixed")
        if err == "raise":
            raise KeyError("bug in the harness path")
        return _summary(run_id, None if err else "fixed", err)

    def run_agent(self, job_id: str, condition: str, run_id: str, ctx: Any) -> RunSummary:
        return self._run(run_id, condition, ctx.attempt)

    def run_b0(self, job_id: str, run_id: str, ctx: Any) -> RunSummary:
        return self._run(run_id, "B0", ctx.attempt)

    def alive(self, block: int, n: int) -> bool:
        self.calls.append(("alive", block, n))
        return self.alive_results.pop(0) if self.alive_results else True

    def run_ids(self, series: str) -> list[str]:
        return sorted(self.ends)

    def last_run_end(self, run_id: str) -> RunEndInfo | None:
        return self.ends[run_id]

    def sleep(self, s: float) -> None:
        self.slept.append(s)

    def progress(self, line: dict[str, Any]) -> None:
        pass


def _run_block(deps: FakeDeps, workers: int = 1) -> harness.BlockResult:
    return harness.run_block(BLOCK, workers=workers, expected_sha=SHA, record=RECORD,
                             series="m5p", deps=deps)  # fmt: skip


def test_error_types_classified() -> None:
    for name in (
        "LLMUnavailable",
        "RateLimited",
        "ExecutorError",
        "SessionLost",
        "ExecutorUnavailable",
    ):
        assert harness.attempt_status(RunEndInfo(f"{name}: x", None)) == "infra", name
    assert harness.attempt_status(RunEndInfo("KeyError: 'x'", None)) == "harness_error"
    assert harness.attempt_status(RunEndInfo(None, "max_revisions")) == "scored"
    assert harness.attempt_status(RunEndInfo(None, "budget")) == "scored"


def test_attempt_without_run_end_is_infra() -> None:
    assert harness.attempt_status(None) == "infra"


def test_parse_run_id() -> None:
    from cifixer.agent.runner import eval_run_id

    rid = eval_run_id("m5p", "bugsinpy:black-17", "A2", 3, 2)
    assert harness.parse_run_id(rid, "m5p") == (RunKey("bugsinpy:black-17", "A2", 3), 2)
    assert harness.parse_run_id(rid, "m5") is None
    assert harness.parse_run_id("alive-m5p-b1-1-abcdef", "m5p") is None


def test_plan_block_resumes_and_puts_retries_last() -> None:
    k = [RunKey(*x) for x in BLOCK["order"]]
    attempts = {k[0]: ["scored"], k[1]: ["infra"], k[2]: ["infra", "infra"]}
    todo = harness.plan_block(BLOCK, attempts)
    assert todo[: len(k) - 3] == [(key, 1) for key in k[3:]]
    assert todo[-2:] == [(k[1], 2), (k[2], 3)]


def test_plan_block_infra_exhausted_after_three() -> None:
    key = RunKey(*BLOCK["order"][0])
    with pytest.raises(harness.InfraExhausted, match="thefuck-10"):
        harness.plan_block(BLOCK, {key: ["infra"] * 3})
    with pytest.raises(harness.HarnessError):
        harness.plan_block(BLOCK, {key: ["harness_error"]})


def test_block_runs_all_registers_first_and_completes() -> None:
    deps = FakeDeps()
    res = _run_block(deps)
    runs = [c for c in deps.calls if c[0] == "run"]
    assert len(runs) == 8 and res.scored == 8 and res.complete
    # each run is registered immediately before it runs, with its own condition
    seq = [c for c in deps.calls if c[0] in ("register", "run")]
    for reg, run in zip(seq[::2], seq[1::2], strict=True):
        assert reg[0] == "register" and run[0] == "run" and reg[1] == run[1] and reg[2] == run[2]
    assert [c[2] for c in runs] == [c for _, c, _ in BLOCK["order"]]  # schedule order


def test_infra_attempt_retried_after_alive_check() -> None:
    deps = FakeDeps(outcomes={("A1", 1): "ExecutorUnavailable: executor unreachable"})
    res = _run_block(deps)
    a1 = [c for c in deps.calls if c[0] == "run" and c[2] == "A1"]
    assert len(a1) == 4  # both jobs' A1 failed once and were retried
    assert ["-a2-" in c[1] for c in a1] == [False, False, True, True]
    alive_idx = [i for i, c in enumerate(deps.calls) if c[0] == "alive"]
    first_retry = deps.calls.index(a1[2])
    assert len(alive_idx) == 2 and alive_idx[1] < first_retry
    assert all(c[2] == "A1" for c in deps.calls[first_retry:] if c[0] == "run")  # retries last
    assert res.complete and res.infra == 2 and res.scored == 8


def test_harness_stops_on_executor_sha_change() -> None:
    moved = OK_VERSION | {"git_sha": "0" * 40}
    deps = FakeDeps(versions=[OK_VERSION, OK_VERSION, moved])
    with pytest.raises(FreezeViolation, match="executor sha"):
        _run_block(deps)
    assert len([c for c in deps.calls if c[0] == "run"]) == 2


def test_harness_error_stops_block() -> None:
    deps = FakeDeps(outcomes={("FULL", 1): "raise"})
    with pytest.raises(harness.HarnessError, match="KeyError"):
        _run_block(deps)
    assert len([c for c in deps.calls if c[0] == "run"]) == 2  # B0 then FULL, nothing after


def test_alive_check_failure_stops_block() -> None:
    deps = FakeDeps(alive_results=[False] * 7)
    with pytest.raises(harness.ModelDown):
        _run_block(deps)
    assert deps.slept == [600.0] * 6
    assert not [c for c in deps.calls if c[0] == "run"]


def test_harness_workers_share_one_bucket() -> None:
    deps = FakeDeps()
    res = _run_block(deps, workers=3)
    assert res.scored == 8 and len(set(deps.buckets)) == 1


def test_check_image_identity_refuses_wrong_sha_or_core() -> None:
    with pytest.raises(FreezeViolation, match="image git sha"):
        harness.check_own_identity("f" * 40, "d" * 64, RECORD, SHA)
    with pytest.raises(FreezeViolation, match="agent core"):
        harness.check_own_identity(SHA, "0" * 64, RECORD, SHA)
    harness.check_own_identity(SHA, "d" * 64, RECORD, SHA)
