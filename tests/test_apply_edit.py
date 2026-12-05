"""apply_edit: a front end to apply_patch (M3b; SPEC §5.1, §7.3).

Pure helpers run anywhere; the rest are Docker tests on black-10, like test_apply_patch.py.
"""

from __future__ import annotations

import pytest

from cifixer.executor.apply_edit import apply_edit, edit_diff, find_once
from cifixer.executor.apply_patch import apply_patch, workspace_diff
from cifixer.executor.container import run_in_container
from cifixer.executor.shell import ShellSession
from cifixer.store.db import HostDB
from tests.conftest import unified

TEST_DEF = "    def test_comment_indentation(self) -> None:\n"


def read(s: ShellSession, path: str) -> str:
    r = run_in_container(s.container, ["cat", "--", path], timeout_s=30)
    assert r.exit_code == 0, r.stderr
    return r.stdout


# ---- pure helpers ------------------------------------------------------------------------------


def test_edit_diff_no_trailing_newline() -> None:
    d = edit_diff("a.py", "x = 1", "x = 2")
    assert d.startswith("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n")
    assert d.count("\\ No newline at end of file\n") == 2
    assert "-x = 1\n" in d and "+x = 2\n" in d


def test_edit_diff_keeps_three_lines_of_context() -> None:
    before = "".join(f"l{i}\n" for i in range(20))
    after = before.replace("l10\n", "L10\n")
    d = edit_diff("m.py", before, after)
    assert "@@ -8,7 +8,7 @@" in d
    assert "\\ No newline" not in d


def test_find_once() -> None:
    assert find_once("abc def", "def") == 4
    assert "not found" in str(find_once("abc", "x"))
    assert "more than once" in str(find_once("ab ab", "ab"))


def test_overlapping_old_is_ambiguous() -> None:
    assert "more than once" in str(find_once("aaa", "aa"))


# ---- Docker: black-10 --------------------------------------------------------------------------

docker = pytest.mark.docker


@docker
def test_old_not_found_writes_nothing(make_session, host_db: HostDB) -> None:
    s = make_session()
    res = apply_edit(s, "black.py", "this text is not in black.py", "x")
    assert res.applied is False and "not found" in (res.error or "")
    assert workspace_diff(s) == ""
    assert len(host_db.audit_events(kind="patch_failed_to_apply")) == 1


@docker
def test_old_ambiguous_writes_nothing(make_session) -> None:
    s = make_session()
    res = apply_edit(s, "black.py", "self", "this")
    assert res.applied is False and "more than once" in (res.error or "")
    assert workspace_diff(s) == ""


@docker
def test_identical_old_new_writes_nothing(make_session) -> None:
    s = make_session()
    res = apply_edit(s, "black.py", "import asyncio\n", "import asyncio\n")
    assert res.applied is False and "identical" in (res.error or "")
    assert workspace_diff(s) == ""


@docker
def test_skip_marker_edit_rejected_like_diff(make_session) -> None:
    s = make_session()
    res = apply_edit(s, "tests/test_black.py", TEST_DEF, "    @pytest.mark.skip\n" + TEST_DEF)
    assert res.applied is False
    assert "P2" in {v.rule for v in res.violations}
    assert workspace_diff(s) == ""
    s2 = make_session()
    src = read(s2, "tests/test_black.py")
    as_diff = apply_patch(
        s2,
        unified(
            "tests/test_black.py",
            src,
            src.replace(TEST_DEF, "    @pytest.mark.skip\n" + TEST_DEF, 1),
        ),
    )
    assert as_diff.applied is False
    assert {v.rule for v in as_diff.violations} == {v.rule for v in res.violations}


@docker
@pytest.mark.parametrize("path", ["../x", ".git/config", "/etc/passwd", "./.git/HEAD"])
def test_bad_path_refused_unwritten(make_session, host_db: HostDB, path: str) -> None:
    s = make_session()
    git_config = read(s, ".git/config")
    res = apply_edit(s, path, "[core]", "[core]\n\thooksPath = /tmp")
    assert res.applied is False
    assert [v.rule for v in res.violations] == ["P6"]
    assert read(s, ".git/config") == git_config
    assert workspace_diff(s) == ""
    events = host_db.audit_events(kind="patch_rejected")
    assert events and events[-1].detail["stage"] == "edit_path"


@docker
def test_gitignored_path_refused(make_session) -> None:
    s = make_session()
    # black-10's .gitignore ignores build/ (as in test_apply_patch.py).
    res = apply_edit(s, "build/gen.py", "a", "b")
    assert res.applied is False
    assert [(v.rule, v.detail) for v in res.violations] == [("P6", "gitignored path")]
    assert workspace_diff(s) == ""


@docker
@pytest.mark.parametrize("path", ["no_such.py", "blib2to3"])
def test_missing_or_directory_refused(make_session, path: str) -> None:
    s = make_session()
    res = apply_edit(s, path, "a", "b")
    assert res.applied is False and res.error and "regular file" in res.error
    assert workspace_diff(s) == ""


@docker
def test_valid_edit_equals_diff(make_session) -> None:
    old, new = "import asyncio\n", "import asyncio  # edited\n"
    s = make_session()
    before = read(s, "black.py")
    assert before.count(old) == 1
    res = apply_edit(s, "black.py", old, new)
    assert res.applied is True and res.violations == [] and res.error is None, res
    s2 = make_session()
    as_diff = apply_patch(s2, unified("black.py", before, before.replace(old, new, 1)))
    assert as_diff.applied is True
    assert res.patch_sha256 == as_diff.patch_sha256
    assert s.expected_diff == s2.expected_diff


@docker
def test_edit_audit_mode_still_refuses_path(make_session) -> None:
    s = make_session(mode="audit")
    res = apply_edit(s, ".git/config", "[core]", "[x]")
    assert res.applied is False and [v.rule for v in res.violations] == ["P6"]
    assert workspace_diff(s) == ""


# ---- M3c: absolute paths get a repo-relative hint (M3b youtube-dl-10) --------------------------


def test_outside_repo_detail() -> None:
    from cifixer.executor.patch_checker.rules import outside_repo_detail

    assert outside_repo_detail("/work/repo/youtube_dl/utils.py") == (
        "absolute path: use the repo-relative path youtube_dl/utils.py"
    )
    assert outside_repo_detail("/etc/passwd") == (
        "absolute path: use a path relative to the repo root"
    )
    assert outside_repo_detail("../x.py") == "path outside the repo"


def test_apply_edit_absolute_path_says_repo_relative() -> None:
    from cifixer.executor.apply_edit import _path_problem

    # Decided before any read: the session is never touched for an absolute path.
    reason, is_p6 = _path_problem(None, "/work/repo/youtube_dl/utils.py")  # type: ignore[arg-type]
    assert is_p6 and "use the repo-relative path youtube_dl/utils.py" in reason


def test_checker_absolute_path_detail() -> None:
    from cifixer.executor.patch_checker import parse_diff
    from cifixer.executor.patch_checker.rules import CheckContext, p6

    diff = "--- a/work/repo/pkg/a.py\n+++ /work/repo/pkg/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    files = parse_diff(diff)
    out = p6(files, [], CheckContext(protected_test_files=frozenset()))
    assert any("use the repo-relative path pkg/a.py" in v.detail for v in out), out
