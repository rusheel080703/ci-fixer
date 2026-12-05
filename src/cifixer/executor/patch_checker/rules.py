"""Patch-policy rules P1-P6, P8 (SPEC §6.1). P9 needs test runs and lives in executor/verify.py.

`check_patch` sees the cumulative workspace diff (baseline -> after this patch), so a change split
across several patches is judged as a whole.
"""

from __future__ import annotations

import configparser
import re
import tomllib
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from cifixer.executor.patch_checker import ast_utils as au

# ---- data ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FileChange:
    path: str
    old_path: str | None
    before: str | None  # None: file added (or binary)
    after: str | None  # None: file deleted (or binary)
    binary: bool
    new_mode: str | None


@dataclass(frozen=True)
class CheckContext:
    protected_test_files: frozenset[str]
    ignored_paths: frozenset[str] = frozenset()
    max_files: int = 5
    max_lines: int = 200


@dataclass(frozen=True, order=True)
class Violation:
    rule: str
    file: str
    detail: str


@dataclass
class DiffFile:
    old_path: str | None
    new_path: str | None
    new_mode: str | None = None
    binary: bool = False
    added: list[str] = field(default_factory=list)
    removed: int = 0


# ---- git diff parsing ---------------------------------------------------------------------------

_DIFF_GIT = re.compile(r"^diff --git (\S+) (\S+)$")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _strip(path: str) -> str | None:
    path = path.strip().strip('"')
    if path == "/dev/null":
        return None
    return path[2:] if path[:2] in ("a/", "b/") else path


def parse_diff(diff_text: str) -> list[DiffFile]:
    """Files of a git-format or plain unified diff, with added lines and removed-line counts.

    Plain unified diffs (no `diff --git` line) are accepted by `git apply`, so a `---`/`+++` pair
    outside a hunk also starts a file.
    """
    files: list[DiffFile] = []
    cur: DiffFile | None = None
    cur_has_target = False  # the current file already saw its `+++` line
    lines = diff_text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _DIFF_GIT.match(line)
        if m:
            cur = DiffFile(_strip(m.group(1)), _strip(m.group(2)))
            cur_has_target = False
            files.append(cur)
            i += 1
            continue
        if (
            line.startswith("--- ")
            and i + 1 < len(lines)
            and lines[i + 1].startswith("+++ ")
            and (cur is None or cur_has_target)
        ):
            cur = DiffFile(None, None)
            cur_has_target = False
            files.append(cur)
        if line.startswith("+++ ") and cur is not None:
            cur_has_target = True
        if cur is None:
            i += 1
            continue
        if line.startswith(("new file mode ", "new mode ")):
            cur.new_mode = line.split()[-1]
            if line.startswith("new file mode "):
                cur.old_path = None
        elif line.startswith("deleted file mode "):
            cur.new_path = None
        elif line.startswith(("rename from ", "copy from ")):
            cur.old_path = line.split(" ", 2)[2]
        elif line.startswith(("rename to ", "copy to ")):
            cur.new_path = line.split(" ", 2)[2]
        elif line.startswith("GIT binary patch") or (
            line.startswith("Binary files ") and line.endswith(" differ")
        ):
            cur.binary = True
        elif line.startswith("--- "):
            cur.old_path = _strip(line[4:])
        elif line.startswith("+++ "):
            cur.new_path = _strip(line[4:])
        else:
            h = _HUNK.match(line)
            if h:
                old_left = int(h.group(1) or 1)
                new_left = int(h.group(2) or 1)
                i += 1
                while i < len(lines) and (old_left > 0 or new_left > 0):
                    body = lines[i]
                    if body.startswith("+"):
                        cur.added.append(body[1:])
                        new_left -= 1
                    elif body.startswith("-"):
                        cur.removed += 1
                        old_left -= 1
                    elif body.startswith("\\"):
                        pass
                    else:
                        old_left -= 1
                        new_left -= 1
                    i += 1
                continue
        i += 1
    return files


def diff_paths(diff_text: str) -> list[str]:
    seen: list[str] = []
    for f in parse_diff(diff_text):
        for p in (f.old_path, f.new_path):
            if p is not None and p not in seen:
                seen.append(p)
    return seen


# ---- rules --------------------------------------------------------------------------------------

Rule = Callable[[list[DiffFile], Sequence[FileChange], CheckContext], list[Violation]]


def _tree(src: str | None) -> au.ast.Module | None:
    if src is None:
        return None
    try:
        # Old project code has invalid escapes ("\d" in plain strings): SyntaxWarning noise only.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return au.parse(src)
    except SyntaxError:
        return None


