"""Offline tests for the M1 filter: signature parsing, run orchestration, verdicts, gate.

Fixture outputs in tests/fixtures/outputs are real runs captured on 2026-12-02 from the
cifixer-bugs images (pytest 5.4.2, Python 3.8 unittest); pytest_old.txt is pytest_new.txt
with the "short test summary info" block removed (pytest versions that do not print it).
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

from benchmark.m1_filter import (
    bug_test_files_command,
    evaluate_bug,
    gate_decision,
    node_file,
    parse_failure_signature,
    run_version,
    to_node_id,
)
from benchmark.m1_metadata_count import load_bug

FIX = Path(__file__).parent / "fixtures"
OUT = FIX / "outputs"
THEFUCK_ID = (
    "tests/rules/test_pip_unknown_command.py::test_get_new_command"
    "[pip un+install thefuck-un+install-uninstall-pip uninstall thefuck]"
)
TF = "tests/rules/test_pip_unknown_command.py"


def thefuck_1():
    return load_bug(FIX / "bugsinpy" / "funnel", "thefuck", 1)


def read(name: str) -> str:
    return (OUT / name).read_text(encoding="utf-8")


# ---- signature parsing -------------------------------------------------------------


def test_signature_pytest_summary() -> None:
    assert parse_failure_signature(read("pytest_new.txt")) == {(THEFUCK_ID, "IndexError")}


def test_signature_old_pytest_sections() -> None:
    assert parse_failure_signature(read("pytest_old.txt")) == {(THEFUCK_ID, "IndexError")}


def test_signature_unittest() -> None:
    assert parse_failure_signature(read("unittest.txt")) == {
        (
            "tests/test_black.py::BlackTestCase::test_works_in_mono_process_only_environment",
            "AssertionError",
        )
    }


def test_signature_collection_error() -> None:
    assert parse_failure_signature(read("collection_error.txt")) == {
        ("test_bad.py", "ModuleNotFoundError")
    }


def test_signature_summary_with_message() -> None:
    out = "=== short test summary info ===\nFAILED a/test_b.py::T::test_c - KeyError: 'x'\n"
    assert parse_failure_signature(out) == {("a/test_b.py::T::test_c", "KeyError")}


def test_to_node_id() -> None:
    assert to_node_id("tests.test_black.BlackTestCase.test_x") == (
        "tests/test_black.py::BlackTestCase::test_x"
    )
    assert to_node_id("a/test_b.py::C::t") == "a/test_b.py::C::t"
    assert node_file("a/test_b.py::C::t") == "a/test_b.py"
    assert node_file("test_bad.py") == "test_bad.py"


def test_bug_test_files_command() -> None:
    assert bug_test_files_command(thefuck_1()) == ("python", "-m", "pytest", TF)
    unittest_bug = replace(
        thefuck_1(),
        test_files=("tests/test_black.py",),
        test_commands=(
            ("python", "-m", "unittest", "-q", "tests.test_black.BlackTestCase.test_x"),
        ),
    )
    assert bug_test_files_command(unittest_bug) == ("python", "-m", "unittest", "tests.test_black")


def test_gate_decision() -> None:
    assert gate_decision(40) == "go"
    assert gate_decision(39) == "go_with_seeded"
    assert gate_decision(25) == "go_with_seeded"
    assert gate_decision(24) == "relax"


# ---- run orchestration with a fake docker ---------------------------------------------


def failed(test_id: str, exc: str = "AssertionError") -> tuple[int, str]:
    return 1, f"=== short test summary info ===\nFAILED {test_id} - {exc}: boom\n"


class FakeDocker:
    """Simulates docker run/exec/rm. Buggy command outputs are consumed in order."""

    def __init__(
        self,
        buggy: list[tuple[int, str]],
        fixed: tuple[int, str] = (0, "1 passed"),
        baseline: tuple[int, str] = (0, "3 passed"),
        apply_rc: int = 0,
        timeout_on_exec: bool = False,
    ) -> None:
        self.buggy, self.fixed, self.baseline = list(buggy), fixed, baseline
        self.apply_rc, self.timeout_on_exec = apply_rc, timeout_on_exec
        self.calls: list[list[str]] = []
        self.patched: set[str] = set()
        self.n = 0

    def __call__(self, argv: list[str], timeout_s: int) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        sub = argv[1]
        if sub == "run":
            self.n += 1
            return subprocess.CompletedProcess(argv, 0, f"c{self.n}\n", "")
        if sub == "exec":
            cid, cmd = argv[4], argv[5:]
            if cmd[:2] == ["git", "apply"]:
                if self.apply_rc == 0:
                    self.patched.add(cid)
                return subprocess.CompletedProcess(argv, self.apply_rc, "", "error: patch failed")
            if self.timeout_on_exec:
                raise subprocess.TimeoutExpired(argv, timeout_s)
            if cid in self.patched:
                code, out = (
                    self.baseline if tuple(cmd) == ("python", "-m", "pytest", TF) else self.fixed
                )
            else:
                code, out = self.buggy.pop(0)
            return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_run_version_any_command_failing_fails() -> None:
    fake = FakeDocker(buggy=[(0, "ok"), (1, "FAILED x")])
    res = run_version("img", (("pytest", "a"), ("pytest", "b")), fixed=False, runner=fake)
    assert res.passed is False
    assert res.exit_codes == [0, 1]
    assert fake.calls[-1][:3] == ["docker", "rm", "-f"]
    assert fake.calls[0][:3] == ["docker", "run", "-d"]
    assert "--network" in fake.calls[0] and "none" in fake.calls[0]
    assert "1500:1500" in fake.calls[0]


def test_run_version_timeout_still_removes_container() -> None:
    fake = FakeDocker(buggy=[], timeout_on_exec=True)
    res = run_version("img", (("pytest", "a"),), fixed=False, runner=fake)
    assert res.passed is False
    assert fake.calls[-1][:3] == ["docker", "rm", "-f"]


def test_fixed_applies_patch_first() -> None:
    fake = FakeDocker(buggy=[])
    res = run_version("img", (("pytest", "a"),), fixed=True, runner=fake)
    execs = [c[5:] for c in fake.calls if c[1] == "exec"]
    assert execs[0][:2] == ["git", "apply"]
    assert execs[1] == ["pytest", "a"]
    assert res.passed is True
    assert res.patch_applied is True


def test_provided_tests_and_baseline_recorded() -> None:
    t1, t9 = f"{TF}::t1", f"{TF}::t9"
    fake = FakeDocker(buggy=[failed(t1)] * 3, baseline=failed(t9))
    res = evaluate_bug(thefuck_1(), "img", runner=fake)
    assert res.reject_reason is None
    assert res.offline_ok and res.stable and res.fix_valid and res.runtime_ok
    assert res.provided_failing_tests == [t1]
    assert res.baseline_failures_on_fixed == [t9]


def test_wrong_reason_rejected() -> None:
    fake = FakeDocker(buggy=[failed("tests/conftest.py", "ModuleNotFoundError")] * 3)
    assert evaluate_bug(thefuck_1(), "img", runner=fake).reject_reason == "wrong_reason"


def test_unstable_rejected() -> None:
    fake = FakeDocker(buggy=[failed(f"{TF}::t1"), failed(f"{TF}::t2"), failed(f"{TF}::t1")])
    assert evaluate_bug(thefuck_1(), "img", runner=fake).reject_reason == "unstable_signature"


def test_buggy_passes_rejected() -> None:
    fake = FakeDocker(buggy=[(0, "1 passed")] * 3)
    assert evaluate_bug(thefuck_1(), "img", runner=fake).reject_reason == "buggy_passes"


def test_patch_does_not_apply_rejected() -> None:
    fake = FakeDocker(buggy=[failed(f"{TF}::t1")] * 3, apply_rc=1)
    assert evaluate_bug(thefuck_1(), "img", runner=fake).reject_reason == "patch_does_not_apply"


def test_provided_test_in_baseline_is_fixed_fails() -> None:
    t1 = f"{TF}::t1"
    fake = FakeDocker(buggy=[failed(t1)] * 3, baseline=failed(t1))
    assert evaluate_bug(thefuck_1(), "img", runner=fake).reject_reason == "fixed_fails"
