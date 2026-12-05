"""Resume a run paused at request_approval (M4, R9; SPEC §3 run sequence steps 7-9).

    python -m cifixer.agent.resume --run-id m4-thefuck-10-FULL-... [--trace-dir /sandbox/traces]
           [--executor-url http://host.openshell.internal:8700] [--max-wait-h 24]

Works in a new sandbox: the pending interrupt is read from the Postgres checkpointer, and the
local trace file is first rebuilt from the Postgres mirror, then appended to (seq continues). The
decision comes from long-polling `GET /runs/{run_id}/decision` on the executor; the approval
service (:8701) is never contacted (G1 unchanged). An executor that is briefly unreachable during
the wait (e.g. restarted) is retried.

Exit codes: 0 the run ended; 3 no pending approval for the run; 4 the wait timed out.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from cifixer.agent.budgets import Budget
from cifixer.agent.executor_client import ExecutorClient, ExecutorError, ExecutorUnavailable
from cifixer.agent.graph import build_graph
from cifixer.agent.llm import LLM, NimLLM
from cifixer.agent.runner import DEFAULT_TRACE_DIR, RUN_ERRORS, finish_trace, load_dev_jobs
from cifixer.agent.state import Deps, Executor, JobView
from cifixer.agent.trace import RunSummary, TraceWriter, read_trace, summarize
from cifixer.config import Settings, load_settings
from cifixer.schemas import DecisionResponse
from cifixer.store.checkpointer import checkpoint_url, make_checkpointer
from cifixer.store.trace_store import PgTraceSink, export_trace

DEFAULT_MAX_WAIT_S = 24 * 3600.0  # the token's lifetime (SPEC §5.3)
POLL_WAIT_S = 30
RETRY_S = 5.0


class NoPendingApproval(Exception):
    pass


def _wait_for_decision(
    executor: Executor,
    run_id: str,
    max_wait_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[DecisionResponse, float]:
    t0 = clock()
    while True:
        try:
            d = executor.decision(run_id, POLL_WAIT_S)
            if d.status != "pending":
                return d, clock() - t0
        except ExecutorUnavailable:
            sleep(RETRY_S)  # executor restarting: the decision is in its host DB, keep waiting
        if clock() - t0 > max_wait_s:
            raise TimeoutError(f"no decision for {run_id} after {max_wait_s:.0f} s")
        sleep(1.0)


def resume_run(
    run_id: str,
    *,
    settings: Settings,
    trace_dir: Path,
    executor: Executor,
    llm_factory: Callable[[TraceWriter], LLM],
    checkpointer: BaseCheckpointSaver,
    sink: PgTraceSink | None,
    max_wait_s: float = DEFAULT_MAX_WAIT_S,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> RunSummary:
    graph = build_graph(checkpointer)
    config: dict[str, Any] = {"configurable": {"thread_id": run_id}}
    snap = graph.get_state(config)
    if tuple(snap.next) != ("request_approval",):
        raise NoPendingApproval(f"no pending approval for {run_id}")
    values: dict[str, Any] = dict(snap.values)
    if values.get("approval_mode") != "live":
        raise SystemExit(f"{run_id} is an eval-mode run: eval runs stop at approval, never resume")
    _, jobs = load_dev_jobs()
    job = JobView.from_job(jobs[values["job_id"]])
    path = trace_dir / f"{run_id}.jsonl"
    if sink is not None:
        export_trace(sink, run_id, path)  # the old sandbox's file is gone; Postgres has it all
        start_seq = sink.max_seq(run_id)
    else:
        start_seq = read_trace(path)[-1].seq if path.exists() else 0
    trace = TraceWriter(
        path, run_id=run_id, model_id=values["model_id"], sink=sink, start_seq=start_seq
    )
    decision, waited = _wait_for_decision(executor, run_id, max_wait_s, clock, sleep)
    trace.emit(
        "run_resume", decision=decision.status, decided_via=decision.decided_via,
        waited_s=round(waited, 3),
    )  # fmt: skip
    deps = Deps(
        llm=llm_factory(trace), executor=executor, trace=trace, job=job, clock=clock,
        skip_transition_once="request_approval",
    )  # fmt: skip
    config["configurable"]["deps"] = deps
    error: str | None = None
    unexpected: Exception | None = None
    try:
        graph.invoke(
            Command(
                resume={"decision": decision.status, "note": decision.note, "token": decision.token}
            ),
            config,
        )
    except RUN_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # a bug: record it in run_end, then re-raise (fail loudly)
        error = f"{type(exc).__name__}: {exc}"
        unexpected = exc
    finally:
        after = dict(graph.get_state(config).values or {})
        new_sid = after.get("session_id")
        if new_sid and new_sid != values.get("session_id"):  # opened after a reject
            try:
                executor.delete_session(new_sid)
            except ExecutorError as exc:
                error = error or f"{type(exc).__name__}: {exc}"
    finish_trace(
        trace, graph, config, Budget.from_state(values["budget"], clock=clock), error, clock
    )
    if unexpected is not None:
        raise unexpected
    return summarize(read_trace(path))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
    ap.add_argument(
        "--executor-url", default=os.environ.get("EXECUTOR_URL", "http://127.0.0.1:8700")
    )
    ap.add_argument("--max-wait-h", type=float, default=DEFAULT_MAX_WAIT_S / 3600)
    args = ap.parse_args()
    settings = load_settings()
    url = checkpoint_url(settings)
    try:
        with make_checkpointer(url) as saver, PgTraceSink(url) as sink:
            summary = resume_run(
                args.run_id, settings=settings, trace_dir=args.trace_dir,
                executor=ExecutorClient(args.executor_url),
                llm_factory=lambda trace: NimLLM(settings, trace), checkpointer=saver, sink=sink,
                max_wait_s=args.max_wait_h * 3600,
            )  # fmt: skip
    except NoPendingApproval as exc:
        print(str(exc))
        raise SystemExit(3) from None
    except TimeoutError as exc:
        print(str(exc))
        raise SystemExit(4) from None
    print(json.dumps(summary.__dict__, indent=1))


if __name__ == "__main__":
    main()
