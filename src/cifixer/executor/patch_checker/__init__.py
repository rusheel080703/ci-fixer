"""Patch-policy checker (SPEC §6.1). Runs inside apply_patch on the cumulative workspace diff."""

from cifixer.executor.patch_checker.rules import (
    CheckContext,
    DiffFile,
    FileChange,
    Violation,
    check_patch,
    diff_paths,
    parse_diff,
)

__all__ = [
    "CheckContext",
    "DiffFile",
    "FileChange",
    "Violation",
    "check_patch",
    "diff_paths",
    "parse_diff",
]
