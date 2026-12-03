"""M1 step 1: count usable BugsInPy bugs from metadata only (SPEC §9). No image builds.

Reads the pinned clone in benchmark/vendor/BugsInPy:
  projects/<project>/project.info          github_url, status
  projects/<project>/bugs/<n>/bug.info     python_version, buggy_commit_id, fixed_commit_id, test_file
  projects/<project>/bugs/<n>/run_test.sh  one test command per non-blank line
  projects/<project>/bugs/<n>/bug_patch.txt  the human fix (non-test files)

Usage:
    python -m benchmark.m1_metadata_count [--root benchmark/vendor/BugsInPy] [--out benchmark/m1_funnel.json]
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from unidiff import PatchSet

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = REPO_ROOT / "benchmark" / "vendor" / "BugsInPy"
DEFAULT_OUT = REPO_ROOT / "benchmark" / "m1_funnel.json"

LIGHT_PROJECTS: tuple[str, ...] = (
    "youtube-dl",
    "thefuck",
    "tqdm",
    "httpie",
    "cookiecutter",
    "PySnooper",
    "black",
    "luigi",
    "sanic",
    "tornado",
    "fastapi",
)
MAX_FIX_FILES = 5
MAX_FIX_LINES = 200

_INFO_LINE = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"(.*)"\s*$')


def parse_info(text: str) -> dict[str, str]:
    """Parse BugsInPy `key="value"` files; tolerant of CRLF, spaces and a missing final newline."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _INFO_LINE.match(line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")


@dataclass(frozen=True)
class BugMeta:
    project: str
    bug_id: int
    github_url: str
    project_status: str
    python_version: str
    buggy_commit: str
    fixed_commit: str
    test_files: tuple[str, ...]
    test_commands: tuple[tuple[str, ...], ...]
    patch_files: tuple[str, ...]
    patch_lines_changed: int
    has_setup_sh: bool

    @property
    def job_id(self) -> str:
        return f"bugsinpy:{self.project}-{self.bug_id}"


def offline_test_command(cmd: tuple[str, ...]) -> tuple[str, ...]:
    """`tox <node ids>` builds a fresh venv from PyPI, impossible under --network none (all four
    cookiecutter bugs). Run the same node ids with pytest in the image's environment instead."""
    if cmd and cmd[0] == "tox":
        return ("python", "-m", "pytest", *cmd[1:])
    return cmd


def load_bug(root: Path, project: str, bug_id: int) -> BugMeta:
    proj_dir = root / "projects" / project
    bug_dir = proj_dir / "bugs" / str(bug_id)
    proj_info = parse_info(_read(proj_dir / "project.info"))
    info = parse_info(_read(bug_dir / "bug.info"))
    commands = tuple(
        offline_test_command(tuple(shlex.split(line)))
        for line in _read(bug_dir / "run_test.sh").splitlines()
        if line.strip()
    )
    patch = PatchSet(_read(bug_dir / "bug_patch.txt"))
    return BugMeta(
        project=project,
        bug_id=bug_id,
        github_url=proj_info.get("github_url", ""),
        project_status=proj_info.get("status", ""),
        python_version=info["python_version"],
        buggy_commit=info["buggy_commit_id"],
        fixed_commit=info["fixed_commit_id"],
        test_files=tuple(f.strip() for f in info.get("test_file", "").split(";") if f.strip()),
        test_commands=commands,
        patch_files=tuple(pf.path for pf in patch),
        patch_lines_changed=sum(pf.added + pf.removed for pf in patch),
        has_setup_sh=(bug_dir / "setup.sh").is_file(),
    )


def iter_bugs(root: Path) -> Iterator[BugMeta]:
    for proj_dir in sorted((root / "projects").iterdir(), key=lambda p: p.name):
        bugs_dir = proj_dir / "bugs"
        if not bugs_dir.is_dir():
            continue
        ids = sorted(int(p.name) for p in bugs_dir.iterdir() if p.is_dir() and p.name.isdigit())
        for bug_id in ids:
            yield load_bug(root, proj_dir.name, bug_id)


def _touches_python_source(bug: BugMeta) -> bool:
    return any(f.endswith(".py") and not f.startswith("docs/") for f in bug.patch_files)


FILTERS: list[tuple[str, Callable[[BugMeta], bool]]] = [
    ("light_project", lambda b: b.project in LIGHT_PROJECTS),
    ("project_status_ok", lambda b: b.project_status == "OK"),
    ("has_test_command", lambda b: len(b.test_commands) > 0),
    (f"fix_files_le_{MAX_FIX_FILES}", lambda b: 0 < len(b.patch_files) <= MAX_FIX_FILES),
    (f"fix_lines_le_{MAX_FIX_LINES}", lambda b: 0 < b.patch_lines_changed <= MAX_FIX_LINES),
    ("fix_touches_python_source", _touches_python_source),
]


def run_funnel(bugs: list[BugMeta]) -> tuple[list[dict[str, int | str]], list[BugMeta]]:
    steps: list[dict[str, int | str]] = [{"step": "all_bugs", "count": len(bugs)}]
    remaining = bugs
    for name, keep in FILTERS:
        remaining = [b for b in remaining if keep(b)]
        steps.append({"step": name, "count": len(remaining)})
    return steps, remaining


def update_funnel_section(out: Path, section: str, data: dict[str, Any]) -> None:
    """Write one section of m1_funnel.json, keeping the other sections."""
    doc: dict[str, Any] = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    doc[section] = data
    out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="BugsInPy metadata funnel (no image builds)")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    commit = subprocess.run(
        ["git", "-C", str(args.root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    steps, survivors = run_funnel(list(iter_bugs(args.root)))
    update_funnel_section(
        args.out,
        "metadata",
        {
            "created": date.today().isoformat(),
            "bugsinpy_commit": commit,
            "light_projects": list(LIGHT_PROJECTS),
            "limits": {"max_fix_files": MAX_FIX_FILES, "max_fix_lines": MAX_FIX_LINES},
            "funnel": steps,
            "survivors_by_project": dict(sorted(Counter(b.project for b in survivors).items())),
            "survivors": [
                {
                    "job_id": b.job_id,
                    "python_version": b.python_version,
                    "patch_files": list(b.patch_files),
                    "patch_lines_changed": b.patch_lines_changed,
                }
                for b in survivors
            ],
        },
    )
    for s in steps:
        print(f"{s['step']:<28} {s['count']:>5}")
    print(f"bugsinpy_commit {commit}\nwrote {args.out}")


if __name__ == "__main__":
    main()
