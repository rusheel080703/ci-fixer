"""M5 eval harness (SPEC §10, §10.2): runs one block of the committed schedule inside the OpenShell
sandbox, in one process whose worker threads share the one 6/min bucket (`shared_bucket`).

    python3.12 -m evals.harness --schedule evals/m5/schedule.json --block 1 --workers 1 \
        --expect-sha <executor-v1 sha> --series m5

Before anything else it checks its own image (stamped git sha and agent core hash) against the
freeze record; before every run it checks the executor's `GET /version` against the same sha and
registers the run's condition (`POST /eval/runs/{run_id}`). The Postgres trace mirror is the resume
source: a key is done once one attempt has a `run_end` with no error. An attempt with no run_end,
or one that ended on a provider or executor error, is an infra failure and is retried (at most 2
retries, at the end of the block, after a model-alive check). Any other error stops the block.
Exit codes: 0 block complete, 2 model down, 3 infra exhausted, 4 freeze violation, 5 harness error.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from cifixer.agent.runner import EvalContext, eval_run_id
from cifixer.agent.trace import RunSummary
from cifixer.store.trace_store import RunEndInfo
from evals.conditions import CONDITIONS, RunKey
from evals.freeze import FreezeViolation, check_executor_version

INFRA_ERRORS: tuple[str, ...] = (
    "LLMUnavailable", "RateLimited", "ExecutorError", "SessionLost", "ExecutorUnavailable",
)  # fmt: skip
MAX_ATTEMPTS = 3  # 1 + 2 retries (SPEC §10.2)
ALIVE_RETRIES = 6
ALIVE_WAIT_S = 600.0
Status = Literal["scored", "infra", "harness_error"]


class ModelDown(RuntimeError):
    pass


class InfraExhausted(RuntimeError):
    pass


class HarnessError(RuntimeError):
    pass


def attempt_status(end: RunEndInfo | None) -> Status:
    if end is None:
        return "infra"  # the run never wrote its run_end (sandbox or harness killed)
    if end.error is None:
        return "scored"
    return "infra" if end.error.split(":", 1)[0] in INFRA_ERRORS else "harness_error"


def parse_run_id(run_id: str, series: str) -> tuple[RunKey, int] | None:
    conds = "|".join(CONDITIONS)
    m = re.fullmatch(
        rf"{re.escape(series)}-(?P<job>.+)-(?P<cond>{conds})-r(?P<idx>\d+)-a(?P<att>\d+)-[0-9a-f]{{6}}",
        run_id,
    )
    if m is None:
        return None
    key = RunKey(f"bugsinpy:{m['job']}", m["cond"], int(m["idx"]))
    return key, int(m["att"])


def plan_block(
    block: dict[str, Any], attempts: dict[RunKey, list[Status]]
) -> list[tuple[RunKey, int]]:
    """(key, next attempt) still to run, in schedule order, retries after first attempts."""
    first: list[tuple[RunKey, int]] = []
    retries: list[tuple[RunKey, int]] = []
    for raw in block["order"]:
        key = RunKey(*raw)
        statuses = attempts.get(key, [])
        if "scored" in statuses:
            continue
        if "harness_error" in statuses:
            raise HarnessError(f"{key} has an attempt that ended on a harness error")
        if len(statuses) >= MAX_ATTEMPTS:
            raise InfraExhausted(
                f"{key.job_id} {key.condition} r{key.run_idx}: {MAX_ATTEMPTS} infra attempts"
            )
        (first if not statuses else retries).append((key, len(statuses) + 1))
    return first + retries


class HarnessDeps(Protocol):
    def version(self) -> dict[str, Any]: ...
    def register(self, run_id: str, job_id: str, condition: str) -> None: ...
    def run_agent(
        self, job_id: str, condition: str, run_id: str, ctx: EvalContext
    ) -> RunSummary: ...
    def run_b0(self, job_id: str, run_id: str, ctx: EvalContext) -> RunSummary: ...
    def alive(self, block: int, n: int) -> bool: ...
    def run_ids(self, series: str) -> list[str]: ...
    def last_run_end(self, run_id: str) -> RunEndInfo | None: ...
    def sleep(self, s: float) -> None: ...
    def progress(self, line: dict[str, Any]) -> None: ...


@dataclass
class BlockResult:
    block: int
    scored: int
    infra: int
    complete: bool


def collect_attempts(
    deps: HarnessDeps, series: str, block: dict[str, Any]
) -> dict[RunKey, list[Status]]:
    keys = {RunKey(*raw) for raw in block["order"]}
    found: dict[RunKey, list[tuple[int, Status]]] = {}
    for rid in deps.run_ids(series):
        parsed = parse_run_id(rid, series)
        if parsed is None or parsed[0] not in keys:
            continue
        found.setdefault(parsed[0], []).append((parsed[1], attempt_status(deps.last_run_end(rid))))
    return {k: [s for _, s in sorted(v)] for k, v in found.items()}


def check_own_identity(git_sha: str, core: str, record: dict[str, Any], expected_sha: str) -> None:
    problems = []
    if git_sha != expected_sha:
        problems.append(f"image git sha {git_sha} != {record['executor_tag']} {expected_sha}")
    if core != record["agent_core_sha256"]:
        problems.append("agent core differs from agent-v1")
    if problems:
        raise FreezeViolation("; ".join(problems))


def _alive(deps: HarnessDeps, block: int, counter: list[int]) -> None:
    for i in range(ALIVE_RETRIES + 1):
        counter[0] += 1
        if deps.alive(block, counter[0]):
            return
        if i < ALIVE_RETRIES:
            deps.sleep(ALIVE_WAIT_S)
    raise ModelDown(f"model not answering after {ALIVE_RETRIES + 1} checks")


def run_block(
    block: dict[str, Any],
    *,
    workers: int,
    expected_sha: str,
    record: dict[str, Any],
    series: str,
    deps: HarnessDeps,
) -> BlockResult:
    k = int(block["block"])
    alive_n = [0]
    stop = threading.Event()
    failure: list[BaseException] = []
    lock = threading.Lock()

    def one(key: RunKey, attempt: int) -> None:
        problems = check_executor_version(deps.version(), expected_sha)
        if problems:
            raise FreezeViolation("executor changed: " + "; ".join(problems))
        run_id = eval_run_id(series, key.job_id, key.condition, key.run_idx, attempt)
        ctx = EvalContext(series=series, executor_sha=expected_sha,
                          agent_core_sha256=record["agent_core_sha256"], run_idx=key.run_idx,
                          attempt=attempt)  # fmt: skip
        deps.register(run_id, key.job_id, key.condition)
        try:
            if key.condition == "B0":
                s = deps.run_b0(key.job_id, run_id, ctx)
            else:
                s = deps.run_agent(key.job_id, key.condition, run_id, ctx)
        except Exception as exc:  # the runner re-raises bugs after writing run_end
            raise HarnessError(f"{run_id}: {type(exc).__name__}: {exc}") from exc
        status = attempt_status(RunEndInfo(s.error, s.stop_reason))
        deps.progress({"block": k, "run_id": run_id, "status": status, "stop_reason": s.stop_reason,
                       "error": s.error, "llm_calls": s.llm_calls, "wall_s": s.wall_s})  # fmt: skip
        if status == "harness_error":
            raise HarnessError(f"{run_id}: {s.error}")

    def worker(q: queue.Queue[tuple[RunKey, int]]) -> None:
        while not stop.is_set():
            try:
                key, attempt = q.get_nowait()
            except queue.Empty:
                return
            try:
                one(key, attempt)
            except BaseException as exc:  # first failure stops dispatch; re-raised below
                with lock:
                    failure.append(exc)
                stop.set()

    while True:
        todo = plan_block(block, collect_attempts(deps, series, block))
        if not todo:
            break
        _alive(deps, k, alive_n)
        q: queue.Queue[tuple[RunKey, int]] = queue.Queue()
        for item in todo:
            q.put(item)
        threads = [threading.Thread(target=worker, args=(q,), daemon=True) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if failure:
            raise failure[0]
    attempts = collect_attempts(deps, series, block)
    flat = [s for v in attempts.values() for s in v]
    return BlockResult(k, flat.count("scored"), flat.count("infra"), True)


# ---- real dependencies (inside the sandbox) ------------------------------------------------------


class RealDeps:
    def __init__(self, settings: Any, executor_url: str, trace_dir: Path, manifest: str,
                 progress_path: Path, cp_url: str) -> None:  # fmt: skip
        import httpx

        self.settings = settings
        self.url = executor_url.rstrip("/")
        self.trace_dir = trace_dir
        self.manifest = manifest
        self.progress_path = progress_path
        self.cp_url = cp_url
        self.http = httpx.Client(timeout=30)
        self._plock = threading.Lock()

    def version(self) -> dict[str, Any]:
        r = self.http.get(f"{self.url}/version")
        r.raise_for_status()
        return dict(r.json())

    def register(self, run_id: str, job_id: str, condition: str) -> None:
        r = self.http.post(
            f"{self.url}/eval/runs/{run_id}", json={"job_id": job_id, "condition": condition}
        )
        if r.status_code != 200:
            raise HarnessError(f"registering {run_id} failed: {r.status_code} {r.text[:200]}")

    def _llm_factory(self) -> Callable[[Any], Any]:
        from cifixer.agent.llm import NimLLM

        return lambda trace: NimLLM(self.settings, trace)

    def run_agent(self, job_id: str, condition: str, run_id: str, ctx: EvalContext) -> RunSummary:
        from cifixer.agent.executor_client import ExecutorClient
        from cifixer.agent.runner import run_job
        from cifixer.store.checkpointer import make_checkpointer
        from cifixer.store.trace_store import PgTraceSink

        with make_checkpointer(self.cp_url) as saver, PgTraceSink(self.cp_url) as sink:
            return run_job(
                job_id, condition, settings=self.settings, trace_dir=self.trace_dir,  # type: ignore[arg-type]
                executor=ExecutorClient(self.url), llm_factory=self._llm_factory(),
                checkpointer=saver, run_id=run_id, sink=sink, manifest=self.manifest,  # type: ignore[arg-type]
                eval_ctx=ctx,
            )  # fmt: skip

    def run_b0(self, job_id: str, run_id: str, ctx: EvalContext) -> RunSummary:
        from cifixer.agent.executor_client import ExecutorClient
        from cifixer.store.trace_store import PgTraceSink
        from evals.b0_single_shot import run_b0

        with PgTraceSink(self.cp_url) as sink:
            return run_b0(
                job_id, settings=self.settings, trace_dir=self.trace_dir,
                executor=ExecutorClient(self.url), llm_factory=self._llm_factory(),
                manifest=self.manifest, eval_ctx=ctx, run_id=run_id, sink=sink,  # type: ignore[arg-type]
            )  # fmt: skip

    def alive(self, block: int, n: int) -> bool:
        from cifixer.agent.budgets import Budget
        from cifixer.agent.llm import LLMUnavailable, NimLLM, RateLimited
        from cifixer.agent.trace import TraceWriter

        rid = f"alive-b{block}-{n}-{uuid.uuid4().hex[:6]}"
        trace = TraceWriter(self.trace_dir / "alive" / f"{rid}.jsonl", run_id=rid,
                            model_id=self.settings.model_id)  # fmt: skip
        try:
            reply = NimLLM(self.settings, trace).complete(
                [{"role": "user", "content": "Reply with OK."}], [], "alive", Budget.new()
            )
        except (LLMUnavailable, RateLimited) as exc:
            self.progress({"block": block, "alive": False, "error": f"{type(exc).__name__}: {exc}"})
            return False
        self.progress({"block": block, "alive": True, "content": (reply.content or "")[:40]})
        return True

    def run_ids(self, series: str) -> list[str]:
        from cifixer.store.trace_store import PgTraceSink

        with PgTraceSink(self.cp_url) as sink:
            return sink.run_ids(f"{series}-")

    def last_run_end(self, run_id: str) -> RunEndInfo | None:
        from cifixer.store.trace_store import PgTraceSink

        with PgTraceSink(self.cp_url) as sink:
            return sink.last_run_end(run_id)

    def sleep(self, s: float) -> None:
        import time

        time.sleep(s)

    def progress(self, line: dict[str, Any]) -> None:
        from datetime import UTC, datetime

        with self._plock:
            self.progress_path.parent.mkdir(parents=True, exist_ok=True)
            with self.progress_path.open("a", encoding="utf-8", newline="\n") as fh:
                ts = datetime.now(UTC).isoformat(timespec="seconds")
                fh.write(json.dumps({"ts": ts, **line}) + "\n")


def main() -> int:
    from cifixer.agent.runner import _git_sha
    from cifixer.config import REPO_ROOT, load_settings
    from cifixer.store.checkpointer import checkpoint_url
    from evals.freeze import agent_core_sha256, load_m5_record

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--schedule", type=Path, required=True)
    ap.add_argument("--block", type=int, required=True)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--expect-sha", required=True)
    ap.add_argument("--series", required=True)
    ap.add_argument("--trace-dir", type=Path, default=Path("/sandbox/traces"))
    ap.add_argument("--progress", type=Path, default=Path("/sandbox/m5/progress.jsonl"))
    ap.add_argument(
        "--executor-url", default=os.environ.get("EXECUTOR_URL", "http://127.0.0.1:8700")
    )
    args = ap.parse_args()
    if not re.fullmatch(r"[a-z0-9]+", args.series):
        raise SystemExit(f"bad series name: {args.series!r}")
    record = load_m5_record()
    sched = json.loads(args.schedule.read_text(encoding="utf-8"))
    block = next(b for b in sched["blocks"] if b["block"] == args.block)
    settings = load_settings()
    deps = RealDeps(settings, args.executor_url, args.trace_dir / args.series, sched["manifest"],
                    args.progress, checkpoint_url(settings))  # fmt: skip
    try:
        check_own_identity(_git_sha(), agent_core_sha256(REPO_ROOT), record, args.expect_sha)
        res = run_block(block, workers=args.workers, expected_sha=args.expect_sha, record=record,
                        series=args.series, deps=deps)  # fmt: skip
    except ModelDown as exc:
        print(f"MODEL DOWN: {exc}", file=sys.stderr)
        return 2
    except InfraExhausted as exc:
        print(f"INFRA EXHAUSTED: {exc}", file=sys.stderr)
        return 3
    except FreezeViolation as exc:
        print(f"FREEZE VIOLATION: {exc}", file=sys.stderr)
        return 4
    except HarnessError as exc:
        print(f"HARNESS ERROR: {exc}", file=sys.stderr)
        return 5
    print(json.dumps(res.__dict__))
    return 0


if __name__ == "__main__":
    sys.exit(main())
