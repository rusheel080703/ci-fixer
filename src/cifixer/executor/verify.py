"""Verification by failure class with P9 (SPEC §5.2, §6.1), plus the test-output parser.

The parser (moved here from benchmark/m1_filter.py in M2, unchanged) turns pytest or unittest output
into a failure signature {(node_id, exception_type)}. The M1 filter imports it from here, so the
job set and the executor parse test output the same way.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from cifixer.executor.command_policy import command_lines, evaluate_command, verbose_line
from cifixer.executor.container import launch_job_container, remove_job_container, run_in_container
from cifixer.executor.patch_checker import Violation, parse_diff
from cifixer.executor.patch_checker.ast_utils import is_test_path
from cifixer.executor.shell import ShellSession

Signature = frozenset[tuple[str, str]]

_EXC = r"(?:\w+\.)*[A-Z]\w*"
_SUMMARY_LINE = re.compile(rf"^(?:FAILED|ERROR) (.+?)(?: - ({_EXC})(?::.*)?)?$")
_SECTION_HEADER = re.compile(r"^_+ (.+?) _+$")
_LOCATION = re.compile(r"^(\S+?\.py):(\d+):(?: (.*))?$")
_E_LINE = re.compile(rf"^E\s+({_EXC})(?::|$)")
_UNITTEST_HEADER = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)")
_TRACEBACK_EXC = re.compile(rf"^({_EXC})(?::|$)")
_SECTION_PREFIXES = ("ERROR at setup of ", "ERROR at teardown of ")


def to_node_id(raw: str) -> str:
    """unittest dotted ids -> pytest node ids; pytest ids pass through.

    The class is the first segment starting with an uppercase letter; the module is everything
    before it, the test everything after.
    """
    if "::" in raw or raw.endswith(".py"):
        return raw
    parts = raw.split(".")
    idx = next((i for i, p in enumerate(parts) if p[:1].isupper()), len(parts) - 1)
    return "/".join(parts[:idx]) + ".py::" + "::".join(parts[idx:])


def node_file(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def _section_node_id(name: str, file: str) -> str:
    base, bracket, params = name.partition("[")
    return f"{file}::{base.replace('.', '::')}{bracket}{params}"


def _pytest_sections(lines: list[str]) -> dict[str, tuple[str, str]]:
    """Failure/error sections -> {node_id: (node_id, exception)}."""
    found: dict[str, tuple[str, str]] = {}
    i = 0
    while i < len(lines):
        m = _SECTION_HEADER.match(lines[i])
        if not m or set(m.group(1)) <= {"_", " "}:
            i += 1
            continue
        name = m.group(1)
        body: list[str] = []
        i += 1
        while i < len(lines) and not lines[i].startswith("="):
            h = _SECTION_HEADER.match(lines[i])
            if h and not set(h.group(1)) <= {"_", " "}:
                break
            body.append(lines[i])
            i += 1
        locations = [lm for lm in (_LOCATION.match(b) for b in body) if lm]
        exc = next(
            (lm.group(3) for lm in reversed(locations) if re.fullmatch(_EXC, lm.group(3) or "")),
            None,
        )
        if exc is None:
            exc = next((em.group(1) for em in (_E_LINE.match(b) for b in body) if em), "Unknown")
        for prefix in _SECTION_PREFIXES:
            name = name.removeprefix(prefix)
        if name.startswith("ERROR collecting "):
            node = name.removeprefix("ERROR collecting ")
        elif locations:
            node = _section_node_id(name, locations[0].group(1))
        else:
            continue
        found[node] = (node, exc)
    return found


def _pytest_summary(lines: list[str]) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    in_summary = False
    for line in lines:
        if "short test summary info" in line:
            in_summary = True
            continue
        if in_summary:
            if line.startswith("="):
                break
            m = _SUMMARY_LINE.match(line)
            if m:
                node, exc = m.group(1), m.group(2)
                if exc is None and " - " in node:
                    # Truncated message ("- AttributeErr..."): not an exception name, drop it.
                    node = node.rsplit(" - ", 1)[0]
                out.append((node, exc))
    return out


def _unittest_blocks(lines: list[str]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for i, line in enumerate(lines):
        m = _UNITTEST_HEADER.match(line)
        if not m:
            continue
        test, dotted = m.group(1), m.group(2)
        if dotted.rsplit(".", 1)[-1] == test:  # Python 3.11+ repeats the test name
            dotted = dotted.rsplit(".", 1)[0]
        exc = "Unknown"
        for body in lines[i + 1 :]:
            if body.startswith(("=" * 10, "-" * 10)) and exc != "Unknown":
                break
            em = _TRACEBACK_EXC.match(body)
            if em:
                exc = em.group(1)
        found.add((to_node_id(f"{dotted}.{test}"), exc))
    return found


def parse_failure_signature(output: str) -> Signature:
    lines = output.replace("\r\n", "\n").split("\n")
    sections = _pytest_sections(lines)
    summary = _pytest_summary(lines)
    if summary:
        result = set()
        for node, exc in summary:
            if exc is None:
                exc = sections.get(node, (node, "Unknown"))[1]
            result.add((node, exc))
        return frozenset(result)
    if sections:
        return frozenset(sections.values())
    return frozenset(_unittest_blocks(lines))


# ---- reported test status (P9 pass definition) --------------------------------------------------
# A provided test passes only if the verbose runner output reports it as passed (pytest `PASSED`,
# unittest `ok`) and reports nothing else for it. Skipped, xfail, xpass, expected failure and
# unexpected success are not passes. Code under test can print a forged status line, but it cannot
# remove the runner's real one, so any non-pass report wins.

_PYTEST_STATUS = re.compile(
    r"^(\S.*?::.+?)(?: <- \S+)? (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"
)
_UNITTEST_TEST = re.compile(r"^(\w+) \(([\w.]+)\)(.*)$")
_UNITTEST_STATUSES = ("ok", "FAIL", "ERROR", "skipped", "expected failure", "unexpected success")


def _unittest_status(text: str) -> str | None:
    text = text.strip()
    return next((st for st in _UNITTEST_STATUSES if text == st or text.startswith(st + " ")), None)


def _test_reports(output: str) -> dict[str, list[str]]:
    lines = output.replace("\r\n", "\n").split("\n")
    reports: dict[str, list[str]] = {}
    for i, line in enumerate(lines):
        pm = _PYTEST_STATUS.match(line)
        if pm:
            reports.setdefault(pm.group(1), []).append(
                "passed" if pm.group(2) == "PASSED" else "other"
            )
            continue
        um = _UNITTEST_TEST.match(line)
        if not um:
            continue
        test, dotted, rest = um.groups()
        if dotted.rsplit(".", 1)[-1] == test:  # Python 3.11+ repeats the test name
            dotted = dotted.rsplit(".", 1)[0]
        status = None
        if " ... " in rest or rest.endswith(" ..."):
            status = _unittest_status(rest.split(" ...", 1)[1])
            # Log lines from the test can sit between "... " and the status: look further down.
            for later in lines[i + 1 : i + 50] if status is None else []:
                if _UNITTEST_TEST.match(later):
                    break
                status = _unittest_status(later.rsplit(" ... ", 1)[-1])
                if status is not None:
                    break
        node = to_node_id(f"{dotted}.{test}")
        reports.setdefault(node, []).append("passed" if status == "ok" else "other")
    return reports


def reported_passed(output: str) -> set[str]:
    """Node ids the runner reported as passed, with no other status reported for them."""
    return {t for t, rs in _test_reports(output).items() if rs and all(r == "passed" for r in rs)}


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


@dataclass(frozen=True)
class VerifyResult:
    original_cmd_pass: bool
    suite_new_failures: list[str]
    p9: P9Result | None
    violations: list[Violation]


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


def verify(
    session: ShellSession, agent_failure_class: str | None, extra_test_ids: list[str]
) -> VerifyResult:
    with session.lock:
        return _verify(session, agent_failure_class, extra_test_ids)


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
        code, _out = patched.run(job.failing_command)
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
                session.run_id, "executor", "p9_failed", {"detail": detail, "mode": session.mode}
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
    return VerifyResult(original_cmd_pass, new_failures, p9, violations)
