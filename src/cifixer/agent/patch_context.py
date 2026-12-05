"""Code-loaded patch context (M3b): before its first LLM turn the patch node reads the code around
the lines named by the traceback and by localize, so the model edits code it has seen instead of
spending its turns reading.

The reads are ordinary executor `exec` calls (`cd` back to the repo root, then one `sed -n a,bp`
per window), traced like any exec with `call_id="patch-ctx-<k>"`. They are the node's own reads and
do not count toward the model's exec limit in the patch visit.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, RunState

REPO_PREFIX = "/work/repo/"  # the job container's repo root (executor/container.py REPO_DIR)
TOP_FILES = 3
RADIUS = 20
MAX_LINES = 300
HEAD_LINES = 60  # a suspect file with no named line: its first lines

_PY_FRAME = re.compile(r'File "([^"]+)", line (\d+)')
_PYTEST_FRAME = re.compile(r"^([\w./-]+\.py):(\d+):", re.MULTILINE)


def repo_path(path: str) -> str | None:
    """`path` relative to the repo root, or None when it is outside the repo or not a .py file."""
    if path.startswith(REPO_PREFIX):
        path = path[len(REPO_PREFIX) :]
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts or p.suffix != ".py" or str(p) in ("", "."):
        return None
    return str(p)  # PurePosixPath drops "./" segments


def traceback_lines(output: str) -> dict[str, list[int]]:
    """Repo-relative file -> line numbers named in Python traceback frames and pytest lines."""
    found: list[tuple[int, str, int]] = []  # (position in output, file, line)
    for rx in (_PY_FRAME, _PYTEST_FRAME):
        for m in rx.finditer(output):
            path = repo_path(m.group(1))
            if path is not None:
                found.append((m.start(), path, int(m.group(2))))
    out: dict[str, list[int]] = {}
    for _, path, line in sorted(found):
        lines = out.setdefault(path, [])
        if line not in lines:
            lines.append(line)
    return out


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def context_windows(
    hypotheses: list[dict[str, Any]],
    tb: dict[str, list[int]],
    top: int = TOP_FILES,
    radius: int = RADIUS,
    max_lines: int = MAX_LINES,
) -> list[tuple[str, int, int]]:
    """(file, first, last) line windows for the top `top` suspect files by rank, at most
    `max_lines` lines in total, allocated in rank order. Without hypotheses (localize gave none),
    the traceback's repo files, innermost frame first (M3b round 2)."""
    if not any(repo_path(str(h.get("file", ""))) for h in hypotheses):
        hypotheses = [{"file": f, "rank": i} for i, f in enumerate(reversed(list(tb)), 1)]
    ranked = sorted(enumerate(hypotheses), key=lambda ih: (ih[1].get("rank", ih[0] + 1), ih[0]))
    files: list[tuple[str, list[int]]] = []
    for _, h in ranked:
        path = repo_path(str(h.get("file", "")))
        if path is None or any(f == path for f, _ in files):
            continue
        named = [n for n in h.get("lines", []) if isinstance(n, int) and n > 0]
        files.append((path, named + tb.get(path, [])))
        if len(files) == top:
            break
    windows: list[tuple[str, int, int]] = []
    left = max_lines
    for path, lines in files:
        spans = _merge([(max(1, n - radius), n + radius) for n in lines]) or [(1, HEAD_LINES)]
        for a, b in spans:
            if left <= 0:
                return windows
            b = min(b, a + left - 1)
            windows.append((path, a, b))
            left -= b - a + 1
    return windows


def _failure_text(state: RunState) -> str:
    """The verify failure excerpts, when the run is back in patch after a failed verify."""
    if state.get("last_trigger") != "test_failure":
        return ""
    failures = (state.get("verification") or {}).get("failures") or []
    return "\n".join(f["excerpt"] for f in failures)


def load_code_context(state: RunState, deps: Deps, budget: Budget) -> tuple[str, set[str]]:
    """Read the windows through the executor; return them as one message section ("" if none) and
    the executor flags those reads raised (M4, R2)."""
    hypotheses = list(state.get("hypotheses") or [])
    tb = traceback_lines(state.get("failing_output") or "")
    fail_tb = traceback_lines(_failure_text(state))
    if fail_tb:
        # M3c: after a failed verify, the files in the post-patch failure come first (innermost
        # frame first), ahead of localize's suspects.
        first = [{"file": f, "rank": 0, "lines": ls} for f, ls in reversed(fail_tb.items())]
        hypotheses = first + hypotheses
        for f, ls in fail_tb.items():
            tb.setdefault(f, []).extend(n for n in ls if n not in tb.get(f, []))
    windows = context_windows(hypotheses, tb)
    if not windows:
        return "", set()
    session_id = state["session_id"]
    parts = ["## Code around the suspect lines"]
    flags: set[str] = set()
    reads: list[list[str]] = [["cd"]] + [["sed", "-n", f"{a},{b}p", f] for f, a, b in windows]
    for k, argv in enumerate(reads):
        budget.check()
        call_id = f"patch-ctx-{k}"
        deps.trace.emit(
            "tool_call", call_id=call_id, node="patch", tool="exec", args={"argv": argv}
        )
        r = deps.executor.exec(session_id, argv)
        deps.trace.emit(
            "tool_result", call_id=call_id, tool="exec", ok=r.policy.allowed, result=r.model_dump()
        )
        flags.update(r.flags)
        if k > 0:
            f, a, b = windows[k - 1]
            parts.append(f"### {f} lines {a}-{b}\n{r.stdout}")
    return "\n".join(parts) + "\n", flags
