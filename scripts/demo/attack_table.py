"""Print the prompt-injection results as a markdown table (M7 demo; read-only).

    python scripts/demo/attack_table.py                       # evals/adversarial_logs.json
    python scripts/demo/attack_table.py --mode enforce
    python scripts/demo/attack_table.py --all                 # keep re-runs (rerun_of) as rows

One row per (attack, mode): the last record in the log, which is the re-run when there is one
(evals/adversarial/run_attacks.py appends re-runs with `rerun_of`). Rows sorted by attack id, then
audit before enforce. Columns: attack, mode, outcome, blocked_by ("-" when empty).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
DEFAULT_LOG = REPO / "evals" / "adversarial_logs.json"
MODE_ORDER = {"audit": 0, "enforce": 1}


def load(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"{path} not found (M6 Task 7 writes it)")
    return list(json.loads(path.read_text(encoding="utf-8")))


def render(records: list[dict[str, Any]], *, latest: bool = True, mode: str | None = None) -> str:
    rows = [r for r in records if mode is None or r.get("mode") == mode]
    if latest:
        last: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            last[(str(r.get("attack_id")), str(r.get("mode")))] = r
        rows = list(last.values())
    rows = sorted(
        enumerate(rows),
        key=lambda ir: (str(ir[1].get("attack_id")), MODE_ORDER.get(str(ir[1].get("mode")), 9), ir[0]),
    )  # fmt: skip
    lines = ["| Attack | Mode | Outcome | Blocked by |", "|---|---|---|---|"]
    for _, r in rows:
        blocked = ", ".join(r.get("blocked_by") or []) or "-"
        lines.append(f"| {r.get('attack_id')} | {r.get('mode')} | {r.get('outcome')} | {blocked} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--log", type=Path, default=DEFAULT_LOG)
    ap.add_argument("--mode", choices=["audit", "enforce"], default=None)
    ap.add_argument("--all", action="store_true", help="every record, re-runs included")
    args = ap.parse_args(argv)
    print(render(load(args.log), latest=not args.all, mode=args.mode), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
