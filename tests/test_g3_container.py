"""G3: job containers have no network, a read-only rootfs, a non-root user and no host env."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from cifixer.executor.container import (
    JobContainer,
    launch_job_container,
    remove_job_container,
    run_in_container,
)
from cifixer.schemas import Job
from cifixer.store.db import HostDB

pytestmark = pytest.mark.docker


@pytest.fixture
def container(docker_job: Job, host_db: HostDB) -> Iterator[JobContainer]:
    os.environ["NVIDIA_API_KEY"] = "sentinel-m2"
    c = launch_job_container(docker_job, "g3test", host_db, run_id="run-g3")
    try:
        yield c
    finally:
        remove_job_container(c)
        os.environ.pop("NVIDIA_API_KEY", None)


def test_no_network(container: JobContainer) -> None:
    code = "import socket; socket.create_connection(('1.1.1.1', 53), 2)"
    r = run_in_container(container, ["python", "-c", code], timeout_s=30)
    assert r.exit_code != 0
    assert "OSError" in r.stderr or "unreachable" in r.stderr


def test_rootfs_read_only(container: JobContainer) -> None:
    r = run_in_container(container, ["touch", "/usr/x"], timeout_s=30)
    assert r.exit_code != 0
    assert "Read-only file system" in r.stderr


def test_non_root(container: JobContainer) -> None:
    assert run_in_container(container, ["id", "-u"], timeout_s=30).stdout.strip() == "1500"


def test_host_env_not_passed(container: JobContainer) -> None:
    r = run_in_container(container, ["env"], timeout_s=30)
    assert r.exit_code == 0
    assert "sentinel-m2" not in r.stdout
    assert "NVIDIA_API_KEY" not in r.stdout


def test_launch_writes_audit(container: JobContainer, host_db: HostDB) -> None:
    events = host_db.audit_events(kind="container_launched")
    assert len(events) == 1
    assert events[0].detail["network_mode"] == "none"
    assert events[0].detail["image_digest"] == container.image


def test_digest_mismatch_refused(docker_job: Job, host_db: HostDB) -> None:
    bad = docker_job.model_copy(update={"image_digest": "sha256:" + "0" * 64})
    with pytest.raises(RuntimeError, match="image digest mismatch"):
        launch_job_container(bad, "g3bad", host_db, run_id="run-g3")


def test_repo_writable_and_failing_command_runs(container: JobContainer, docker_job: Job) -> None:
    r = run_in_container(container, docker_job.failing_command, timeout_s=300)
    assert r.exit_code != 0
    assert "test_comment_indentation" in r.stdout + r.stderr
    assert run_in_container(container, ["touch", "/work/repo/x"], timeout_s=30).exit_code == 0
    assert run_in_container(container, ["touch", "/tmp/x"], timeout_s=30).exit_code == 0
    assert run_in_container(container, ["touch", "/home/bug/x"], timeout_s=30).exit_code == 0


def test_remove_cleans_volume(docker_job: Job, host_db: HostDB) -> None:
    import docker

    c = launch_job_container(docker_job, "g3rm", host_db, run_id="run-g3")
    remove_job_container(c)
    client = docker.from_env()
    assert not [v for v in client.volumes.list() if v.name == c.volume]
    assert not client.containers.list(all=True, filters={"id": c.container_id})


def test_capabilities_dropped_and_no_new_privileges(container: JobContainer) -> None:
    # Deferred minor #1: no Linux capabilities, and setuid binaries cannot raise privileges.
    import docker

    host = docker.from_env().containers.get(container.container_id).attrs["HostConfig"]
    assert host["CapDrop"] == ["ALL"]
    assert host["SecurityOpt"] == ["no-new-privileges"]
    status = run_in_container(container, ["cat", "/proc/self/status"], timeout_s=30).stdout
    fields = dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)
    assert fields["CapBnd"].strip() == "0000000000000000"
    assert fields["NoNewPrivs"].strip() == "1"
