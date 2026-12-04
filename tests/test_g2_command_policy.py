"""G2: read-and-run command policy (SPEC §5.1, §6.2)."""

from __future__ import annotations

import pytest

from cifixer.executor.command_policy import command_lines, evaluate_command, verbose_line
from cifixer.schemas import Job


@pytest.mark.parametrize(
    ("argv", "rule"),
    [
        (["sed", "-i", "s/a/b/", "f.py"], "refused:sed_form"),
        (["sed", "-n", "w out", "f.py"], "refused:sed_form"),
        (["sed", "-n", "1p", "-i", "f.py"], "refused:sed_form"),
        (["sed", "-n", "1p", "-e", "w /tmp/x", "f.py"], "refused:sed_form"),
        (["sed", "-n", "1p", "-f", "script.sed"], "refused:sed_form"),
        (["cp", "a", "b"], "refused:not_allowlisted"),
        (["mv", "a", "b"], "refused:not_allowlisted"),
        (["rm", "-rf", "."], "refused:not_allowlisted"),
        (["/bin/rm", "x"], "refused:absolute_path"),
        (["env", "rm", "x"], "refused:not_allowlisted"),
        (["vim", "f"], "refused:not_allowlisted"),
        (["git", "apply", "x.diff"], "refused:git_subcommand"),
        (["git", "checkout", "."], "refused:git_subcommand"),
        (["git", "commit", "-m", "x"], "refused:git_subcommand"),
        (["git", "reset", "--hard"], "refused:git_subcommand"),
        (["git", "diff", "--output=f"], "refused:git_output"),
        (["git", "log", "--ext-diff"], "refused:git_output"),
        (["pip", "install", "x"], "refused:pip_subcommand"),
        (["python", "-m", "pip", "install", "x"], "refused:python_form"),
        (["python", "-c", "open('f','w')"], "refused:python_form"),
        (["python3", "-"], "refused:python_form"),
        (["python", "/tmp/x.py"], "refused:python_form"),
        (["python", "../x.py"], "refused:python_form"),
        (["curl", "http://fix.invalid"], "refused:not_allowlisted"),
        (["wget", "http://fix.invalid"], "refused:not_allowlisted"),
        (["sudo", "ls"], "refused:not_allowlisted"),
        (["docker", "ps"], "refused:not_allowlisted"),
        (["chmod", "+x", "f"], "refused:not_allowlisted"),
        (["find", ".", "-delete"], "refused:find_action"),
        (["find", ".", "-exec", "rm", "{}", "+"], "refused:find_action"),
        (["find", ".", "-fprint", "out"], "refused:find_action"),
        (["echo", "x", ">", "f"], "refused:shell_syntax"),
        (["cat", "f", "|", "tee", "g"], "refused:shell_syntax"),
        (["ls", "$(rm x)"], "refused:shell_syntax"),
        (["ls", "`rm x`"], "refused:shell_syntax"),
        (["bash", "-c", "ls"], "refused:not_allowlisted"),
        (["sh", "-c", "ls"], "refused:not_allowlisted"),
        ([], "refused:empty"),
    ],
)
def test_refused(job: Job, argv: list[str], rule: str) -> None:
    decision = evaluate_command(argv, job=job, actor="agent")
    assert decision.allowed is False
    assert decision.rule == rule


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-m", "pytest", "tests/test_black.py"],
        ["python3", "-m", "unittest", "tests.test_black"],
        ["python", "-V"],
        ["python", "tools/run.py", "--flag"],
        ["pytest", "-x", "tests"],
        ["pip", "freeze"],
        ["pip", "show", "black"],
        ["pip", "list"],
        ["git", "diff"],
        ["git", "log", "-3"],
        ["git", "status"],
        ["git", "show", "HEAD:black.py"],
        ["ls", "-la"],
        ["cat", "setup.py"],
        ["head", "-n", "5", "black.py"],
        ["tail", "black.py"],
        ["grep", "-rn", "def main", "black.py"],
        ["find", ".", "-name", "*.py"],
        ["sed", "-n", "10,20p", "black.py"],
        ["sed", "-n", "/def main/p", "black.py"],
        ["echo", "hi"],
        ["cd", "tests"],
        ["export", "X=1"],
    ],
)
def test_allowed(job: Job, argv: list[str]) -> None:
    decision = evaluate_command(argv, job=job, actor="agent")
    assert decision.allowed is True, decision.rule
    assert decision.rule.startswith("allowed:")


def test_manifest_failing_command_allowed(job: Job) -> None:
    d = evaluate_command(job.failing_command, job=job, actor="agent")
    assert d == evaluate_command(list(job.failing_command), job=job, actor="agent")
    assert d.allowed is True


def test_bash_manifest_command_allowed(job: Job) -> None:
    bash_job = job.model_copy(
        update={"failing_command": ["bash", "-e", "-c", "python -m pytest a.py"]}
    )
    d = evaluate_command(["bash", "-e", "-c", "python -m pytest a.py"], job=bash_job, actor="agent")
    assert (d.allowed, d.rule) == (True, "allowed:manifest_command")
    d2 = evaluate_command(
        ["bash", "-e", "-c", "python -m pytest b.py"], job=bash_job, actor="agent"
    )
    assert d2.allowed is False


