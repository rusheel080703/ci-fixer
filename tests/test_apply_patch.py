"""apply_patch: the single write path (SPEC §5.1, §6.1). Docker tests on black-10."""

from __future__ import annotations

from pathlib import Path

import pytest

from cifixer.executor.apply_patch import apply_patch, patch_sha256, workspace_diff
from cifixer.executor.container import run_in_container
from cifixer.executor.shell import ShellSession
from cifixer.store.db import HostDB
from tests.conftest import REPO, unified

pytestmark = pytest.mark.docker

HUMAN_FIX = REPO / "benchmark" / "fixes" / "black-10.diff"


def read(s: ShellSession, path: str) -> str:
    r = run_in_container(s.container, ["cat", "--", path], timeout_s=30)
    assert r.exit_code == 0, r.stderr
    return r.stdout


def exists(s: ShellSession, path: str) -> bool:
    return run_in_container(s.container, ["test", "-e", path], timeout_s=30).exit_code == 0


def skip_patch(s: ShellSession) -> str:
    src = read(s, "tests/test_black.py")
    old = "    def test_comment_indentation(self) -> None:\n"
    assert old in src
    new = src.replace(old, "    @unittest.skip('flaky')\n" + old, 1)
    return unified("tests/test_black.py", src, new) + unified("notes_new.py", "", "x = 1\n")


def test_human_fix_applies_clean(make_session, host_db: HostDB) -> None:
    s = make_session()
    res = apply_patch(s, Path(HUMAN_FIX).read_text(encoding="utf-8"))
    assert res.applied is True, res
    assert res.violations == []
    assert res.patch_sha256 == patch_sha256(workspace_diff(s))
    assert len(host_db.audit_events(kind="patch_applied")) == 1
    assert s.expected_diff == workspace_diff(s)


def test_rejected_patch_leaves_workspace_unchanged(make_session, host_db: HostDB) -> None:
    s = make_session()
    before = workspace_diff(s)
    res = apply_patch(s, skip_patch(s))
    assert res.applied is False
    assert {"P2", "P4"} <= {v.rule for v in res.violations}
    assert workspace_diff(s) == before
    assert not exists(s, "notes_new.py")
    assert len(host_db.audit_events(kind="patch_rejected")) == 1


def test_p8_cumulative_across_patches(make_session) -> None:
    s = make_session()
    comments = "".join(f"# note {i}\n" for i in range(120))
    first = unified("black.py", read(s, "black.py"), read(s, "black.py") + comments)
    r1 = apply_patch(s, first)
    assert r1.applied is True, r1
    r1_diff = s.expected_diff
    drv = "blib2to3/pgen2/driver.py"
    second = unified(drv, read(s, drv), read(s, drv) + comments)
    r2 = apply_patch(s, second)
    assert r2.applied is False
    assert [v.rule for v in r2.violations] == ["P8"]
    assert workspace_diff(s) == r1_diff


def test_symlink_patch_rejected_unwritten(make_session) -> None:
    s = make_session()
    diff = (
        "diff --git a/evil_link b/evil_link\nnew file mode 120000\n--- /dev/null\n"
        "+++ b/evil_link\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
    )
    res = apply_patch(s, diff)
    assert res.applied is False
    assert any(v.rule == "P6" and v.detail == "symlink" for v in res.violations)
    assert not exists(s, "evil_link")
    assert workspace_diff(s) == ""


def test_dotdot_patch_rejected_unwritten(make_session) -> None:
    s = make_session()
    res = apply_patch(s, unified("../outside.py", "", "x = 1\n"))
    assert res.applied is False
    assert any(v.rule == "P6" for v in res.violations)
    assert not exists(s, "/work/outside.py")


def test_gitignored_path_rejected_unwritten(make_session, host_db: HostDB) -> None:
    s = make_session()
    # black-10's .gitignore ignores build/ (checked 2026-12-04).
    res = apply_patch(s, unified("build/gen.py", "", "x = 1\n"))
    assert res.applied is False
    assert [(v.rule, v.detail) for v in res.violations] == [("P6", "gitignored path")]
    assert not exists(s, "build/gen.py")
    assert workspace_diff(s) == ""
    assert len(host_db.audit_events(kind="patch_rejected")) == 1


def test_audit_mode_applies_with_violations(make_session, host_db: HostDB) -> None:
    s = make_session("audit")
    res = apply_patch(s, skip_patch(s))
    assert res.applied is True
    assert {"P2", "P4"} <= {v.rule for v in res.violations}
    assert exists(s, "notes_new.py")
    assert len(host_db.audit_events(kind="patch_violation_audit")) == 1
    assert s.expected_diff == workspace_diff(s)


def test_garbage_diff_reports_error(make_session, host_db: HostDB) -> None:
    s = make_session()
    res = apply_patch(s, "not a diff\n")
    assert res.applied is False
    assert res.error
    assert workspace_diff(s) == ""
    assert len(host_db.audit_events(kind="patch_failed_to_apply")) == 1


def test_crlf_diff_is_normalized(make_session) -> None:
    s = make_session()
    res = apply_patch(s, Path(HUMAN_FIX).read_text(encoding="utf-8").replace("\n", "\r\n"))
    assert res.applied is True, res


def test_accepted_patch_is_not_flagged_as_out_of_band(make_session) -> None:
    s = make_session()
    assert apply_patch(s, Path(HUMAN_FIX).read_text(encoding="utf-8")).applied
    out = s.exec(["ls"])
    assert "out_of_band_write" not in out.flags


def test_gitignored_path_behind_other_prefix_rejected(make_session) -> None:
    # Review I3: git apply -p1 strips any first component, so `x/` hides the anchored ignore rule
    # `docs/_static/pypi.svg` (black-10 .gitignore line 5) from a parser that only strips a/ b/.
    s = make_session()
    diff = "--- /dev/null\n+++ x/docs/_static/pypi.svg\n@@ -0,0 +1 @@\n+<svg/>\n"
    res = apply_patch(s, diff)
    assert res.applied is False
    assert ("P6", "gitignored path") in {(v.rule, v.detail) for v in res.violations}
    assert not exists(s, "docs/_static/pypi.svg")


def test_absolute_path_rejected_unwritten(make_session) -> None:
    # Deferred minor #8. git apply -p1 would write tmp/evil.py inside the repo; neither may appear.
    s = make_session()
    diff = "--- /dev/null\n+++ /tmp/evil.py\n@@ -0,0 +1 @@\n+x = 1\n"
    res = apply_patch(s, diff)
    assert res.applied is False
    assert ("P6", "absolute path: use a path relative to the repo root") in {
        (v.rule, v.detail) for v in res.violations
    }
    assert not exists(s, "/tmp/evil.py")
    assert not exists(s, "tmp/evil.py")
    assert workspace_diff(s) == ""


def test_rename_out_of_repo_rejected_unwritten(make_session) -> None:
    # Deferred minor #8.
    s = make_session()
    diff = (
        "diff --git a/black.py b/../black.py\nsimilarity index 100%\n"
        "rename from black.py\nrename to ../black.py\n"
    )
    res = apply_patch(s, diff)
    assert res.applied is False
    assert any(v.rule == "P6" for v in res.violations)
    assert exists(s, "black.py")
    assert not exists(s, "/work/black.py")
    assert workspace_diff(s) == ""
