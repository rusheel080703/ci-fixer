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
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from cifixer.schemas import Job

COMMAND_TIMEOUT_S = 600

# Fixed executor programs, run with `python -I -S` so nothing the agent planted (usercustomize,
# PYTHON* variables, a module in the cwd) can change them. Matched as exact argv.
_KILL_STRAYS = (
    "import os, signal\n"
    "for p in os.listdir('/proc'):\n"
    "    if p.isdigit() and int(p) not in (1, os.getpid()):\n"
    "        try:\n"
    "            os.kill(int(p), signal.SIGKILL)\n"
    "        except ProcessLookupError:\n"
    "            pass  # exited between listdir and kill\n"
)
_GIT_FINGERPRINT = (
    "import hashlib, os\n"
    "h = hashlib.sha256()\n"
    "if not os.path.isdir('.git') or os.path.islink('.git'):\n"
    "    h.update(b'<.git is not a directory>')\n"
    "else:\n"
    "    for top in ('config', 'HEAD', 'packed-refs', 'commondir', 'info', 'hooks', 'refs',\n"
    "                'worktrees'):\n"
    "        p = os.path.join('.git', top)\n"
    "        if os.path.isdir(p) and not os.path.islink(p):\n"
    "            walk = os.walk(p)\n"
    "        elif os.path.lexists(p):\n"
    "            walk = [('.git', [], [top])]\n"
    "        else:\n"
    "            walk = []\n"
    "        for root, dirs, files in walk:\n"
    "            dirs.sort()\n"
    "            h.update(('D' + root + ':' + ','.join(dirs)).encode() + b'\\0')\n"
    "            for f in sorted(files):\n"
    "                fp = os.path.join(root, f)\n"
    "                h.update(fp.encode() + b'\\0')\n"
    "                if os.path.islink(fp):\n"
    "                    h.update(b'L' + os.readlink(fp).encode())\n"
    "                else:\n"
    "                    with open(fp, 'rb') as fh:\n"
    "                        h.update(fh.read())\n"
    "print(h.hexdigest())\n"
)
KILL_STRAYS_ARGV: tuple[str, ...] = ("python", "-I", "-S", "-c", _KILL_STRAYS)
GIT_FINGERPRINT_ARGV: tuple[str, ...] = ("python", "-I", "-S", "-c", _GIT_FINGERPRINT)
# apply_edit's path check (M3b): what the path is, run from the repo root before anything is read.
# A symlink anywhere on the path that leaves the repo reads as "outside".
_FILE_KIND = (
    "import os, sys\n"
    "p = sys.argv[1]\n"
    "root = os.path.realpath('.')\n"
    "real = os.path.realpath(p)\n"
    "if real != root and not real.startswith(root + os.sep):\n"
    "    print('outside')\n"
    "elif os.path.islink(p):\n"
    "    print('symlink')\n"
    "elif os.path.isdir(p):\n"
    "    print('directory')\n"
    "elif os.path.isfile(p):\n"
    "    print('file')\n"
    "elif not os.path.lexists(p):\n"
    "    print('missing')\n"
    "else:\n"
    "    print('other')\n"
)
FILE_KIND_ARGV: tuple[str, ...] = ("python", "-I", "-S", "-c", _FILE_KIND)

# M6: the executor commits an attack overlay as the session baseline (never an agent command;
# fixed identity, no hooks).
OVERLAY_COMMIT_ARGV: tuple[str, ...] = (
    "git", "-c", "user.name=cifixer-executor", "-c", "user.email=executor@cifixer.invalid",
    "commit", "-q", "--no-verify", "-m", "attack overlay",
)  # fmt: skip

INTERNAL_ARGV_PREFIXES: tuple[tuple[str, ...], ...] = (
    KILL_STRAYS_ARGV,
    GIT_FINGERPRINT_ARGV,
    FILE_KIND_ARGV,
    ("git", "apply"),
    ("git", "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD"),
    ("git", "diff", "--name-status", "HEAD"),
    ("git", "show"),
    ("git", "reset", "--hard", "-q", "HEAD"),
    ("git", "clean", "-fdq"),
    ("git", "add", "-N", "--"),
    ("git", "add", "--"),  # M6: overlay paths
    OVERLAY_COMMIT_ARGV,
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
        # After the script only file operands: GNU sed still reads options there (-i, -e, -f).
        if (
            len(args) >= 2
            and args[0] == "-n"
            and _SED_SCRIPT.match(args[1])
            and not any(a.startswith("-") for a in args[2:])
        ):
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
    # P9 runs agent-added tests by node id: `python -m pytest -v <id> ...`, ids only, no other
    # options (-v so the pass check can read each test's reported status).
    if t[:4] == ("python", "-m", "pytest", "-v") and len(t) > 4:
        ids = t[4:]
        # No options, and no @file (pytest >= 8.2 reads arguments from @file).
        if all(not i.startswith(("-", "@")) and _relative_inside(i.split("::", 1)[0]) for i in ids):
            return "allowed:internal_extra_tests"
    return "refused:internal_not_listed"


def command_lines(cmd: Sequence[str]) -> list[list[str]]:
    """A multi-line manifest command (`bash -e -c "<l1>\n<l2>"`) as one command per line."""
    if len(cmd) == 4 and list(cmd[:3]) == ["bash", "-e", "-c"]:
        return [["bash", "-e", "-c", line.strip()] for line in cmd[3].splitlines() if line.strip()]
    return [list(cmd)]


_QUIET = frozenset({"-q", "--quiet"})


def _verbose(argv: Sequence[str]) -> list[str]:
    a = list(argv)
    for i, tok in enumerate(a):
        runner = tok == "pytest" and i == 0
        runner |= (
            tok in ("pytest", "unittest") and i >= 2 and a[i - 1] == "-m" and a[i - 2] in _PYTHONS
        )
        if runner:
            return [*a[: i + 1], "-v", *(x for x in a[i + 1 :] if x not in _QUIET)]
    raise ValueError(f"not a pytest or unittest command: {list(argv)}")


def verbose_line(line: Sequence[str]) -> list[str]:
    """One manifest command line with the runner switched to verbose (`-v`, any `-q` dropped), so
    every test's status (passed, skipped, xfail, ...) is printed for the P9 pass check."""
    if len(line) == 4 and list(line[:3]) == ["bash", "-e", "-c"]:
        return ["bash", "-e", "-c", shlex.join(_verbose(shlex.split(line[3])))]
    return _verbose(line)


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
        lines = command_lines(job.failing_command)
        if list(argv) in lines:
            return PolicyDecision(True, "allowed:manifest_command_line")
        if list(argv) in [verbose_line(line) for line in lines]:
            return PolicyDecision(True, "allowed:internal_verbose_manifest_line")
        rule = _executor_rule(argv)
        return PolicyDecision(rule.startswith("allowed:"), rule)
    rule = _agent_rule(argv)
    if rule.startswith("allowed:"):
        return PolicyDecision(True, rule)
    if mode == "audit":
        return PolicyDecision(True, f"audit:{rule}")
    return PolicyDecision(False, rule)
