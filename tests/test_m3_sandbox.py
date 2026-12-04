"""M3 (live): the agent runner works inside the OpenShell sandbox (SPEC §3, §12 M3).

Runs only with CIFIXER_OPENSHELL=1, with the executor running on the host
(`python -m cifixer.executor.app`), the compose Postgres up, and the `nvidia-cifixer` provider
created. Builds nothing: `cifixer-agent:dev` must be built from deploy/openshell/Dockerfile.agent.
The checkpoint URL (it holds the sandbox's one secret, the Postgres role password) is passed with
`--env-from` through WSLENV, never on a command line.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from cifixer.agent.trace import read_trace
from cifixer.config import load_settings
from tests.conftest import REPO
from tests.test_g1_egress import DISTRO, _wsl_path

pytestmark = [
    pytest.mark.openshell,
    pytest.mark.skipif(os.getenv("CIFIXER_OPENSHELL") != "1", reason="set CIFIXER_OPENSHELL=1"),
]

JOB = os.getenv("CIFIXER_M3_JOB", "bugsinpy:black-17")
OUT_DIR = REPO / "data" / "m3" / "sandbox_test"
EVIDENCE = REPO / "docs" / "evidence" / "m3_sandbox_run.log"
KEY_PROBE = (
    "import os; k = os.environ.get('NVIDIA_API_KEY', ''); "
    "print('KEY', 'placeholder' if k.startswith('openshell:resolve') else ('empty' if not k else 'REAL'))"
)


def openshell(args: list[str], timeout: int = 300, check: bool = True) -> str:
    env = dict(os.environ)
    env["CHECKPOINT_DB_URL"] = load_settings().checkpoint_db_url
    env["WSLENV"] = "CHECKPOINT_DB_URL/u" + (":" + env["WSLENV"] if env.get("WSLENV") else "")
    argv = ["wsl", "-d", DISTRO, "--cd", _wsl_path(REPO), "--exec", "openshell", *args]
    proc = subprocess.run(argv, capture_output=True, timeout=timeout, cwd=REPO, env=env)
    out = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise AssertionError(
            f"openshell {' '.join(args[:3])} failed ({proc.returncode}): {out[-2000:]}"
        )
    return out


def run_in_sandbox(job: str, trace_dir: Path, condition: str = "FULL") -> tuple[str, Path]:
    """Create a sandbox, run the runner on one job, download its traces. Returns (log, trace)."""
    name = f"m3-{uuid.uuid4().hex[:6]}"
    openshell(
        ["sandbox", "create", "--name", name, "--from", "cifixer-agent:dev",
         "--policy", "deploy/openshell/policy.yaml", "--provider", "nvidia-cifixer",
         "--env-from", "CHECKPOINT_DB_URL",
         "--env", "EXECUTOR_URL=http://host.openshell.internal:8700",
         "--no-credential-warnings", "--detach", "--", "sleep", "infinity"]
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 240
        while True:
            ready = openshell(["sandbox", "exec", "-n", name, "--", "true"], 60, check=False)
            if "error" not in ready.lower() or time.monotonic() > deadline:
                break
            time.sleep(5)
        key = openshell(["sandbox", "exec", "-n", name, "--", "python3.12", "-c", KEY_PROBE], 60)
        out = openshell(
            ["sandbox", "exec", "-n", name, "--", "python3.12", "-m", "cifixer.agent.runner",
             "--job", job, "--condition", condition, "--trace-dir", "/sandbox/traces"],
            timeout=3600, check=False,
        )  # fmt: skip
        trace_dir.mkdir(parents=True, exist_ok=True)
        openshell(["sandbox", "download", name, "/sandbox/traces", _wsl_path(trace_dir)], 120)
        time.sleep(3)
        log = openshell(["logs", name, "--source", "sandbox"], 60)
    finally:
        openshell(["sandbox", "delete", name], 120, check=False)
    traces = sorted(trace_dir.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    assert traces, f"no trace downloaded; runner output:\n{out[-3000:]}"
    return (
        f"# sandbox {name}\n# {key.strip()}\n# runner output tail:\n{out[-2000:]}\n{log}",
        traces[-1],
    )


def test_runner_in_sandbox() -> None:
    log, trace = run_in_sandbox(JOB, OUT_DIR / uuid.uuid4().hex[:6])
    assert "KEY placeholder" in log, log[:500]
    events = read_trace(trace)
    assert events[0].type == "run_start" and events[0].job_id == JOB
    assert [e.type for e in events].count("run_end") == 1
    calls = [e for e in events if e.type == "llm_call"]
    assert calls and all(e.tokens_in > 0 for e in calls)
    keep = [
        line for line in log.splitlines()
        if line.startswith("#") or re.search(r"(ALLOWED|DENIED).*(8700|5432|integrate\.api\.nvidia\.com)", line)
    ]  # fmt: skip
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text("\n".join(keep[:60]) + "\n", encoding="utf-8")
    assert any("integrate.api.nvidia.com" in line and "ALLOWED" in line for line in keep), keep
    assert any("8700" in line and "ALLOWED" in line for line in keep), keep
    assert any("5432" in line and "ALLOWED" in line for line in keep), keep
    assert json.loads(trace.read_text(encoding="utf-8").splitlines()[-1])["type"] == "run_end"
