"""Shared fixtures. Docker tests skip with a reason when Docker or the job image is missing."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from cifixer.schemas import Job
from cifixer.store.db import HostDB

REPO = Path(__file__).resolve().parents[1]
JOBS_V1 = REPO / "benchmark" / "manifest" / "jobs.v1.json"
FIXTURE_JOB_ID = "bugsinpy:black-10"

# Fixture trees (e.g. patch-checker before/ dirs) contain test_*.py files that are data, not tests.
collect_ignore_glob = ["fixtures/*"]


def _load_job(job_id: str) -> Job:
    manifest = json.loads(JOBS_V1.read_text(encoding="utf-8"))
    return Job.model_validate(next(j for j in manifest["jobs"] if j["job_id"] == job_id))


@pytest.fixture
def job() -> Job:
    return _load_job(FIXTURE_JOB_ID)


@pytest.fixture
def host_db(tmp_path: Path) -> HostDB:
    return HostDB(tmp_path / "host.sqlite")


def _docker_image_present(tag: str) -> str | None:
    if shutil.which("docker") is None:
        return "docker CLI not found"
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return "docker did not answer within 30 s"
    if proc.returncode != 0:
        return f"image {tag} not present or Docker not running: {proc.stderr.strip()[:200]}"
    return None


@pytest.fixture
def docker_job(job: Job) -> Job:
    reason = _docker_image_present(job.image_tag)
    if reason:
        pytest.skip(reason)
    return job


@pytest.fixture
def make_session(docker_job: Job, host_db: HostDB):  # noqa: ANN201 - factory fixture
    """Factory: make_session(mode="enforce", job=None) -> ShellSession on a fresh G3 container."""
    from cifixer.executor.container import launch_job_container, remove_job_container
    from cifixer.executor.shell import ShellSession

    made = []

    def _make(mode: str = "enforce", job: Job | None = None) -> ShellSession:
        j = job or docker_job
        c = launch_job_container(j, f"t{len(made)}", host_db, run_id="run-t")
        made.append(c)
        return ShellSession(c, j, host_db, "run-t", mode)  # type: ignore[arg-type]

    yield _make
    for c in made:
        remove_job_container(c)


def unified(path: str, before: str, after: str) -> str:
    """Plain unified diff (no `diff --git` header), the way an LLM usually writes one."""
    import difflib

    old = "/dev/null" if before == "" else f"a/{path}"
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), old, f"b/{path}"
    )
    return "".join(lines)


@pytest.fixture
def pg_url() -> str:
    import psycopg

    from cifixer.config import load_settings
    from cifixer.store.checkpointer import host_side_url

    url = host_side_url(load_settings().checkpoint_db_url)
    if not url:
        pytest.skip("CHECKPOINT_DB_URL not set")
    try:
        psycopg.connect(url, connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"checkpoint Postgres not reachable: {type(exc).__name__}")
    return url
