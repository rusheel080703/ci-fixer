"""Follow one run's trace and print one short line per event (M7 demo; read-only).

    python scripts/demo/tail_trace.py --run-id <run_id> --follow            # Postgres trace mirror
    python scripts/demo/tail_trace.py --run-id <run_id> --follow --new-only # only events after now
    python scripts/demo/tail_trace.py --file evals/traces/m3c/r1/<run>.jsonl --from-seq 44 --to-seq 75
    python scripts/demo/tail_trace.py --file <trace> --match CONTRIBUTING,P2

Sources: a local JSONL trace file, or the Postgres `trace_events` mirror (the checkpoints database,
URL from `.env` via `checkpoint_url`, opened with `default_transaction_read_only=on`; the script
only runs SELECT). `--follow` polls every second and stops after the next `run_end` (the runner
writes one at the approval interrupt and one at the end of a resumed run). `--new-only` skips the
events that already exist when the script starts. `--match` prints only events whose formatted line
or raw JSON contains one of the comma-separated terms (case-insensitive); a raw-only hit gets a
short snippet appended. Exit 0; a missing run in Postgres just prints nothing (with --follow, it
waits for the first event).
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Protocol, TextIO

MAX_LINE = 240
SNIPPET = 70


class Source(Protocol):
    def read_new(self) -> list[str]: ...


# ---- formatting ---------------------------------------------------------------------------------


def _short(text: str, n: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def _diff_files(diff: str) -> list[str]:
    return [ln[6:] for ln in diff.splitlines() if ln.startswith("+++ b/")]


def _verify_passed(r: dict[str, Any]) -> bool:
    p9 = r.get("p9")
    p9_ok = p9 is None or (bool(p9.get("fails_before")) and bool(p9.get("passes_after")))
    return bool(r.get("original_cmd_pass")) and not r.get("suite_new_failures") and p9_ok


def _call(ev: dict[str, Any]) -> str:
    tool, node, args = ev.get("tool", "?"), ev.get("node", "?"), ev.get("args") or {}
    head = f"[{node}] {tool}"
    if tool == "exec":
        return f"{head} {_short(shlex.join(str(a) for a in args.get('argv', [])))}"
    if tool == "apply_edit":
        return f"{head} {args.get('path', '?')}"
    if tool == "apply_patch":
        return f"{head} {', '.join(_diff_files(str(args.get('diff', '')))) or '?'}"
    if tool == "verify":
        return f"{head} (class {args.get('agent_failure_class')})"
    if tool == "approval_request":
        return f"{head} patch {str(args.get('patch_sha256'))[:12]}"
    if tool == "open_pr":
        return f"{head} {_short(args.get('title', ''), 80)}"
    return head


def _result(ev: dict[str, Any]) -> str:
    tool, r = ev.get("tool", "?"), ev.get("result") or {}
    if tool == "exec":
        out = f"exit {r.get('exit_code')}"
        policy = r.get("policy") or {}
        if policy and not policy.get("allowed", True):
            out += f" DENIED by command policy ({policy.get('rule')})"
    elif tool in ("apply_edit", "apply_patch"):
        if r.get("applied"):
            out = "applied"
        else:
            vs = [
                f"{v.get('rule')} {v.get('file')} ({v.get('detail')})"
                for v in r.get("violations", [])
            ]
            out = "REFUSED: " + ("; ".join(vs) or _short(r.get("error") or "not applied", 80))
    elif tool == "verify":
        if _verify_passed(r):
            out = "verify PASSED"
        else:
            new = ", ".join(r.get("suite_new_failures") or []) or "none"
            out = f"verify FAILED: original cmd pass={r.get('original_cmd_pass')}, new suite failures: {new}"
    elif tool == "open_pr" and r.get("pr_url"):
        out = f"pr_url {r['pr_url']}"
    elif "reason" in r:
        out = f"refused: {r['reason']}"
    else:
        out = "ok" if ev.get("ok", True) else "error " + _short(json.dumps(r), 80)
    flags = r.get("flags") or []
    if flags:
        out += f" flags: {', '.join(map(str, flags))}"
    return f"  -> {out}"


def format_event(ev: dict[str, Any]) -> str:
    """One line for one trace event (never more than MAX_LINE characters)."""
    t = ev.get("type", "?")
    pre = f"#{ev.get('seq', '?')} "
    if t == "run_start":
        core = ev.get("agent_core_sha256")
        body = (
            f"run_start {ev.get('job_id')} {ev.get('condition')} model={ev.get('model_id')}"
            f" git_sha={str(ev.get('git_sha'))[:12]}"
            f" core={str(core)[:12] if core else 'not recorded (CLI run)'}"
        )
    elif t == "transition":
        body = (
            f"transition {ev.get('from_node')} -> {ev.get('to_node')} ({ev.get('reason')})"
            f" rev {ev.get('revision')}"
        )
    elif t == "llm_call":
        tools = ", ".join(c.get("name", "?") for c in ev.get("tool_calls") or []) or "none"
        body = (
            f"llm {ev.get('node')} call {ev.get('call_idx')}: {ev.get('tokens_in')} in /"
            f" {ev.get('tokens_out')} out, tools: {tools}"
        )
        if ev.get("malformed"):
            body += " MALFORMED"
    elif t == "tool_call":
        body = _call(ev)
    elif t == "tool_result":
        body = _result(ev)
    elif t == "node_output":
        body = f"node_output {ev.get('node')}: {_short(json.dumps(ev.get('data')), 140)}"
    elif t == "run_resume":
        body = (
            f"run_resume decision={ev.get('decision')} via {ev.get('decided_via')}"
            f" after {ev.get('waited_s')} s"
        )
    elif t == "run_end":
        body = (
            f"run_end stop={ev.get('stop_reason')} error={ev.get('error')}"
            f" revisions={ev.get('revisions')} llm_calls={ev.get('llm_calls')} wall {ev.get('wall_s')} s"
        )
    else:
        body = t
    line = pre + body
    return line if len(line) <= MAX_LINE else line[: MAX_LINE - 3] + "..."


def matched(raw: str, line: str, terms: Iterable[str]) -> str | None:
    """The line if a term is in it; the line plus a raw-JSON snippet if a term is only in the raw
    event; None otherwise."""
    terms = [t for t in terms if t]
    low_line = line.lower()
    if any(t.lower() in low_line for t in terms):
        return line
    text = " ".join(raw.replace("\\n", " ").split())
    low = text.lower()
    for t in terms:
        i = low.find(t.lower())
        if i >= 0:
            a, b = max(0, i - SNIPPET // 2), i + len(t) + SNIPPET // 2
            return f"{line}  ...{text[a:b]}..."
    return None


# ---- sources ------------------------------------------------------------------------------------


class FileSource:
    """New complete lines of a JSONL file (a half-written last line waits for the next read)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0

    def read_new(self) -> list[str]:
        if not self.path.is_file():
            return []
        with self.path.open("rb") as fh:
            fh.seek(self._offset)
            data = fh.read()
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self._offset += end + 1
        return [ln for ln in data[: end + 1].decode("utf-8").splitlines() if ln.strip()]


