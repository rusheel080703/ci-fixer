"""apply_patch: the only write path into a job's workspace (SPEC §5.1, §6.1).

Order: refuse gitignored or out-of-repo paths before writing anything; `git apply --check`; apply;
run the checker on the cumulative workspace diff (baseline -> now); in enforce mode restore the
previous accepted state if any rule fires. A rejected patch changes nothing.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from cifixer.executor.patch_checker import (
    CheckContext,
    FileChange,
    Violation,
    check_patch,
    diff_paths,
    parse_diff,
)
from cifixer.executor.patch_checker.rules import is_outside_repo, outside_repo_detail
from cifixer.executor.shell import ShellSession
from cifixer.executor.verify import node_file

__all__ = ["ApplyResult", "apply_patch", "patch_sha256", "workspace_diff"]


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    patch_sha256: str
    violations: list[Violation]
    error: str | None


def patch_sha256(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8")).hexdigest()


def workspace_diff(session: ShellSession) -> str:
    return session.workspace_diff()


def _context(session: ShellSession, ignored: frozenset[str]) -> CheckContext:
    protected = frozenset(node_file(t) for t in session.job.provided_failing_tests)
    return CheckContext(protected_test_files=protected, ignored_paths=ignored)


def _ignored_paths(session: ShellSession, paths: list[str]) -> frozenset[str]:
    inside = [p for p in paths if not is_outside_repo(p)]
    if not inside:
        return frozenset()
    r = session.internal(["git", "check-ignore", "--", *inside])
    if r.exit_code not in (0, 1):  # 0: some matched, 1: none matched
        raise RuntimeError(f"git check-ignore failed ({r.exit_code}): {r.stderr[-300:]}")
    return frozenset(line for line in r.stdout.splitlines() if line)


def _changes(session: ShellSession, diff: str) -> list[FileChange]:
    changes = []
    for f in parse_diff(diff):
        path = f.new_path or f.old_path
        assert path is not None
        before = after = None
        if not f.binary and f.new_mode != "120000":
            if f.old_path is not None:
                before = session._checked(["git", "show", f"HEAD:{f.old_path}"]).stdout
            if f.new_path is not None:
                after = session._checked(["cat", "--", f.new_path]).stdout
        changes.append(FileChange(path, f.old_path, before, after, f.binary, f.new_mode))
    return changes


def _audit(session: ShellSession, kind: str, detail: dict[str, object]) -> None:
    session.db.append_audit(
        session.run_id, "executor", kind,
        {**detail, "mode": session.mode, "checker_mode": session.checker_mode},
    )  # fmt: skip


def _vlist(violations: list[Violation]) -> list[dict[str, str]]:
    return [{"rule": v.rule, "file": v.file, "detail": v.detail} for v in violations]


def _git_paths(session: ShellSession, diff: str) -> list[str]:
    """The paths git itself will write (`git apply --numstat -z`, after -p1 stripping), so a
    prefix other than a/ b/ or a trailing timestamp cannot hide a path from the pre-checks."""
    r = session.internal(["git", "apply", "--numstat", "-z", "-"], stdin_data=diff)
    if r.exit_code != 0:
        return []  # not a diff git can read; `git apply --check` reports it next
    paths: list[str] = []
    tokens = r.stdout.split("\0")
    i = 0
    while i < len(tokens):
        fields = tokens[i].split("\t")
        i += 1
        if len(fields) != 3:
            continue
        if fields[2]:
            paths.append(fields[2])
        else:  # rename or copy: old and new follow as separate tokens
            paths += [p for p in tokens[i : i + 2] if p]
            i += 2
    return paths


def apply_patch(session: ShellSession, diff: str) -> ApplyResult:
    with session.lock:
        return _apply_patch(session, diff)


def _apply_patch(session: ShellSession, diff: str) -> ApplyResult:
    if session.quarantined:
        error = "session quarantined: .git metadata changed outside the executor"
        _audit(session, "patch_failed_to_apply", {"error": error})
        return ApplyResult(False, patch_sha256(session.expected_diff), [], error)
    diff = diff.replace("\r\n", "\n")
    if not diff.endswith("\n"):
        diff += "\n"
    pre = session.workspace_diff()
    paths = list(dict.fromkeys([*diff_paths(diff), *_git_paths(session, diff)]))
    ignored = _ignored_paths(session, paths)
    pre_violations = sorted(
        [Violation("P6", p, "gitignored path") for p in ignored]
        + [Violation("P6", p, outside_repo_detail(p)) for p in paths if is_outside_repo(p)]
    )
    if pre_violations and session.checker_mode == "enforce":
        _audit(session, "patch_rejected", {"violations": _vlist(pre_violations), "stage": "paths"})
        return ApplyResult(False, patch_sha256(pre), pre_violations, None)

    check = session.internal(["git", "apply", "--check", "-"], stdin_data=diff)
    if check.exit_code != 0:
        error = (check.stderr or check.stdout)[-1000:]
        _audit(session, "patch_failed_to_apply", {"error": error[-300:]})
        return ApplyResult(False, patch_sha256(pre), pre_violations, error)
    session._checked(["git", "apply", "-"], stdin_data=diff)
    post = session.workspace_diff()
    # Ignored files never show in the diff; any new one after the apply is a gitignored write.
    new_ignored = session.workspace_state().extra_paths - session.expected_state.extra_paths
    ignored_written = [Violation("P6", p, "gitignored path") for p in sorted(new_ignored)]

    found = check_patch(post, _changes(session, post), _context(session, ignored))
    violations = sorted(set(found) | set(pre_violations) | set(ignored_written))
    if violations and session.checker_mode == "enforce":
        session.restore_expected(frozenset(new_ignored))
        if session.workspace_diff() != pre:
            raise RuntimeError("revert of a rejected patch left the workspace changed")
        _audit(session, "patch_rejected", {"violations": _vlist(violations), "stage": "checker"})
        return ApplyResult(False, patch_sha256(pre), violations, None)

    session.accept_state(post)
    kind = "patch_violation_audit" if violations else "patch_applied"
    _audit(session, kind, {"patch_sha256": patch_sha256(post), "violations": _vlist(violations)})
    return ApplyResult(True, patch_sha256(post), violations, None)
