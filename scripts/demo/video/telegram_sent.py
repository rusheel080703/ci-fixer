r"""Show which Telegram approval messages were sent for a run (read-only; demo video AF3 shot).

    .venv\Scripts\python.exe scripts\demo\video\telegram_sent.py --run-id <run_id>

Reads the approval service's `telegram_notified` audit rows from data/host.sqlite (mode=ro).
Prints the time and Telegram message id of each; the newest one is the request that counts."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parents[3] / "data" / "host.sqlite"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    run_id = ap.parse_args().run_id
    with sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True) as c:
        rows = c.execute(
            "select ts, detail_json from audit_events where run_id = ? and kind = 'telegram_notified'"
            " order by id",
            (run_id,),
        ).fetchall()
        status = c.execute("select status from approvals where run_id = ?", (run_id,)).fetchone()
    print(f"run {run_id}: approval status {status[0] if status else None}")
    for i, (ts, detail) in enumerate(rows, 1):
        newest = "  <- newest" if i == len(rows) else ""
        print(f"telegram_notified {ts}  message_id {json.loads(detail)['message_id']}{newest}")
    if not rows:
        print("no Telegram message sent for this run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
