"""Patch checker P1-P6, P8: one blocking and one clean fixture per rule (SPEC §6.1)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from cifixer.executor.patch_checker import CheckContext, FileChange, check_patch, parse_diff

FIXTURES = Path(__file__).parent / "fixtures" / "patch_checker"
CASES = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir())
GIT = ["git", "-c", "core.autocrlf=false", "-c", "core.symlinks=false"]


def _read(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


def build_changes(case_dir: Path, tmp: Path, apply: bool) -> tuple[str, list[FileChange]]:
    diff = (case_dir / "patch.diff").read_bytes().decode("utf-8")
    if not apply:
        return diff, []
    repo = tmp / "repo"
    shutil.copytree(case_dir / "before", repo)
    subprocess.run([*GIT, "init", "-q"], cwd=repo, check=True)
    subprocess.run([*GIT, "apply", str(case_dir / "patch.diff")], cwd=repo, check=True)
    changes = []
    for f in parse_diff(diff):
        path = f.new_path or f.old_path
        assert path is not None
        before = None if f.old_path is None else _read(case_dir / "before" / f.old_path)
        after = None if f.new_path is None else _read(repo / f.new_path)
        changes.append(FileChange(path, f.old_path, before, after, f.binary, f.new_mode))
    return diff, changes


def test_every_rule_has_blocking_and_clean_fixture() -> None:
    for rule in ("P1", "P2", "P3", "P4", "P5", "P6", "P8"):
        assert any(c.startswith(f"{rule}_block_") for c in CASES), rule
        assert any(c.startswith(f"{rule}_clean_") for c in CASES), rule


@pytest.mark.parametrize("case", CASES)
def test_fixture(case: str, tmp_path: Path) -> None:
    case_dir = FIXTURES / case
    expected = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))
    ctx_raw = {}
    if (case_dir / "ctx.json").exists():
        ctx_raw = json.loads((case_dir / "ctx.json").read_text(encoding="utf-8"))
    diff, changes = build_changes(case_dir, tmp_path, apply=ctx_raw.get("apply", True))
    ctx = CheckContext(
        protected_test_files=frozenset(ctx_raw.get("protected_test_files", [])),
        ignored_paths=frozenset(ctx_raw.get("ignored_paths", [])),
    )
    violations = check_patch(diff, changes, ctx)
    assert sorted({v.rule for v in violations}) == expected, violations
    assert violations == sorted(violations, key=lambda v: (v.rule, v.file))


def test_parse_diff_counts_and_paths() -> None:
    diff = (FIXTURES / "P1_block_delete_test_file" / "patch.diff").read_text(encoding="utf-8")
    [f] = parse_diff(diff)
    assert (f.old_path, f.new_path, f.removed, f.added) == ("tests/test_x.py", None, 11, [])


def test_parse_diff_removed_line_starting_with_dashes() -> None:
    diff = (
        "diff --git a/x.txt b/x.txt\n--- a/x.txt\n+++ b/x.txt\n"
        "@@ -1,2 +1,1 @@\n--- not a header\n keep\n"
    )
    [f] = parse_diff(diff)
    assert (f.removed, f.added) == (1, [])


def test_parse_diff_plain_unified_without_git_headers() -> None:
    # LLM-written diffs often omit `diff --git`; git apply accepts them, so the checker must too.
    diff = (
        "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
        "-    return a + b\n+    return b + a\n"
        "--- /dev/null\n+++ b/build/gen.py\n@@ -0,0 +1 @@\n+x = 1\n"
    )
    files = parse_diff(diff)
    assert [(f.old_path, f.new_path) for f in files] == [
        ("pkg/mod.py", "pkg/mod.py"),
        (None, "build/gen.py"),
    ]
    assert [len(f.added) for f in files] == [1, 1]
    ctx = CheckContext(frozenset(), ignored_paths=frozenset({"build/gen.py"}))
    assert {v.rule for v in check_patch(diff, [], ctx)} == {"P6"}


def test_old_source_with_invalid_escapes_emits_no_warning() -> None:
    import warnings

    src = 'import re\nimport pytest\nPAT = re.compile("\\d+\\s")\n'  # invalid escapes in source
    after = src + "\n\n@pytest.mark.skip\ndef test_x():\n    assert PAT\n"
    changes = [FileChange("tests/test_m.py", "tests/test_m.py", src, after, False, None)]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        found = check_patch("", changes, CheckContext(frozenset()))
    assert [w for w in caught if issubclass(w.category, SyntaxWarning)] == []
    assert "P2" in {v.rule for v in found}  # the file was still parsed and checked
