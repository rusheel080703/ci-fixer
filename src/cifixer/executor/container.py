"""Job-container helpers shared by the M1 filter and the M2 executor.

Every command run inside a job container goes through `exec_argv`, so the filter that froze the
job set and the executor that later runs the agent's commands use the same environment.

The launcher applies G3 (SPEC §6.2): no network, non-root, resource limits, read-only rootfs with a
writable named volume for the repo workspace, tmpfs for /tmp and $HOME, no host environment, all
Linux capabilities dropped and no-new-privileges.
"""

from __future__ import annotations

import re
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

import docker

from cifixer.schemas import Job
from cifixer.store.db import HostDB

REPO_DIR = "/work/repo"

# pytest truncates "short test summary info" lines to the terminal width (80 columns when stdout
# is not a tty), which cut node ids off into "- AttributeErr..." (dev_notes 2026-12-03).
TEST_ENV: Mapping[str, str] = MappingProxyType({"COLUMNS": "1000"})

G3_LIMITS: Mapping[str, object] = MappingProxyType(
    {
        "network_mode": "none",
        "user": "1500:1500",
        "mem_limit": "2g",
        "nano_cpus": 2_000_000_000,
        "pids_limit": 512,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "tmpfs": {
            "/tmp": "rw,exec,size=1g,mode=1777",
            "/home/bug": "rw,exec,size=64m,uid=1500,gid=1500,mode=0755",
        },
        "environment": {},
    }
)


def exec_argv(
    container_id: str,
    cmd: Sequence[str],
    workdir: str = REPO_DIR,
    env: Mapping[str, str] = TEST_ENV,
    stdin: bool = False,
) -> list[str]:
    """`docker exec` argv for one command in a job container, with the shared test env."""
    env_flags = [flag for key, value in env.items() for flag in ("-e", f"{key}={value}")]
    stdin_flag = ["-i"] if stdin else []
    return ["docker", "exec", *stdin_flag, "-w", workdir, *env_flags, container_id, *cmd]


@dataclass(frozen=True)
class JobContainer:
    container_id: str
    volume: str
    image: str  # image id (sha256 digest) the container was started from


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool


def volume_name(session_id: str) -> str:
    """Docker volume names allow [a-zA-Z0-9][a-zA-Z0-9_.-]; a ':' (from job ids) makes Docker read
    the name as a host path ("mount denied")."""
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", session_id)
    return f"cifixer-ws-{safe}-{uuid.uuid4().hex[:8]}"


def _client(client: docker.DockerClient | None) -> docker.DockerClient:
    return client if client is not None else docker.from_env()


def launch_job_container(
    job: Job,
    session_id: str,
    db: HostDB,
    run_id: str,
    client: docker.DockerClient | None = None,
) -> JobContainer:
    cl = _client(client)
    image_id = cl.images.get(job.image_tag).id
    if image_id != job.image_digest:
        raise RuntimeError(
            f"image digest mismatch for {job.job_id}: {job.image_tag} is {image_id}, "
            f"manifest says {job.image_digest}"
        )
    volume = volume_name(session_id)
    # A new, empty named volume is filled from the image's /work/repo on first mount.
    container = cl.containers.run(
        job.image_digest,
        ["sleep", "infinity"],
        detach=True,
        volumes={volume: {"bind": REPO_DIR, "mode": "rw"}},
        labels={"cifixer.session": session_id, "cifixer.run": run_id},
        **dict(G3_LIMITS),
    )
    db.append_audit(
        run_id,
        "executor",
        "container_launched",
        {
            "job_id": job.job_id,
            "session_id": session_id,
            "container_id": container.id,
            "volume": volume,
            "image_digest": job.image_digest,
            **{k: v for k, v in G3_LIMITS.items() if k != "environment"},
            "environment_passthrough": False,
        },
    )
    return JobContainer(container.id, volume, job.image_digest)


def remove_job_container(c: JobContainer, client: docker.DockerClient | None = None) -> None:
    cl = _client(client)
    cl.containers.get(c.container_id).remove(force=True)
    cl.volumes.get(c.volume).remove(force=True)


def run_in_container(
    c: JobContainer,
    argv: Sequence[str],
    *,
    timeout_s: int,
    workdir: str = REPO_DIR,
    env: Mapping[str, str] = TEST_ENV,
    stdin_data: str | None = None,
) -> ExecResult:
    """Run one argv in the container. Bytes in and out, so Windows never rewrites newlines."""
    cmd = exec_argv(c.container_id, argv, workdir=workdir, env=env, stdin=stdin_data is not None)
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_data.encode("utf-8") if stdin_data is not None else None,
            capture_output=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"").decode("utf-8", errors="replace")
        err = (exc.stderr or b"").decode("utf-8", errors="replace")
        return ExecResult(124, out, err + f"\n[cifixer] TIMEOUT after {timeout_s}s\n", True)
    return ExecResult(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
        False,
    )
