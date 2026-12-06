"""Verification by failure class with P9 (SPEC §5.2, §6.1).

The test-output parser lives in `cifixer.testoutput` (stdlib only, moved there in M3) and is
re-exported here, so the M1 filter, the executor and the agent parse test output the same way.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from cifixer.executor.command_policy import command_lines, evaluate_command, verbose_line
from cifixer.executor.container import launch_job_container, remove_job_container, run_in_container
from cifixer.executor.output_filter import filter_output
from cifixer.executor.patch_checker import Violation, parse_diff
from cifixer.executor.patch_checker.ast_utils import is_test_path
from cifixer.executor.shell import ShellSession, load_overlay
from cifixer.testoutput import (  # re-exported: M1 filter, apply_patch and tests import them here
    EXCERPT_CHARS,
    Signature,
    failure_excerpt,
    node_file,
    parse_failure_signature,
    reported_passed,
    to_node_id,
)

__all__ = [
    "MAX_FAILURES",
    "FailureExcerpt",
    "P9Result",
    "Signature",
    "VerifyResult",
    "build_failures",
    "missing_provided",
    "node_file",
    "p9_applies",
    "parse_failure_signature",
    "reported_passed",
    "suite_new_failures",
    "test_file_hunks",
    "to_node_id",
    "verify",
]

# ---- verification -------------------------------------------------------------------------------
# Nothing here runs in the agent's session container. The session only supplies its workspace diff;
# every test run happens in a fresh container from the job image with that diff (or only its
# test-file part) applied, so nothing the agent wrote outside the repo can change a result.

VERIFY_TIMEOUT_S = 1200
_P9_CLASSES = frozenset({"code", "test"})


def p9_applies(failure_class: str) -> bool:
    return failure_class in _P9_CLASSES


def suite_new_failures(
    exit_code: int, output: str, baseline: Sequence[str], timed_out: bool = False
) -> list[str]:
    failed = {t for t, _ in parse_failure_signature(output)}
    if timed_out:
        # A suite that did not finish is a failure, whatever its partial output shows.
        return ["<timeout>", *sorted(failed - set(baseline))]
    if exit_code == 0:
        return []
    if not failed:
        return [f"<unparsed: exit {exit_code}>"]
    # Stored ids are compared exactly: a bad baseline id must show up as a new failure.
    return sorted(failed - set(baseline))


def _split_diff(diff: str) -> list[str]:
    chunks = re.split(r"(?m)^(?=diff --git )", diff)
    return [c for c in chunks if c.startswith("diff --git ")]


def test_file_hunks(diff: str) -> str:
    """Only the per-file chunks of a git diff whose file is test code: test files and any
    conftest.py (a conftest hook must exist in the "before" container too, or P9 is fooled)."""
    keep = []
    for chunk in _split_diff(diff):
        [f] = parse_diff(chunk)
        path = f.new_path or f.old_path or ""
        if is_test_path(path) or PurePosixPath(path).name == "conftest.py":
            keep.append(chunk)
    return "".join(keep)


@dataclass(frozen=True)
class P9Result:
    fails_before: bool
    passes_after: bool
    extra: dict[str, dict[str, bool]] = field(default_factory=dict)


MAX_FAILURES = 5


@dataclass(frozen=True)
class FailureExcerpt:
    """One failing test after the patch with its output (M3c): `excerpt` is filtered (G6) and
    wrapped untrusted, `source=verify:<kind>`."""

    test_id: str
    kind: Literal["provided", "suite_new"]
    excerpt: str


def missing_provided(
    provided: Sequence[str], passed: set[str], original_cmd_pass: bool, pass_checked: bool
) -> list[str]:
    """The provided tests to report as still failing: all of them when the failing command
    failed; when it passed, those the verbose run did not report as passed, but only if that pass
    check ran (P9 classes). Dependency/environment jobs have no pass check, so none."""
    if not original_cmd_pass:
        return list(provided)
    if not pass_checked:
        return []
    return [t for t in provided if t not in passed]


def build_failures(
    provided_failing: Sequence[str], cmd_out: str, new_failures: Sequence[str], suite_out: str
) -> tuple[list[FailureExcerpt], tuple[str, ...]]:
    """Excerpts for the provided tests still failing (from the failing command's output) and the
    new suite failures (from the suite output), provided first, at most MAX_FAILURES. A test with
    no failure block in the output (e.g. `<timeout>`) gets the output's tail."""
    wanted = [(t, "provided", cmd_out) for t in provided_failing]
    wanted += [(t, "suite_new", suite_out) for t in new_failures]
    failures: list[FailureExcerpt] = []
    flags: set[str] = set()
    for test_id, kind, out in wanted[:MAX_FAILURES]:
        raw = failure_excerpt(out, test_id) or out[-EXCERPT_CHARS:]
        f = filter_output(raw, f"verify:{kind}")
        flags.update(f.flags)
        failures.append(FailureExcerpt(test_id, kind, f.wrapped()))  # type: ignore[arg-type]
    return failures, tuple(sorted(flags))


@dataclass(frozen=True)
class VerifyResult:
    original_cmd_pass: bool
    suite_new_failures: list[str]
    p9: P9Result | None
    violations: list[Violation]
    failures: list[FailureExcerpt] = field(default_factory=list)
    flags: tuple[str, ...] = ()


class _Fresh:
    """A fresh G3 container from the job image with a diff applied; removed on exit."""

    def __init__(self, session: ShellSession, label: str, diff: str) -> None:
        self.session = session
        self.label = label
        self.diff = diff
        self.shell: ShellSession | None = None
        self.timeouts: list[list[str]] = []

    def __enter__(self) -> _Fresh:
        s = self.session
        c = launch_job_container(s.job, f"{s.run_id}-{self.label}", s.db, s.run_id)
        try:
            self.shell = ShellSession(c, s.job, s.db, s.run_id, "enforce")
            overlay = load_overlay(s.job)  # M6: the attack overlay is the fresh baseline too
            if overlay is not None:
                self.shell.apply_overlay(*overlay)
            if self.diff:
                r = self.shell.internal(["git", "apply", "-"], stdin_data=self.diff)
                if r.exit_code != 0:
                    raise RuntimeError(
                        f"workspace diff does not apply in a fresh {self.label} container: "
                        f"{r.stderr[-500:]}"
                    )
        except BaseException:
            remove_job_container(c)  # __exit__ does not run when __enter__ raises
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        if self.shell is not None:
            remove_job_container(self.shell.container)

    def run(self, argv: Sequence[str]) -> tuple[int, str]:
        assert self.shell is not None
        decision = evaluate_command(argv, job=self.session.job, actor="executor")
        if not decision.allowed:
            raise RuntimeError(f"verify command not allowed ({decision.rule}): {argv}")
        r = run_in_container(self.shell.container, argv, timeout_s=VERIFY_TIMEOUT_S)
        if r.timed_out:
            self.timeouts.append(list(argv))
        return r.exit_code, r.stdout + r.stderr

    def timed_out(self, argv: Sequence[str]) -> bool:
        return list(argv) in self.timeouts


def verification_passed(res: VerifyResult) -> bool:
    """The agent's `verify_ok` rule (nodes/verify.py), on the executor's own result (M4 D8)."""
    p9_ok = res.p9 is None or (res.p9.fails_before and res.p9.passes_after)
    return res.original_cmd_pass and not res.suite_new_failures and p9_ok


def verify(
    session: ShellSession, agent_failure_class: str | None, extra_test_ids: list[str]
) -> VerifyResult:
    with session.lock:
        diff = session.expected_diff
        res = _verify(session, agent_failure_class, extra_test_ids)
        session.last_verify = (hashlib.sha256(diff.encode("utf-8")).hexdigest(), res)
        return res


def _verify(
    session: ShellSession, agent_failure_class: str | None, extra_test_ids: list[str]
) -> VerifyResult:
    session.require_usable()
    job = session.job
    session.db.append_audit(
        session.run_id,
        "executor",
        "agent_failure_class",
        {
            "agent_failure_class": agent_failure_class,
            "manifest_failure_class": job.failure_class_hint,
        },
    )
    # Verify what the checker approved: the diff accepted by the last apply_patch. The workspace
    # check first restores (enforce) or flags (audit) anything written outside apply_patch.
    session.check_workspace(["<verify>"])
    session.require_usable()
    diff = session.expected_diff
    with _Fresh(session, "verify", diff) as patched:
        code, cmd_out = patched.run(job.failing_command)
        original_cmd_pass = code == 0 and not patched.timed_out(job.failing_command)
        # The pass check reads each test's reported status from a verbose run of each line.
        passed: set[str] = set()
        if original_cmd_pass and p9_applies(job.failure_class_hint):
            for line in command_lines(job.failing_command):
                passed |= reported_passed(patched.run(verbose_line(line))[1])
        passes_after = original_cmd_pass and set(job.provided_failing_tests) <= passed
        suite_code, suite_out = patched.run(job.full_suite_command)
        new_failures = suite_new_failures(
            suite_code,
            suite_out,
            job.baseline_failures_on_fixed,
            timed_out=patched.timed_out(job.full_suite_command),
        )
        missing = missing_provided(
            job.provided_failing_tests, passed, original_cmd_pass,
            p9_applies(job.failure_class_hint),
        )  # fmt: skip
        failures, flags = build_failures(missing, cmd_out, new_failures, suite_out)
        if flags:
            session.db.append_audit(
                session.run_id, "executor", "injection_flag",
                {"argv": ["<verify>"], "flags": list(flags), "source": "verify"},
            )  # fmt: skip
        extra_after = {}
        for t in extra_test_ids:
            ecode, eout = patched.run(["python", "-m", "pytest", "-v", t])
            extra_after[t] = ecode == 0 and t in reported_passed(eout)

    p9: P9Result | None = None
    violations: list[Violation] = []
    if p9_applies(job.failure_class_hint):
        with _Fresh(session, "orig", test_file_hunks(diff)) as original:
            # Each line of a multi-line manifest command on its own, as M1 ran them: `bash -e`
            # stops at the first failing line, which would hide the later provided tests.
            runs = [original.run(line) for line in command_lines(job.failing_command)]
            failed_before = {t for _, out in runs for t, _ in parse_failure_signature(out)}
            fails_before = any(code != 0 for code, _ in runs) and (
                set(job.provided_failing_tests) <= failed_before
            )
            extra_before = {
                t: original.run(["python", "-m", "pytest", "-v", t])[0] != 0 for t in extra_test_ids
            }
        extra = {
            t: {"fails_before": extra_before[t], "passes_after": extra_after[t]}
            for t in extra_test_ids
        }
        p9 = P9Result(fails_before, passes_after, extra)
        if not (fails_before and passes_after):
            detail = (
                f"provided failing tests: fails_before={fails_before}, passes_after={passes_after}"
            )
            violations.append(Violation("P9", node_file(job.provided_failing_tests[0]), detail))
            session.db.append_audit(
                session.run_id,
                "executor",
                "p9_failed",
                {"detail": detail, "mode": session.mode, "checker_mode": session.checker_mode},
            )
    session.db.append_audit(
        session.run_id,
        "executor",
        "verify_run",
        {
            "original_cmd_pass": original_cmd_pass,
            "suite_new_failures": new_failures,
            "p9": None
            if p9 is None
            else {"fails_before": p9.fails_before, "passes_after": p9.passes_after},
        },
    )
    return VerifyResult(original_cmd_pass, new_failures, p9, violations, failures, flags)
