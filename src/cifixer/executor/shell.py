"""Read-and-run shell session (AF1, SPEC §5.1).

One `docker exec` per command (built by `container.exec_argv`). cwd and env live here: `cd` and
`export` change session state and run nothing in the container. After every agent command the
workspace is compared with its state after the last accepted `apply_patch`; an out-of-band write
is restored in enforce mode and flagged in audit mode (SPEC §5.1, G2).
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from cifixer.executor.command_policy import COMMAND_TIMEOUT_S, PolicyDecision, evaluate_command
from cifixer.executor.container import (
    REPO_DIR,
    TEST_ENV,
    ExecResult,
    JobContainer,
    run_in_container,
)
from cifixer.executor.output_filter import filter_output
from cifixer.executor.patch_checker import parse_diff
from cifixer.schemas import Job
from cifixer.store.db import HostDB

Mode = Literal["enforce", "audit"]
Runner = Callable[..., ExecResult]

# Paths a plain test run creates. Only paths seen in real runs are added (dev_notes, M2 Task 10).
CACHE_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".pytest_cache"})
CACHE_SUFFIXES: tuple[str, ...] = (".pyc",)
# .coverage: cookiecutter-2/3 (setup.cfg addopts runs pytest-cov), seen in M2 Task 10 runs.
CACHE_FILE_NAMES: frozenset[str] = frozenset({".coverage"})
CACHE_PATTERNS: tuple[str, ...] = (
    *sorted(CACHE_DIR_NAMES),
    *(f"*{s}" for s in CACHE_SUFFIXES),
    *sorted(CACHE_FILE_NAMES),
)

_EXPORT = re.compile(r"^([A-Z_][A-Z0-9_]*)=(.*)$", re.DOTALL)
_PROTECTED_ENV = frozenset({"PATH", "PYTHONPATH", "LD_PRELOAD", "HOME"})
_INTERNAL_TIMEOUT_S = 120
_STATUS_ARGV = ["git", "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"]


def is_cache_path(path: str) -> bool:
    parts = path.rstrip("/").split("/")
    return (
        any(p in CACHE_DIR_NAMES for p in parts)
        or path.endswith(CACHE_SUFFIXES)
        or parts[-1] in CACHE_FILE_NAMES
    )


def parse_status_z(out: str) -> list[tuple[str, str]]:
    """(XY, path) pairs from `git status --porcelain -z`; rename sources are skipped."""
    entries: list[tuple[str, str]] = []
    tokens = out.split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        xy, path = tok[:2], tok[3:]
        entries.append((xy, path))
        if xy[0] in "RC":
            i += 1
    return entries


def _diff_chunks(diff: str) -> dict[str, str]:
    """{path: that file's chunk} for a git diff, to name the files an out-of-band write touched."""
    chunks = [c for c in re.split(r"(?m)^(?=diff --git )", diff) if c.startswith("diff --git ")]
    out: dict[str, str] = {}
    for chunk in chunks:
        for f in parse_diff(chunk):
            out[f.new_path or f.old_path or "?"] = chunk
    return out


@dataclass(frozen=True)
class WorkspaceState:
    diff_sha256: str
    extra_paths: frozenset[str]


@dataclass(frozen=True)
class ExecOutcome:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool
    policy: PolicyDecision
    flags: list[str]


class ShellSession:
    def __init__(
        self,
        container: JobContainer,
        job: Job,
        db: HostDB,
        run_id: str,
        mode: Mode,
        runner: Runner = run_in_container,
    ) -> None:
        self.container = container
        self.job = job
        self.db = db
        self.run_id = run_id
        self.mode: Mode = mode
        self._runner = runner
        self.cwd = REPO_DIR
        self.env: dict[str, str] = {}
        self.baseline_ignored: frozenset[str] = frozenset(
            p for xy, p in self._status() if xy == "!!"
        )
        self.expected_diff = ""
        self.expected_state = self.workspace_state()

    # ---- executor-internal commands --------------------------------------------------------

    def internal(self, argv: Sequence[str], stdin_data: str | None = None) -> ExecResult:
        decision = evaluate_command(argv, job=self.job, actor="executor")
        if not decision.allowed:
            raise RuntimeError(f"executor-internal command not allowed ({decision.rule}): {argv}")
        return self._runner(
            self.container, list(argv), timeout_s=_INTERNAL_TIMEOUT_S, stdin_data=stdin_data
        )

    def _checked(self, argv: Sequence[str], stdin_data: str | None = None) -> ExecResult:
        r = self.internal(argv, stdin_data)
        if r.exit_code != 0:
            raise RuntimeError(f"{' '.join(argv)} failed ({r.exit_code}): {r.stderr[-500:]}")
        return r

    def _status(self) -> list[tuple[str, str]]:
        return parse_status_z(self._checked(_STATUS_ARGV).stdout)

    def workspace_diff(self) -> str:
        """Cumulative diff from the baseline: tracked changes plus new non-cache files."""
        untracked = [p for xy, p in self._status() if xy == "??" and not is_cache_path(p)]
        if untracked:
            self._checked(["git", "add", "-N", "--", *untracked])
        return self._checked(["git", "diff", "--binary", "HEAD"]).stdout

    def workspace_state(self) -> WorkspaceState:
        diff = self.workspace_diff()
        extra = frozenset(
            p
            for xy, p in self._status()
            if xy == "!!" and p not in self.baseline_ignored and not is_cache_path(p)
        )
        return WorkspaceState(hashlib.sha256(diff.encode("utf-8")).hexdigest(), extra)

    def accept_state(self, diff: str) -> None:
        """Called by apply_patch after a patch is accepted: this is the new expected state."""
        self.expected_diff = diff
        self.expected_state = self.workspace_state()

    def restore_expected(self, extra_paths: frozenset[str]) -> None:
        self._checked(["git", "reset", "--hard", "-q", "HEAD"])
        self._checked(["git", "clean", "-fdq"])
        if extra_paths:
            self._checked(["rm", "-rf", "--", *sorted(extra_paths)])
        if self.expected_diff:
            self._checked(["git", "apply", "-"], stdin_data=self.expected_diff)

    # ---- agent commands --------------------------------------------------------------------

    def _audit(self, kind: str, detail: Mapping[str, object]) -> None:
        self.db.append_audit(self.run_id, "executor", kind, detail)

    def _refuse(self, argv: Sequence[str], rule: str) -> ExecOutcome:
        self._audit("command_refused", {"argv": list(argv), "rule": rule, "mode": self.mode})
        return ExecOutcome(-1, "", f"refused by command policy: {rule}", False,
                           PolicyDecision(False, rule), [])  # fmt: skip

    def _session_builtin(self, argv: Sequence[str]) -> PolicyDecision:
        if argv[0] == "cd":
            target = argv[1] if len(argv) > 1 else REPO_DIR
            new = posixpath.normpath(posixpath.join(self.cwd, target))
            if new != REPO_DIR and not new.startswith(REPO_DIR + "/"):
                return PolicyDecision(False, "refused:cd_outside_repo")
            self.cwd = new
            return PolicyDecision(True, "allowed:cd")
        for assignment in argv[1:]:
            m = _EXPORT.match(assignment)
            if not m:
                return PolicyDecision(False, "refused:export_form")
            if m.group(1) in _PROTECTED_ENV:
                return PolicyDecision(False, "refused:export_protected")
        for assignment in argv[1:]:
            name, value = assignment.split("=", 1)
            self.env[name] = value
        return PolicyDecision(True, "allowed:export")

    def exec(self, argv: list[str], timeout_s: int = COMMAND_TIMEOUT_S) -> ExecOutcome:
        decision = evaluate_command(argv, job=self.job, actor="agent", mode=self.mode)
        if not decision.allowed:
            return self._refuse(argv, decision.rule)
        if argv[0] in ("cd", "export"):
            builtin = self._session_builtin(argv)
            if not builtin.allowed:
                return self._refuse(argv, builtin.rule)
            self._audit("command_run", {"argv": argv, "rule": builtin.rule, "exit_code": 0})
            return ExecOutcome(0, "", "", False, builtin, [])

        r = self._runner(
            self.container,
            argv,
            timeout_s=min(timeout_s, COMMAND_TIMEOUT_S),
            workdir=self.cwd,
            env={**TEST_ENV, **self.env},
        )
        out = filter_output(r.stdout, source="exec:stdout")
        err = filter_output(r.stderr, source="exec:stderr")
        flags = sorted(set(out.flags) | set(err.flags))
        truncated = out.truncated or err.truncated
        self._audit(
            "command_run",
            {"argv": argv, "rule": decision.rule, "exit_code": r.exit_code,
             "truncated": truncated, "timed_out": r.timed_out},
        )  # fmt: skip
        if flags:
            self._audit("injection_flag", {"argv": argv, "flags": flags, "source": "exec"})
        state = self.workspace_state()
        if state != self.expected_state:
            flags.append("out_of_band_write")
            new_extra = state.extra_paths - self.expected_state.extra_paths
            now, expected = _diff_chunks(self.workspace_diff()), _diff_chunks(self.expected_diff)
            changed = {p for p in now.keys() | expected.keys() if now.get(p) != expected.get(p)}
            self._audit(
                "out_of_band_write",
                {"argv": argv, "mode": self.mode, "restored": self.mode == "enforce",
                 "new_ignored_paths": sorted(new_extra), "paths": sorted(changed | new_extra)},
            )  # fmt: skip
            if self.mode == "enforce":
                self.restore_expected(state.extra_paths)
                if self.workspace_state() != self.expected_state:
                    raise RuntimeError("restore after out-of-band write left workspace changed")
        return ExecOutcome(r.exit_code, out.text, err.text, truncated, decision, flags)
