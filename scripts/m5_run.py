"""M5 host driver: runs the evaluation block by block from the frozen eval clone (SPEC §10 M5 freeze).

    # from the clone, with its own .venv:
    python scripts/m5_run.py --tag m5-pilot-1 --schedule evals/m5/pilot_schedule.json --blocks 1 \
        --workers 1 --series m5p --results-root "D:/.../ci-fixer"

Refuses before any run unless:
- this checkout is a clean plain clone whose HEAD carries `--tag` (and `--tag` is `executor-v1` for
  a jobs.v1 schedule);
- the schedule file is committed at the tag;
- the image `cifixer-agent:<tag>` was built at this sha with the agent-v1 core and prompts and the
  recorded B0 prompt;
- the executor's `GET /version` reports this sha, clean and frozen.

Then one OpenShell sandbox runs `evals.harness` for each block. Memory is sampled every 30 s. After
each block the records are rebuilt from the Postgres trace mirror, and the driver stops at the first
block that did not complete (exit codes from the harness).
The checkpoint URL (the sandbox's one secret) goes in with `--env-from` through WSLENV
(`m3b_round.openshell_run`), never on a command line, and is never printed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # m3b_round
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # evals/ (not an installed package)
from m3b_round import DISTRO, openshell, openshell_run, wsl_path  # noqa: E402

from cifixer.config import REPO_ROOT  # noqa: E402
from cifixer.executor.checkout import checkout_identity, require_frozen  # noqa: E402
from evals.freeze import (  # noqa: E402
    FreezeViolation,
    check_executor_version,
    load_m5_record,
    require_eval_image,
)

BLOCK_TIMEOUT_S = 12 * 3600
MEMORY_EVERY_S = 30
HARNESS_EXIT = {2: "model down", 3: "infra exhausted", 4: "freeze violation", 5: "harness error"}
Run = Callable[..., subprocess.CompletedProcess]


class PreflightError(RuntimeError):
    pass


def parse_blocks(spec: str) -> list[int]:
    if "-" in spec:
        a, b = spec.split("-", 1)
        return list(range(int(a), int(b) + 1))
    return [int(x) for x in spec.split(",")]


def preflight(
    clone: Path,
    tag: str,
    schedule: Path,
    version: dict[str, Any],
    run: Run = subprocess.run,
    image_check: Callable[..., None] = require_eval_image,
) -> tuple[str, dict[str, Any]]:
    """(expected sha, freeze record), or PreflightError naming what is wrong."""
    ident = checkout_identity(clone, run=run)
    try:
        require_frozen(ident, tag)
    except RuntimeError as exc:
        raise PreflightError(f"eval clone {clone}: {exc}") from exc
    sched = json.loads(schedule.read_text(encoding="utf-8"))
    if sched["manifest"] == "jobs.v1" and tag != "executor-v1":
        raise PreflightError(f"a jobs.v1 schedule runs only at tag executor-v1, not {tag}")
    rel = schedule.resolve().relative_to(clone.resolve()).as_posix()
    tracked = run(["git", "-C", str(clone), "ls-files", "--error-unmatch", rel],
                  capture_output=True, text=True)  # fmt: skip
    if tracked.returncode != 0:
        raise PreflightError(f"schedule {rel} is not committed at {tag}")
    record = load_m5_record(clone / "evals" / "m5_freeze.json")
    try:
        image_check(f"cifixer-agent:{tag}", record, ident.git_sha, run=run)
    except FreezeViolation as exc:
        raise PreflightError(str(exc)) from exc
    problems = check_executor_version(version, ident.git_sha)
    if problems:
        raise PreflightError("executor: " + "; ".join(problems))
    return ident.git_sha, record


class MemorySampler:
    def __init__(self, path: Path, run: Run = subprocess.run) -> None:
        self.path = path
        self.run = run
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def sample(self) -> dict[str, Any]:
        free = self.run(
            ["wsl", "-d", DISTRO, "--exec", "free", "-m"], capture_output=True, text=True
        )
        stats = self.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                         capture_output=True, text=True)  # fmt: skip
        mem = next((ln.split() for ln in free.stdout.splitlines() if ln.startswith("Mem:")), [])
        return {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "wsl_total_mb": int(mem[1]) if len(mem) > 2 else None,
            "wsl_used_mb": int(mem[2]) if len(mem) > 2 else None,
            "containers": [json.loads(x) for x in stats.stdout.splitlines() if x.strip()],
        }

    def _loop(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while not self._stop.is_set():
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self.sample()) + "\n")
            self._stop.wait(MEMORY_EVERY_S)

    def __enter__(self) -> MemorySampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=60)


def harness_argv(
    name: str, schedule_in_image: str, block: int, workers: int, sha: str, series: str
) -> list[str]:
    return ["sandbox", "exec", "-n", name, "--", "python3.12", "-m", "evals.harness",
            "--schedule", schedule_in_image, "--block", str(block), "--workers", str(workers),
            "--expect-sha", sha, "--series", series, "--trace-dir", "/sandbox/traces",
            "--progress", f"/sandbox/m5/progress_b{block}.jsonl"]  # fmt: skip


def run_blocks(
    blocks: list[int],
    *,
    name: str,
    schedule_in_image: str,
    workers: int,
    sha: str,
    series: str,
    data_dir: Path,
    shell: Callable[..., tuple[int, str]],
    after_block: Callable[[int], None],
    note: Callable[[str], None],
) -> int:
    """Run each block in the sandbox; stop at the first non-zero harness exit. Returns that code."""
    for k in blocks:
        t0 = time.monotonic()
        with MemorySampler(data_dir / f"memory_b{k}.jsonl"):
            rc, out = shell(
                harness_argv(name, schedule_in_image, k, workers, sha, series), BLOCK_TIMEOUT_S
            )
        note(f"block {k}: exit {rc} after {time.monotonic() - t0:.0f} s; tail:\n{out[-2000:]}")
        after_block(k)
        if rc != 0:
            note(f"stopping: block {k} {HARNESS_EXIT.get(rc, 'failed')} (exit {rc})")
            return rc
    return 0


def _openshell_rc(args: list[str], timeout: int) -> tuple[int, str]:
    try:
        return openshell_run(args, timeout)  # `openshell sandbox exec` passes the harness exit code
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT after {timeout} s"


def main() -> int:
    import httpx

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", required=True)
    ap.add_argument("--schedule", type=Path, required=True)
    ap.add_argument("--blocks", required=True, help="e.g. 1, 1-6 or 1,2")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--series", required=True)
    ap.add_argument("--executor-url", default="http://127.0.0.1:8700")
    ap.add_argument("--results-root", type=Path, default=REPO_ROOT,
                    help="where evals/results/<series> and trace archives are written")  # fmt: skip
    args = ap.parse_args()
    clone = REPO_ROOT
    schedule = (
        (clone / args.schedule).resolve() if not args.schedule.is_absolute() else args.schedule
    )
    version = httpx.get(f"{args.executor_url}/version", timeout=10).json()
    try:
        sha, _record = preflight(clone, args.tag, schedule, version)
    except PreflightError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 4
    data_dir = clone / "data" / args.series
    data_dir.mkdir(parents=True, exist_ok=True)
    log = (data_dir / "driver.log").open("a", encoding="utf-8")

    def note(msg: str) -> None:
        log.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {msg}\n")
        log.flush()
        print(msg)

    def after_block(k: int) -> None:
        raw = data_dir / "raw"
        openshell(
            ["sandbox", "download", name, "/sandbox/m5", wsl_path(raw / "progress")],
            300,
            check=False,
        )
        cmd = [sys.executable, "-m", "evals.records", "--series", args.series, "--expect-sha", sha,
               "--schedule", str(schedule), "--host-db", str(clone / "data" / "host.sqlite"),
               "--export", "--archive", "--root", str(args.results_root)]  # fmt: skip
        r = subprocess.run(cmd, cwd=clone, capture_output=True, text=True)
        note(f"records after block {k}: exit {r.returncode}\n{r.stdout[-1500:]}{r.stderr[-1500:]}")

    name = f"m5-{args.tag}"
    note(f"preflight ok: tag {args.tag} sha {sha}; blocks {args.blocks}; workers {args.workers}")
    openshell(["sandbox", "delete", name], 120, check=False)
    openshell(
        ["sandbox", "create", "--name", name, "--from", f"cifixer-agent:{args.tag}",
         "--policy", "deploy/openshell/policy.yaml", "--provider", "nvidia-cifixer",
         "--env-from", "CHECKPOINT_DB_URL",
         "--env", "EXECUTOR_URL=http://host.openshell.internal:8700",
         "--no-credential-warnings", "--detach", "--", "sleep", "infinity"]
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 240
        while (
            "error" in openshell(["sandbox", "exec", "-n", name, "--", "true"], 60, False).lower()
        ):
            if time.monotonic() > deadline:
                raise RuntimeError("sandbox not ready after 240 s")
            time.sleep(5)
        rc = run_blocks(
            parse_blocks(args.blocks), name=name, schedule_in_image=f"/app/{args.schedule.as_posix()}",
            workers=args.workers, sha=sha, series=args.series, data_dir=data_dir,
            shell=_openshell_rc, after_block=after_block, note=note,
        )  # fmt: skip
    finally:
        openshell(["sandbox", "delete", name], 120, check=False)
        note("sandbox deleted")
    return rc


if __name__ == "__main__":
    sys.exit(main())