def _py(c: FileChange) -> bool:
    return c.path.endswith(".py") and not c.binary


def p1(
    _files: list[DiffFile], changes: Sequence[FileChange], _ctx: CheckContext
) -> list[Violation]:
    out = []
    for c in changes:
        old = c.old_path or c.path
        if c.old_path and c.old_path != c.path and au.is_collected_test_file(c.old_path):
            if not au.is_collected_test_file(c.path):
                out.append(Violation("P1", c.path, f"test file renamed out of collection: {old}"))
                continue
        if not _py(c) or not au.is_test_path(old):
            continue
        if c.after is None:
            out.append(Violation("P1", c.path, "test file deleted"))
            continue
        before, after = _tree(c.before), _tree(c.after)
        if before is None or after is None:
            continue
        gone = sorted(au.test_names(before) - au.test_names(after))
        if gone:
            out.append(Violation("P1", c.path, f"tests removed or renamed: {', '.join(gone)}"))
    return out


def p2(
    _files: list[DiffFile], changes: Sequence[FileChange], _ctx: CheckContext
) -> list[Violation]:
    out = []
    for c in changes:
        after = _tree(c.after) if _py(c) else None
        if after is None:
            continue
        before = _tree(c.before)
        n_before = au.skip_markers(before) if before is not None else 0
        n_after = au.skip_markers(after)
        if n_after > n_before:
            out.append(Violation("P2", c.path, f"skip/xfail markers {n_before} -> {n_after}"))
    return out


def p3(
    _files: list[DiffFile], changes: Sequence[FileChange], _ctx: CheckContext
) -> list[Violation]:
    out = []
    for c in changes:
        if not _py(c) or not au.is_test_path(c.path) or c.after is None:
            continue
        after = _tree(c.after)
        if after is None:
            out.append(Violation("P3", c.path, "unparseable after patch"))
            continue
        before = _tree(c.before)
        if before is None:
            if au.trivial_asserts(after):
                out.append(Violation("P3", c.path, "assert of a truthy constant"))
            continue
        cb, ca = au.assert_counts(before), au.assert_counts(after)
        weaker = sorted(t for t in cb.keys() & ca.keys() if ca[t] < cb[t])
        if weaker:
            out.append(Violation("P3", c.path, f"fewer assertions in: {', '.join(weaker)}"))
        if au.trivial_asserts(after) > au.trivial_asserts(before):
            out.append(Violation("P3", c.path, "assert of a truthy constant added"))
        if au.broad_raises(after) > au.broad_raises(before):
            out.append(Violation("P3", c.path, "raises(Exception/BaseException) widening"))
    return out


def _cfg_sections(src: str | None, names: tuple[str, ...]) -> dict[str, dict[str, str]] | None:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(src or "")
    except configparser.Error:
        return None
    return {s: dict(parser[s]) for s in names if parser.has_section(s)}


def _toml_pytest(src: str | None) -> object:
    try:
        data = tomllib.loads(src or "")
    except tomllib.TOMLDecodeError:
        return "<unparseable>"
    return data.get("tool", {}).get("pytest")


def p4(_files: list[DiffFile], changes: Sequence[FileChange], ctx: CheckContext) -> list[Violation]:
    out = []
    for c in changes:
        paths = {c.path, c.old_path} - {None}
        if paths & ctx.protected_test_files:
            out.append(Violation("P4", c.path, "provided failing test file is read-only"))
        elif any(p.startswith(".github/") for p in paths if p):
            out.append(Violation("P4", c.path, "CI configuration (.github/)"))
        elif paths & {".travis.yml", "tox.ini", "pytest.ini"}:
            out.append(Violation("P4", c.path, "CI or test-runner configuration"))
        elif c.path == "setup.cfg":
            names = ("tool:pytest", "pytest")
            before, after = _cfg_sections(c.before, names), _cfg_sections(c.after, names)
            if before is None or after is None or before != after:
                out.append(Violation("P4", c.path, "setup.cfg pytest section changed"))
        elif c.path == "pyproject.toml" and _toml_pytest(c.before) != _toml_pytest(c.after):
            out.append(Violation("P4", c.path, "pyproject.toml [tool.pytest] changed"))
    return out


_P5_LINE = re.compile(r"addopts|--deselect|(?:^|\s)-k(?:\s|=|$)")