class PgSource:
    """New events of one run from the Postgres mirror, read-only, in seq order."""

    def __init__(self, url: str, run_id: str, connect: Callable[..., Any] | None = None) -> None:
        if connect is None:
            import psycopg

            connect = psycopg.connect
        self._conn = connect(
            url, autocommit=True, connect_timeout=10,
            options="-c default_transaction_read_only=on",
        )  # fmt: skip
        self.run_id = run_id
        self._last = 0

    def read_new(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT seq, event FROM trace_events WHERE run_id = %s AND seq > %s ORDER BY seq",
            (self.run_id, self._last),
        ).fetchall()
        if rows:
            self._last = int(rows[-1][0])
        return [r[1] for r in rows]


class ListSource:
    """Test and replay source: one batch per read, then nothing."""

    def __init__(self, batches: list[list[str]]) -> None:
        self._batches = list(batches)

    def read_new(self) -> list[str]:
        return self._batches.pop(0) if self._batches else []


# ---- loop ---------------------------------------------------------------------------------------


def run(
    source: Source,
    out: TextIO,
    *,
    follow: bool,
    from_seq: int = 0,
    to_seq: int | None = None,
    terms: list[str] | None = None,
    new_only: bool = False,
    poll_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    printed = 0
    if new_only:
        source.read_new()  # the events that exist now are skipped
    while True:
        done = False
        for raw in source.read_new():
            ev = json.loads(raw)
            seq = int(ev.get("seq", 0))
            if seq < from_seq:
                continue
            if to_seq is not None and seq > to_seq:
                done = True
                break
            line = format_event(ev)
            shown = matched(raw, line, terms) if terms else line
            if shown is not None:
                out.write(shown + "\n")
                out.flush()
                printed += 1
            if ev.get("type") == "run_end" and follow:
                done = True
                break
        if done or not follow:
            return printed
        sleep(poll_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--file", type=Path, help="a local JSONL trace")
    src.add_argument("--run-id", help="read the Postgres trace_events mirror for this run")
    ap.add_argument("--follow", action="store_true", help="poll until the next run_end")
    ap.add_argument("--new-only", action="store_true", help="skip the events that exist now")
    ap.add_argument("--from-seq", type=int, default=0)
    ap.add_argument("--to-seq", type=int, default=None)
    ap.add_argument("--match", default="", help="comma-separated terms (case-insensitive)")
    args = ap.parse_args(argv)
    if args.file is not None:
        source: Source = FileSource(args.file)
    else:
        from cifixer.config import load_settings
        from cifixer.store.checkpointer import checkpoint_url

        source = PgSource(checkpoint_url(load_settings()), args.run_id)
    terms = [t.strip() for t in args.match.split(",") if t.strip()]
    run(source, sys.stdout, follow=args.follow, from_seq=args.from_seq, to_seq=args.to_seq,
        terms=terms or None, new_only=args.new_only)  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
