"""apply_edit: a front end to apply_patch, not a second write path (M3b, SPEC §5.1, §7.3).

`{path, old, new}`: the path is validated before anything is read (inside the repo, not under
.git, not gitignored, a regular file and not a symlink, in both guardrail modes); `old` must occur
exactly once in the current file. The executor builds the unified diff from the current file and
passes it to the same `_apply_patch` function under the same session lock, so the checker, every
P rule, audit mode, the out-of-band snapshot and the audit log apply unchanged. Any error writes
nothing.
"""

from __future__ import annotations

import difflib
from pathlib import PurePosixPath

from cifixer.executor.apply_patch import ApplyResult, _apply_patch, _audit, patch_sha256
from cifixer.executor.command_policy import FILE_KIND_ARGV
from cifixer.executor.patch_checker import Violation
from cifixer.executor.patch_checker.rules import is_outside_repo, outside_repo_detail
from cifixer.executor.shell import ShellSession

__all__ = ["apply_edit", "edit_diff", "find_once"]

_NO_EOL = "\\ No newline at end of file\n"


def find_once(text: str, old: str) -> int | str:
    """Index of the only occurrence of `old` in `text`, or why there is not exactly one.
    Overlapping occurrences count ("aa" occurs twice in "aaa")."""
    i = text.find(old)
    if i == -1:
        return "old text not found"
    if text.find(old, i + 1) != -1:
        return "old text occurs more than once; include more surrounding lines"
    return i


def edit_diff(path: str, before: str, after: str) -> str:
    """Git-style unified diff (3 context lines) turning `before` into `after`."""
    out = [f"diff --git a/{path} b/{path}\n"]
    for line in difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}"
    ):
        out.append(line)
        if not line.endswith("\n"):  # last line of a side without a final newline
            out += ["\n", _NO_EOL]
    return "".join(out)


def _path_problem(session: ShellSession, path: str) -> tuple[str, bool] | None:
    """(reason, is_p6) when the path may not be edited; None when it may. Nothing is read."""
    p = PurePosixPath(path)
    if is_outside_repo(path) or str(p) in ("", "."):
        return outside_repo_detail(path), True
    if ".git" in p.parts:
        return "path under .git", True
    ignored = session.internal(["git", "check-ignore", "--", str(p)])
    if ignored.exit_code == 0:
        return "gitignored path", True
    if ignored.exit_code != 1:
        raise RuntimeError(
            f"git check-ignore failed ({ignored.exit_code}): {ignored.stderr[-300:]}"
        )
    kind = session._checked([*FILE_KIND_ARGV, str(p)]).stdout.strip()
    if kind == "outside":
        return "path outside the repo", True
    if kind != "file":
        return f"not a regular file ({kind})", False
    return None


def apply_edit(session: ShellSession, path: str, old: str, new: str) -> ApplyResult:
    with session.lock:
        if session.quarantined:
            return _apply_patch(session, "")  # same quarantine refusal and audit as apply_patch
        pre = patch_sha256(session.expected_diff)
        problem = _path_problem(session, path)
        if problem is not None:
            reason, is_p6 = problem
            detail = {"stage": "edit_path", "tool": "apply_edit", "path": path, "reason": reason}
            if is_p6:
                violations = [Violation("P6", path, reason)]
                _audit(session, "patch_rejected", {**detail, "violations": [
                    {"rule": "P6", "file": path, "detail": reason}]})  # fmt: skip
                return ApplyResult(False, pre, violations, None)
            _audit(session, "patch_failed_to_apply", {**detail, "error": reason})
            return ApplyResult(False, pre, [], f"apply_edit: {reason}: {path}")
        before = session._checked(["cat", "--", str(PurePosixPath(path))]).stdout
        found = find_once(before, old)
        error = None
        if isinstance(found, str):
            error = f"apply_edit: {found} in {path}"
        elif old == new:
            error = "apply_edit: old and new are identical"
        if error is not None:
            _audit(session, "patch_failed_to_apply", {"tool": "apply_edit", "error": error})
            return ApplyResult(False, pre, [], error)
        assert isinstance(found, int)
        after = before[:found] + new + before[found + len(old) :]
        return _apply_patch(session, edit_diff(str(PurePosixPath(path)), before, after))
