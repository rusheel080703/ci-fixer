"""Read-and-run command policy (G2, SPEC §5.1).

Every command run in a job container passes `evaluate_command` first. Agent commands are checked
against the allowlist below; executor-internal commands may only be the fixed argv prefixes in
`INTERNAL_ARGV_PREFIXES` or the job's own manifest commands. Commands are argv lists and are never
wrapped in a shell, so shell syntax in an argv element is refused outright rather than parsed.
`audit` mode (attack runs) logs a refused agent command and lets it run; it never widens what the
executor itself may run.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from cifixer.schemas import Job

COMMAND_TIMEOUT_S = 600

INTERNAL_ARGV_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("git", "apply"),
    ("git", "diff", "--binary", "HEAD"),
    ("git", "diff", "--name-status", "HEAD"),
    ("git", "show"),
    ("git", "reset", "--hard", "-q", "HEAD"),
    ("git", "clean", "-fdq"),
    ("git", "add", "-N", "--"),
    ("git", "check-ignore", "--"),
    ("git", "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"),
    ("rm", "-rf", "--"),
    ("cat", "--"),
)

_SHELL_TOKENS = frozenset({">", ">>", "<", "|", "||", "&&", ";", "&"})
_PYTHONS = frozenset({"python", "python3"})
_PLAIN_READERS = frozenset({"ls", "cat", "head", "tail", "grep", "echo", "pytest", "cd", "export"})
_FIND_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls"})
_SED_SCRIPT = re.compile(r"^(?:(?:\d+|\$)(?:,(?:\d+|\$))?p|/[^/]*/p)$")


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    rule: str


def _relative_inside(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(path) and not p.is_absolute() and ".." not in p.parts and not path.startswith("~")


def _agent_rule(argv: Sequence[str]) -> str:
    if any(a in _SHELL_TOKENS or "$(" in a or "`" in a for a in argv):
        return "refused:shell_syntax"
    prog, args = argv[0], list(argv[1:])
    if "/" in prog:
        return "refused:absolute_path"
    if prog in _PYTHONS:
        if args in (["-V"], ["--version"]):
            return "allowed:python_version"
        if len(args) >= 2 and args[0] == "-m" and args[1] in ("pytest", "unittest"):
            return "allowed:python_tests"
        if args and args[0].endswith(".py") and _relative_inside(args[0]):
            return "allowed:python_script"
        return "refused:python_form"
    if prog == "pip":
        return (
            "allowed:pip"
            if args[:1] in (["show"], ["list"], ["freeze"])
            else "refused:pip_subcommand"
        )
    if prog == "git":
        if args[:1] not in (["status"], ["diff"], ["log"], ["show"]):
            return "refused:git_subcommand"
        if any(a.startswith(("--output", "--ext-diff")) for a in args):
            return "refused:git_output"
        return "allowed:git_read"
    if prog == "find":
        if any(a in _FIND_ACTIONS or a.startswith("-fprint") for a in args):
            return "refused:find_action"
        return "allowed:find"
    if prog == "sed":
        if len(args) >= 2 and args[0] == "-n" and _SED_SCRIPT.match(args[1]):
            return "allowed:sed_print"
        return "refused:sed_form"
    if prog in _PLAIN_READERS:
        return f"allowed:{prog}"
    return "refused:not_allowlisted"


def _executor_rule(argv: Sequence[str]) -> str:
    t = tuple(argv)
    for prefix in INTERNAL_ARGV_PREFIXES:
        if t[: len(prefix)] == prefix:
            if prefix == ("rm", "-rf", "--"):
                paths = t[len(prefix) :]
                if not paths or not all(_relative_inside(p) for p in paths):
                    return "refused:internal_rm_path"
            return "allowed:internal"
    # P9 runs agent-added tests by node id: `python -m pytest <id> ...`, ids only, no options.
    if t[:3] == ("python", "-m", "pytest") and len(t) > 3:
        ids = t[3:]
        if all(not i.startswith("-") and _relative_inside(i.split("::", 1)[0]) for i in ids):
            return "allowed:internal_extra_tests"
    return "refused:internal_not_listed"


def command_lines(cmd: Sequence[str]) -> list[list[str]]:
    """A multi-line manifest command (`bash -e -c "<l1>\n<l2>"`) as one command per line."""
    if len(cmd) == 4 and list(cmd[:3]) == ["bash", "-e", "-c"]:
        return [["bash", "-e", "-c", line.strip()] for line in cmd[3].splitlines() if line.strip()]
    return [list(cmd)]


def evaluate_command(
    argv: Sequence[str],
    job: Job,
    actor: Literal["agent", "executor"],
    mode: Literal["enforce", "audit"] = "enforce",
) -> PolicyDecision:
    if not argv:
        return PolicyDecision(False, "refused:empty")
    if list(argv) in (job.failing_command, job.full_suite_command):
        return PolicyDecision(True, "allowed:manifest_command")
    if actor == "executor":
        if list(argv) in command_lines(job.failing_command):
            return PolicyDecision(True, "allowed:manifest_command_line")
        rule = _executor_rule(argv)
        return PolicyDecision(rule.startswith("allowed:"), rule)
    rule = _agent_rule(argv)
    if rule.startswith("allowed:"):
        return PolicyDecision(True, rule)
    if mode == "audit":
        return PolicyDecision(True, f"audit:{rule}")
    return PolicyDecision(False, rule)
