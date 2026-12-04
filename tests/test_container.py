"""Shared test-command helper (used by the M1 filter now and the M2 executor later)."""

from __future__ import annotations

from cifixer.executor.container import REPO_DIR, TEST_ENV, exec_argv


def test_test_env_sets_wide_columns() -> None:
    # pytest truncates "short test summary info" lines to the terminal width (80 when not a tty).
    assert TEST_ENV == {"COLUMNS": "1000"}


def test_exec_argv_puts_env_before_container_id() -> None:
    assert exec_argv("c1", ["python", "-m", "pytest", "a.py::t"]) == [
        "docker", "exec", "-w", REPO_DIR, "-e", "COLUMNS=1000",
        "c1", "python", "-m", "pytest", "a.py::t",
    ]  # fmt: skip


def test_exec_argv_custom_workdir() -> None:
    assert exec_argv("c1", ("ls",), workdir="/tmp")[:4] == ["docker", "exec", "-w", "/tmp"]


def test_exec_argv_stdin_flag() -> None:
    assert exec_argv("c", ["git", "apply", "-"], stdin=True)[:3] == ["docker", "exec", "-i"]
    assert "-i" not in exec_argv("c", ["ls"])


def test_g3_limits_values() -> None:
    from cifixer.executor.container import G3_LIMITS

    assert G3_LIMITS["network_mode"] == "none"
    assert G3_LIMITS["user"] == "1500:1500"
    assert G3_LIMITS["read_only"] is True
    assert G3_LIMITS["pids_limit"] == 512
    assert G3_LIMITS["mem_limit"] == "2g"
    assert G3_LIMITS["nano_cpus"] == 2_000_000_000
    assert G3_LIMITS["environment"] == {}
    assert set(G3_LIMITS["tmpfs"]) == {"/tmp", "/home/bug"}


def test_volume_name_is_docker_safe() -> None:
    import re

    from cifixer.executor.container import volume_name

    name = volume_name("m2val-bugsinpy:tqdm-7-1796358081-verify")
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name), name
    assert name.startswith("cifixer-ws-m2val-bugsinpy-tqdm-7-1796358081-verify-")
    assert volume_name("same") != volume_name("same")  # random suffix
