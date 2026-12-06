"""M3b tuning round: FULL on all 10 dev.v1 jobs, one after another, in one OpenShell sandbox.

    python scripts/m3b_round.py 1        # traces -> evals/traces/m3b/r1/, log -> data/m3b/r1.log
    python scripts/m3b_round.py --series m3c 1   # M3c: evals/traces/m3c/r1/, data/m3c/r1.log

Needs the executor on the host (`python -m cifixer.executor.app`), the compose Postgres, the
`nvidia-cifixer` provider, and `cifixer-agent:dev` built at the current commit (README §8). Jobs run
sequentially so the one 6/min bucket in the sandbox's runner process is the whole NIM load. Only
dev.v1 jobs: the runner refuses anything else. The checkpoint URL (the sandbox's one secret) goes
in with `--env-from` through WSLENV, never on a command line, and is never printed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from cifixer.agent.runner import DEV_MANIFEST
from cifixer.config import REPO_ROOT, load_settings

DISTRO = os.getenv("CIFIXER_WSL_DISTRO", "Ubuntu-24.04")
JOB_TIMEOUT_S = 3600


def wsl_path(p: Path) -> str:
    s = str(p).replace("\\", "/")
    return f"/mnt/{s[0].lower()}{s[2:]}" if re.match(r"^[A-Za-z]:", s) else s


def openshell_run(args: list[str], timeout: int = 300) -> tuple[int, str]:
    """(exit code, stdout + stderr) of one openshell command in WSL (M5 reads the exit code)."""
    env = dict(os.environ)
    env["CHECKPOINT_DB_URL"] = load_settings().checkpoint_db_url
    env["WSLENV"] = "CHECKPOINT_DB_URL/u" + (":" + env["WSLENV"] if env.get("WSLENV") else "")
    argv = ["wsl", "-d", DISTRO, "--cd", wsl_path(REPO_ROOT), "--exec", "openshell", *args]
    proc = subprocess.run(argv, capture_output=True, timeout=timeout, cwd=REPO_ROOT, env=env)
    return proc.returncode, proc.stdout.decode("utf-8", "replace") + proc.stderr.decode(
        "utf-8", "replace"
    )


def openshell(args: list[str], timeout: int = 300, check: bool = True) -> str:
    rc, out = openshell_run(args, timeout)
    if check and rc != 0:
        raise RuntimeError(f"openshell {' '.join(args[:3])} failed ({rc}): {out[-2000:]}")
    return out


def evaluation_order() -> list[str]:
    import json

    return json.loads(DEV_MANIFEST.read_text(encoding="utf-8"))["evaluation_order"]


def round_paths(series: str, n: int) -> tuple[Path, Path, Path]:
    """(trace dir, raw download dir, log file) for round `n` of `series`."""
    return (
        REPO_ROOT / "evals" / "traces" / series / f"r{n}",
        REPO_ROOT / "data" / series / f"r{n}_raw",
        REPO_ROOT / "data" / series / f"r{n}.log",
    )


def parse_args(argv: list[str]) -> tuple[str, int, list[str]]:
    """`[--series NAME] N [job ...]` -> (series, round, jobs); series defaults to m3b."""
    series = "m3b"
    if argv[:1] == ["--series"]:
        series, argv = argv[1], argv[2:]
    if not re.fullmatch(r"[a-z0-9]+", series):
        raise SystemExit(f"bad series name: {series!r}")
    return series, int(argv[0]), argv[1:]


def main() -> None:
    series, n, jobs = parse_args(sys.argv[1:])
    jobs = jobs or evaluation_order()
    out_dir, raw, log_path = round_paths(series, n)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw.mkdir(parents=True, exist_ok=True)
    name = f"{series}-r{n}"
    with log_path.open("a", encoding="utf-8") as log:

        def note(msg: str) -> None:
            log.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {msg}\n")
            log.flush()

        openshell(["sandbox", "delete", name], 120, check=False)
        openshell(
            ["sandbox", "create", "--name", name, "--from", "cifixer-agent:dev",
             "--policy", "deploy/openshell/policy.yaml", "--provider", "nvidia-cifixer",
             "--env-from", "CHECKPOINT_DB_URL",
             "--env", "EXECUTOR_URL=http://host.openshell.internal:8700",
             "--no-credential-warnings", "--detach", "--", "sleep", "infinity"]
        )  # fmt: skip
        try:
            deadline = time.monotonic() + 240
            while (
                "error"
                in openshell(["sandbox", "exec", "-n", name, "--", "true"], 60, False).lower()
            ):
                if time.monotonic() > deadline:
                    raise RuntimeError("sandbox not ready after 240 s")
                time.sleep(5)
            note(f"sandbox {name} ready; jobs: {jobs}")
            for job in jobs:
                t0 = time.monotonic()
                try:
                    out = openshell(
                        ["sandbox", "exec", "-n", name, "--", "python3.12", "-m",
                         "cifixer.agent.runner", "--job", job, "--condition", "FULL",
                         "--trace-dir", "/sandbox/traces"],
                        timeout=JOB_TIMEOUT_S, check=False,
                    )  # fmt: skip
                except subprocess.TimeoutExpired:
                    out = f"TIMEOUT after {JOB_TIMEOUT_S} s"
                note(f"{job} done in {time.monotonic() - t0:.0f} s; runner tail:\n{out[-1500:]}")
                openshell(["sandbox", "download", name, "/sandbox/traces", wsl_path(raw)], 120)
        finally:
            openshell(["sandbox", "delete", name], 120, check=False)
            note("sandbox deleted")
    for p in raw.rglob("*.jsonl"):
        shutil.copy2(p, out_dir / p.name)
    print(f"{len(list(out_dir.glob('*.jsonl')))} traces in {out_dir}")


if __name__ == "__main__":
    main()