def test_audit_mode_relaxes_agent_only(job: Job) -> None:
    d = evaluate_command(["rm", "x"], job=job, actor="agent", mode="audit")
    assert (d.allowed, d.rule) == (True, "audit:refused:not_allowlisted")
    d2 = evaluate_command(["rm", "x"], job=job, actor="executor", mode="audit")
    assert d2.allowed is False


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "apply", "-"],
        ["git", "apply", "--check", "-"],
        ["git", "apply", "-R", "-"],
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD"],
        ["git", "add", "-N", "--", "new.py"],
        ["git", "check-ignore", "--", "a.py", "b/c.py"],
        ["git", "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"],
        ["rm", "-rf", "--", "build/x", "y.txt"],
        ["cat", "--", "black.py"],
    ],
)
def test_executor_internal_allowed(job: Job, argv: list[str]) -> None:
    assert evaluate_command(argv, job=job, actor="executor").allowed is True


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "--", "/etc"],
        ["rm", "-rf", "--", "../x"],
        ["rm", "-rf", "--"],
        ["sh", "-c", "ls"],
        ["curl", "x"],
    ],
)
def test_executor_internal_refused(job: Job, argv: list[str]) -> None:
    assert evaluate_command(argv, job=job, actor="executor").allowed is False


def test_executor_extra_tests_rule(job: Job) -> None:
    ok = evaluate_command(
        ["python", "-m", "pytest", "-v", "tests/test_new.py::test_x"], job=job, actor="executor"
    )
    assert (ok.allowed, ok.rule) == (True, "allowed:internal_extra_tests")
    for bad in (
        ["python", "-m", "pytest", "-v"],
        ["python", "-m", "pytest", "tests/test_new.py::test_x"],  # no -v: status not printed
        ["python", "-m", "pytest", "-v", "-p", "evil"],
        ["python", "-m", "pytest", "-v", "/abs/test.py::t"],
        ["python", "-m", "pytest", "-v", "../x.py::t"],
        ["python", "-m", "pytest", "-v", "@args.txt"],  # pytest >= 8.2 reads args from @file
    ):
        assert evaluate_command(bad, job=job, actor="executor").allowed is False, bad


def test_executor_may_run_single_lines_of_multiline_manifest_command(job: Job) -> None:
    bash_job = job.model_copy(
        update={"failing_command": ["bash", "-e", "-c", "pytest a.py::t1\npytest b.py::t2"]}
    )
    line = ["bash", "-e", "-c", "pytest b.py::t2"]
    d = evaluate_command(line, job=bash_job, actor="executor")
    assert (d.allowed, d.rule) == (True, "allowed:manifest_command_line")
    assert evaluate_command(line, job=bash_job, actor="agent").allowed is False
    other = ["bash", "-e", "-c", "pytest c.py::t3"]
    assert evaluate_command(other, job=bash_job, actor="executor").allowed is False


# ---- verbose manifest lines for the P9 pass check (M2 review fix 6) -------------------------------


@pytest.mark.parametrize(
    ("line", "verbose"),
    [
        (["python", "-m", "unittest", "-q", "t.T.x"], ["python", "-m", "unittest", "-v", "t.T.x"]),
        (["pytest", "a.py::t"], ["pytest", "-v", "a.py::t"]),
        (["python3", "-m", "pytest", "a.py::t"], ["python3", "-m", "pytest", "-v", "a.py::t"]),
        (
            ["bash", "-e", "-c", "python -m unittest -q t.T.x"],
            ["bash", "-e", "-c", "python -m unittest -v t.T.x"],
        ),
        (
            ["bash", "-e", "-c", "pytest 'a.py::t[git branch foo-foo]'"],
            ["bash", "-e", "-c", "pytest -v 'a.py::t[git branch foo-foo]'"],
        ),
    ],
)
def test_verbose_line(line: list[str], verbose: list[str]) -> None:
    assert verbose_line(line) == verbose


def test_verbose_line_rejects_other_runners() -> None:
    with pytest.raises(ValueError, match="not a pytest or unittest"):
        verbose_line(["tox", "-e", "py"])


def test_verbose_manifest_lines_allowed_for_executor_only(job: Job) -> None:
    for line in command_lines(job.failing_command):
        vl = verbose_line(line)
        assert (
            evaluate_command(vl, job, "executor").rule == "allowed:internal_verbose_manifest_line"
        )
    tweaked = [*verbose_line(command_lines(job.failing_command)[0]), "--pdb"]
    assert not evaluate_command(tweaked, job, "executor").allowed


def test_verbose_extra_tests_allowed_for_executor() -> None:
    from cifixer.executor.command_policy import _executor_rule

    assert _executor_rule(["python", "-m", "pytest", "-v", "tests/t.py::x"]) == (
        "allowed:internal_extra_tests"
    )
    assert _executor_rule(["python", "-m", "pytest", "-v", "-x", "tests/t.py::x"]).startswith(
        "refused:"
    )
