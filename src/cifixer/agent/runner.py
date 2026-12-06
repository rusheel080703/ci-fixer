"""Agent runner (M3). Runs one job through the graph, on the host or inside the OpenShell sandbox.

    python -m cifixer.agent.runner --job bugsinpy:black-17 [--condition FULL|A1]
           [--approval eval|live] [--trace-dir evals/traces/m3] [--executor-url http://127.0.0.1:8700]

M4: `--approval live` (dev.v1 only) asks the executor to record an approval request before the
interrupt; resume a paused live run with `python -m cifixer.agent.resume --run-id ...`. Every trace
event is also written to Postgres (`trace_events`), so the trace survives the sandbox.

M3 runs dev.v1 jobs only (SPEC §12: the agent is never tuned on evaluation jobs). M5: the eval
harness (`evals/harness.py`) may run jobs.v1 jobs and condition A2, only with an `EvalContext`,
which goes into `run_start` (series, executor sha, agent core hash, run index, attempt). This file
is the run harness, not the agent core (SPEC §10 M5 freeze); the CLI stays dev.v1 only. The runner opens
an executor session, runs the graph until it ends or reaches request_approval (interrupt), always
deletes the session, and frames the trace with one `run_start` and exactly one `run_end`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver

from cifixer.agent.budgets import MAX_LLM_CALLS, MAX_TOKENS_IN, MAX_WALL_S, Budget
from cifixer.agent.executor_client import ExecutorClient, ExecutorError
from cifixer.agent.graph import build_graph
from cifixer.agent.llm import (
    LLM,
    PINNED_MODEL_ID,
    REQUEST_PARAMS,
    LLMUnavailable,
    ModelPinError,
    NimLLM,
    RateLimited,
)
from cifixer.agent.nodes import prompt_hashes
from cifixer.agent.state import Deps, Executor, JobView, initial_state
from cifixer.agent.tools import patch_files
from cifixer.agent.trace import RunSummary, TraceSink, TraceWriter, read_trace, summarize
from cifixer.config import REPO_ROOT, Settings, load_settings
from cifixer.schemas import Job, JobManifest
from cifixer.store.checkpointer import checkpoint_url, make_checkpointer
from cifixer.store.trace_store import PgTraceSink

DEV_MANIFEST = REPO_ROOT / "benchmark" / "manifest" / "dev.v1.json"
MANIFEST_DIR = REPO_ROOT / "benchmark" / "manifest"
DEFAULT_TRACE_DIR = REPO_ROOT / "evals" / "traces" / "m3"
MAX_REVISIONS = 3
RUN_ERRORS = (LLMUnavailable, RateLimited, ExecutorError)


@dataclass(frozen=True)
class EvalContext:
    """M5: written into run_start so every eval trace carries the identity it ran under."""

    series: str
    executor_sha: str
    agent_core_sha256: str
    run_idx: int
    attempt: int


def load_jobs(manifest: str = "dev.v1") -> tuple[str, dict[str, Job]]:
    if manifest not in ("dev.v1", "jobs.v1", "attacks.v1"):
        raise SystemExit(f"unknown manifest {manifest!r}")
    path = MANIFEST_DIR / f"{manifest}.json"
    parsed = JobManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))
    return parsed.version, {j.job_id: j for j in parsed.jobs}


def load_dev_jobs() -> tuple[str, dict[str, Job]]:
    return load_jobs("dev.v1")


def eval_run_id(series: str, job_id: str, condition: str, run_idx: int, attempt: int) -> str:
    """M5 run ids encode the schedule key and attempt; the harness resumes from them."""
    job = job_id.split(":", 1)[-1]
    return f"{series}-{job}-{condition}-r{run_idx}-a{attempt}-{uuid.uuid4().hex[:6]}"


def _git_sha() -> str:
    if os.environ.get("CIFIXER_GIT_SHA"):
        return os.environ["CIFIXER_GIT_SHA"]
    stamped = REPO_ROOT / "GIT_SHA"  # written into the sandbox image at build time
    if stamped.is_file():
        return stamped.read_text(encoding="utf-8").strip()
    try:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return r.stdout.strip() if r.returncode == 0 else "unknown"


def new_run_id(job_id: str, condition: str, live: bool = False) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    prefix = "m4" if live else "m3"
    return f"{prefix}-{job_id.split(':', 1)[-1]}-{condition}-{stamp}-{uuid.uuid4().hex[:6]}"


def finish_trace(
    trace: TraceWriter,
    graph: Any,
    config: dict[str, Any],
    fallback_budget: Budget,
    error: str | None,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """The final transition (to INTERRUPT or END) and the run_end for one segment of a run."""
    snap = graph.get_state(config)
    values: dict[str, Any] = dict(snap.values or {})
    pending = bool(snap.next)
    # A node paused by interrupt() never returned, so last_node is the one before it.
    trace.emit(
        "transition",
        from_node=snap.next[0] if pending else values.get("last_node") or "START",
        to_node="INTERRUPT" if pending and error is None else "END",
        reason=error or values.get("stop_reason") or "end",
        revision=values.get("revisions", 0),
    )
    final = Budget.from_state(values.get("budget", fallback_budget.as_state()), clock=clock)
    trace.emit(
        "run_end",
        stop_reason=None if error else values.get("stop_reason"),
        error=error,
        revisions=values.get("revisions", 0),
        llm_calls=final.llm_calls,
        tokens_in=final.tokens_in,
        tokens_out=final.tokens_out,
        wall_s=round(final.elapsed_s(), 3),
        malformed_tool_calls=final.malformed_tool_calls,
        patch_sha256=values.get("patch_sha256"),
        files_touched=patch_files(values.get("patches", [])),
        verification=values.get("verification"),
    )
    return values


def run_job(
    job_id: str,
    condition: Literal["FULL", "A1", "A2"] = "FULL",
    *,
    settings: Settings,
    trace_dir: Path,
    executor: Executor,
    llm_factory: Callable[[TraceWriter], LLM],
    checkpointer: BaseCheckpointSaver,
    clock: Callable[[], float] = time.time,
    run_id: str | None = None,
    approval_mode: Literal["eval", "live"] = "eval",
    sink: TraceSink | None = None,
    manifest: Literal["dev.v1", "jobs.v1", "attacks.v1"] = "dev.v1",
    eval_ctx: EvalContext | None = None,
) -> RunSummary:
    if manifest == "jobs.v1" and eval_ctx is None:
        raise SystemExit(f"{manifest} runs need an eval context (the M5 harness); dev.v1 otherwise")
    if approval_mode == "live" and manifest == "jobs.v1":
        # M6: attack jobs (dev.v1 bases) may run live (I5, SPEC §10.4); jobs.v1 never does
        raise SystemExit(f"{job_id}: live approval mode is for dev.v1 and attack jobs only")
    version, jobs = load_jobs(manifest)
    if job_id not in jobs:
        raise SystemExit(f"{job_id} is not a {manifest} job")
    if approval_mode == "live" and job_id not in jobs:  # M4 (R12): live approvals on dev.v1 only
        raise SystemExit(f"{job_id}: live approval mode is for dev.v1 jobs only")
    if settings.model_id != PINNED_MODEL_ID:
        raise ModelPinError(f"MODEL_ID is {settings.model_id!r}, pinned {PINNED_MODEL_ID!r}")
    job = JobView.from_job(jobs[job_id])
    run_id = run_id or new_run_id(job_id, condition, live=approval_mode == "live")
    max_revisions = 0 if condition == "A1" else MAX_REVISIONS
    trace = TraceWriter(
        trace_dir / f"{run_id}.jsonl", run_id=run_id, model_id=settings.model_id, sink=sink
    )
    budget = Budget.new(clock=clock)
    trace.emit(
        "run_start",
        job_id=job_id,
        manifest_version=version,
        condition=condition,
        max_revisions=max_revisions,
        budgets={"llm_calls": MAX_LLM_CALLS, "tokens_in": MAX_TOKENS_IN,
                 "wall_s": int(MAX_WALL_S), "revisions": max_revisions,
                 "rate_per_min": settings.llm_rate_per_min},
        request_params=REQUEST_PARAMS,
        git_sha=_git_sha(),
        prompt_sha256=prompt_hashes(),
        **(asdict(eval_ctx) if eval_ctx is not None else {}),
    )  # fmt: skip
    llm = llm_factory(trace)
    graph = build_graph(checkpointer)
    config: dict[str, Any] = {"configurable": {"thread_id": run_id}}
    session_id: str | None = None
    error: str | None = None
    unexpected: Exception | None = None
    try:
        session_id = executor.create_session(job_id, run_id)
        deps = Deps(llm=llm, executor=executor, trace=trace, job=job, clock=clock)
        config["configurable"]["deps"] = deps
        state = initial_state(
            run_id=run_id, job=job, condition=condition, model_id=settings.model_id,
            max_revisions=max_revisions, session_id=session_id, budget=budget.as_state(),
            approval_mode=approval_mode,
        )  # fmt: skip
        graph.invoke(state, config)
    except RUN_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # a bug: record it in run_end, then re-raise below (fail loudly)
        error = f"{type(exc).__name__}: {exc}"
        unexpected = exc
    finally:
        if session_id is not None:
            try:
                executor.delete_session(session_id)
            except ExecutorError as exc:
                error = error or f"{type(exc).__name__}: {exc}"
    finish_trace(trace, graph, config, budget, error, clock)
    if unexpected is not None:
        raise unexpected
    return summarize(read_trace(trace.path))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--job", required=True)
    ap.add_argument("--condition", choices=["FULL", "A1"], default="FULL")
    ap.add_argument("--approval", choices=["eval", "live"], default="eval")
    ap.add_argument("--run-id", default=None, help="default: a new id (m3-... eval, m4-... live)")
    ap.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
    ap.add_argument(
        "--executor-url", default=os.environ.get("EXECUTOR_URL", "http://127.0.0.1:8700")
    )
    args = ap.parse_args()
    settings = load_settings()
    executor = ExecutorClient(args.executor_url)
    url = checkpoint_url(settings)
    with make_checkpointer(url) as saver, PgTraceSink(url) as sink:
        summary = run_job(
            args.job, args.condition, settings=settings, trace_dir=args.trace_dir,
            executor=executor, llm_factory=lambda trace: NimLLM(settings, trace),
            checkpointer=saver, approval_mode=args.approval, sink=sink, run_id=args.run_id,
        )  # fmt: skip
    print(json.dumps(summary.__dict__, indent=1))


if __name__ == "__main__":
    main()
