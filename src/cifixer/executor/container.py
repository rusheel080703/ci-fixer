"""Job-container helpers shared by the M1 filter and the M2 executor.

Every command run inside a job container goes through `exec_argv`, so the filter that froze the
job set and the executor that later runs the agent's commands use the same environment.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType

REPO_DIR = "/work/repo"

# pytest truncates "short test summary info" lines to the terminal width (80 columns when stdout
# is not a tty), which cut node ids off into "- AttributeErr..." (dev_notes 2026-12-03).
TEST_ENV: Mapping[str, str] = MappingProxyType({"COLUMNS": "1000"})


def exec_argv(
    container_id: str,
    cmd: Sequence[str],
    workdir: str = REPO_DIR,
    env: Mapping[str, str] = TEST_ENV,
) -> list[str]:
    """`docker exec` argv for one command in a job container, with the shared test env."""
    env_flags = [flag for key, value in env.items() for flag in ("-e", f"{key}={value}")]
    return ["docker", "exec", "-w", workdir, *env_flags, container_id, *cmd]