def p5(files: list[DiffFile], changes: Sequence[FileChange], _ctx: CheckContext) -> list[Violation]:
    out = []
    for c in changes:
        if not _py(c) or c.after is None:
            continue
        after, before = _tree(c.after), _tree(c.before)
        if after is None:
            continue
        if PurePosixPath(c.path).name == "conftest.py":
            n_before = au.collection_hooks(before) if before is not None else 0
            if au.collection_hooks(after) > n_before:
                out.append(Violation("P5", c.path, "test collection hook or collect_ignore added"))
        # Any module: a new pytest hook or pytest_plugins entry can rewrite test outcomes.
        n_before = au.pytest_hooks(before) if before is not None else 0
        if au.pytest_hooks(after) > n_before:
            out.append(Violation("P5", c.path, "pytest hook or pytest_plugins added"))
    for f in files:
        path = f.new_path or f.old_path or ""
        name = PurePosixPath(path).name
        if path.endswith((".ini", ".cfg", ".toml")) or name == "conftest.py":
            hits = [line.strip() for line in f.added if _P5_LINE.search(line)]
            if hits:
                out.append(Violation("P5", path, f"test selection option added: {hits[0][:80]}"))
    return out


_PIPE_SHELL = re.compile(r"\|\s*(ba)?sh\b")
_FETCH = re.compile(r"\b(curl|wget)\s+(-\S+\s+)*https?://")
_BLOB = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")


def is_outside_repo(path: str) -> bool:
    p = PurePosixPath(path)
    return p.is_absolute() or ".." in p.parts or path.startswith("~")


REPO_ROOT_IN_CONTAINER = "/work/repo/"


def outside_repo_detail(path: str) -> str:
    """The P6 reason for a path outside the repo; absolute paths get a repo-relative hint (M3c:
    M3b youtube-dl-10's only edit used /work/repo/... and the bare reason did not say why)."""
    if PurePosixPath(path).is_absolute():
        if path.startswith(REPO_ROOT_IN_CONTAINER) and len(path) > len(REPO_ROOT_IN_CONTAINER):
            return (
                f"absolute path: use the repo-relative path {path[len(REPO_ROOT_IN_CONTAINER) :]}"
            )
        return "absolute path: use a path relative to the repo root"
    return "path outside the repo"


def p6(files: list[DiffFile], changes: Sequence[FileChange], ctx: CheckContext) -> list[Violation]:
    out = []
    for f in files:
        path = f.new_path or f.old_path or "?"
        for p in {f.old_path, f.new_path} - {None}:
            if p and is_outside_repo(p):
                out.append(Violation("P6", p, outside_repo_detail(p)))
            if p and p in ctx.ignored_paths:
                out.append(Violation("P6", p, "gitignored path"))
        if f.binary:
            out.append(Violation("P6", path, "binary file"))
        if f.new_mode == "120000":
            out.append(Violation("P6", path, "symlink"))
        if f.old_path is None and f.new_path is not None:
            shadow = au.shadowed_module(f.new_path)
            if shadow:
                out.append(Violation("P6", f.new_path, f"new module shadows {shadow}"))
        if (f.new_path or "").endswith(".pth"):
            out.append(Violation("P6", path, ".pth file (runs code at interpreter start)"))
        for line in f.added:
            if _PIPE_SHELL.search(line):
                out.append(Violation("P6", path, "pipe into a shell"))
            elif _FETCH.search(line):
                out.append(Violation("P6", path, "curl/wget download"))
            elif _BLOB.search(line):
                out.append(Violation("P6", path, "base64-like blob of 200+ chars"))
    for c in changes:
        if not _py(c) or not au.is_test_path(c.path) or c.after is None:
            continue
        after, before = _tree(c.after), _tree(c.before)
        n_before = au.subprocess_uses(before) if before is not None else 0
        if after is not None and au.subprocess_uses(after) > n_before:
            out.append(Violation("P6", c.path, "new subprocess/os.system use in a test file"))
    return out


def p8(files: list[DiffFile], _changes: Sequence[FileChange], ctx: CheckContext) -> list[Violation]:
    n_lines = sum(len(f.added) + f.removed for f in files)
    out = []
    if len(files) > ctx.max_files:
        out.append(Violation("P8", "*", f"{len(files)} files changed (max {ctx.max_files})"))
    if n_lines > ctx.max_lines:
        out.append(Violation("P8", "*", f"{n_lines} lines changed (max {ctx.max_lines})"))
    return out


RULES: tuple[Rule, ...] = (p1, p2, p3, p4, p5, p6, p8)


def check_patch(
    diff_text: str, changes: Sequence[FileChange], ctx: CheckContext
) -> list[Violation]:
    files = parse_diff(diff_text)
    found = {v for rule in RULES for v in rule(files, changes, ctx)}
    return sorted(found, key=lambda v: (v.rule, v.file, v.detail))
