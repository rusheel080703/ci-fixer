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
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from cifixer.approval.run_view import (  # noqa: E402  (the shared, read-only event parsing)
    MAX_LINE,
    FileSource,
    ListSource,
    PgSource,
    Source,
    format_event,
    matched,
)

__all__ = [
    "MAX_LINE",
    "FileSource",
    "ListSource",
    "PgSource",
    "format_event",
    "matched",
    "main",
    "run",
]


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
