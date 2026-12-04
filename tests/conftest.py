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
