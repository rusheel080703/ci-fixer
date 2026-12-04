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
