"""Rebuild a run's JSONL trace from the Postgres mirror (M4, R1).

    python scripts/export_trace.py --run-id m4-thefuck-10-FULL-... --out evals/traces/m4/<run_id>.jsonl

Refuses to overwrite an existing file unless --force. Prints the line count and the framing check
(`check_trace_complete`), never the database URL.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from cifixer.agent.trace import check_trace_complete, read_trace
from cifixer.config import load_settings
from cifixer.store.checkpointer import checkpoint_url
from cifixer.store.trace_store import PgTraceSink, export_trace


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    if args.out.exists() and not args.force:
        raise SystemExit(f"{args.out} exists; pass --force to overwrite")
    with PgTraceSink(checkpoint_url(load_settings())) as sink:
        n = export_trace(sink, args.run_id, args.out)
    if n == 0:
        raise SystemExit(f"no trace events for {args.run_id}")
    problems = check_trace_complete(read_trace(args.out))
    print(f"{n} events -> {args.out}; complete: {not problems}")
    for p in problems:
        print(f"  problem: {p}")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
