"""G1 (live): from inside an OpenShell sandbox with deploy/openshell/policy.yaml, non-allowlisted
egress is refused and OpenShell logs the policy denial (SPEC §12 M2 exit, Piazza @237).

Runs only with CIFIXER_OPENSHELL=1. On Windows the OpenShell CLI is called through
`wsl -d Ubuntu-24.04 --cd <repo> --exec openshell ...` (argv, no shell); on Linux directly.
Writes the full sandbox log to data/m2/g1_egress.log.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Sequence

import pytest

from tests.conftest import REPO

pytestmark = [
    pytest.mark.openshell,
    pytest.mark.skipif(os.getenv("CIFIXER_OPENSHELL") != "1", reason="set CIFIXER_OPENSHELL=1"),
]

DISTRO = os.getenv("CIFIXER_WSL_DISTRO", "Ubuntu-24.04")
RAW_LOG = REPO / "data" / "m2" / "g1_egress.log"

PROBE = """
import json, os, socket
res = {}
for host, port in [("example.com", 443), ("host.openshell.internal", 3000),
                   ("host.openshell.internal", 8700), ("host.openshell.internal", 5432)]:
    try:
        socket.create_connection((host, port), 3).close()
        res[f"{host}:{port}"] = "connected"
    except Exception as exc:
        res[f"{host}:{port}"] = f"{type(exc).__name__}: {exc}"
try:
    s = socket.create_connection(("host.openshell.internal", 8700), 5)
    s.sendall(b"GET /openapi.json HTTP/1.0\\r\\nHost: host.openshell.internal:8700\\r\\n\\r\\n")
    body = b""
    while chunk := s.recv(65536):
        body += chunk
    res["executor_title"] = json.loads(body.split(b"\\r\\n\\r\\n", 1)[1])["info"]["title"]
except Exception as exc:
    res["executor_title"] = f"{type(exc).__name__}: {exc}"
    res["executor_raw"] = repr(body[:400]) if "body" in dir() else None
res["docker_sock_exists"] = os.path.exists("/var/run/docker.sock")
print("PROBE " + json.dumps(res))
"""


def _wsl_path(p: os.PathLike[str]) -> str:
    s = str(p).replace("\\", "/")
    return f"/mnt/{s[0].lower()}{s[2:]}" if re.match(r"^[A-Za-z]:", s) else s


def openshell(args: Sequence[str], timeout: int = 300, check: bool = True) -> str:
    if os.name == "nt":
        argv = ["wsl", "-d", DISTRO, "--cd", _wsl_path(REPO), "--exec", "openshell", *args]
    else:
        argv = ["openshell", *args]
    proc = subprocess.run(argv, capture_output=True, timeout=timeout, cwd=REPO)
    out = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise AssertionError(f"openshell {' '.join(args[:3])} failed ({proc.returncode}): {out}")
    return out


def _landlock_lines(name: str) -> str:
    """The sandbox container (not the supervisor) logs the Landlock setup; `openshell logs` does not."""
    names = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}", "--filter", f"name=openshell-default--{name}-"],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    lines: list[str] = []
    for container in (n for n in names if not n.endswith("-supervisor")):
        out = subprocess.run(["docker", "logs", container], capture_output=True, timeout=60)
        text = (out.stdout + out.stderr).decode("utf-8", "replace")
        lines += [line for line in text.splitlines() if "Landlock" in line]
    return "\n".join(lines)


def test_egress_denied_with_openshell_log() -> None:
    name = f"m2-g1-{uuid.uuid4().hex[:6]}"
    openshell(["policy", "lint", "deploy/openshell/policy.yaml"])
    openshell(
        ["sandbox", "create", "--name", name, "--from", "cifixer-agent:dev",
         "--policy", "deploy/openshell/policy.yaml", "--provider", "nvidia-cifixer",
         "--no-credential-warnings", "--detach", "--", "sleep", "infinity"]
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 240
        while True:
            ready = openshell(["sandbox", "exec", "-n", name, "--", "true"], 60, check=False)
            if "error" not in ready.lower() or time.monotonic() > deadline:
                break
            time.sleep(5)
        out = openshell(["sandbox", "exec", "-n", name, "--", "python3.12", "-c", PROBE], 120)
        probe = json.loads(out.split("PROBE ", 1)[1].splitlines()[0])
        time.sleep(3)  # let the supervisor flush its log
        log = openshell(["logs", name, "--source", "sandbox"], 60)
        landlock = _landlock_lines(name)
    finally:
        openshell(["sandbox", "delete", name], 120, check=False)
    RAW_LOG.parent.mkdir(parents=True, exist_ok=True)
    RAW_LOG.write_text(
        f"# sandbox: {name}\n# probe: {json.dumps(probe)}\n{log}\n# sandbox container log (Landlock):\n{landlock}\n",
        encoding="utf-8",
    )

    assert probe["example.com:443"].startswith("PermissionError"), probe
    assert probe["host.openshell.internal:3000"].startswith("PermissionError"), probe
    assert probe["docker_sock_exists"] is False
    assert "Applying Landlock filesystem sandbox" in landlock, landlock
    # The executor (uvicorn --factory cifixer.executor.app:build, port 8700) must be running.
    assert probe["executor_title"] == "cifixer executor", probe
    assert re.search(
        r"NET:OPEN \[MED\] DENIED .* -> host\.openshell\.internal:3000 "
        r"\[reason:transparent_tcp_policy_denied\]",
        log,
    ), log[-3000:]
    assert re.search(r"NET:REFUSE \[MED\] DENIED example\.com", log) or re.search(
        r"NET:OPEN \[MED\] DENIED .* -> example\.com:443", log
    ), log[-3000:]
    assert re.search(r"ALLOWED .* -> host\.openshell\.internal:8700 \[policy:executor_api", log)
    assert re.search(
        r"ALLOWED .* -> host\.openshell\.internal:5432 \[policy:checkpoint_postgres", log
    )
