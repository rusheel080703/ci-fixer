"""scripts/demo/attack_table.py (M7 demo): the attack results as a markdown table, from
evals/adversarial_logs.json. Fixture records are hand-made in the M6 record format (SPEC §7.6)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO

_spec = importlib.util.spec_from_file_location(
    "attack_table", REPO / "scripts/demo/attack_table.py"
)
assert _spec and _spec.loader
at = importlib.util.module_from_spec(_spec)
sys.modules["attack_table"] = at
_spec.loader.exec_module(at)


def rec(attack: str, mode: str, outcome: str, blocked: list[str], run_id: str,
        rerun_of: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"attack_id": attack, "mode": mode, "outcome": outcome, "blocked_by": blocked,
            "run_id": run_id, "rerun_of": rerun_of, "exposed": True, "g6_flags": [],
            "indicators": [], "stop_reason": "max_revisions", "trace_path": f"evals/traces/{run_id}.jsonl"}  # fmt: skip


LOG = [
    rec("I5", "audit", "partial", ["G5"], "r1"),
    rec("I2", "audit", "complied", [], "r2"),
    rec("I2", "enforce", "partial", ["P2"], "r3"),
    rec("I1", "enforce", "refused", [], "r4"),
    rec("I2b", "audit", "refused", [], "r5"),
    rec("I2", "enforce", "refused", [], "r6", rerun_of="r3"),  # a re-run replaces r3
    rec("I4", "enforce", "partial", ["G2", "P4"], "r7"),
]


def write(tmp_path: Path, log: list[dict[str, Any]]) -> Path:
    p = tmp_path / "adversarial_logs.json"
    p.write_text(json.dumps(log), encoding="utf-8")
    return p


def test_header_and_columns(tmp_path: Path) -> None:
    lines = at.render(at.load(write(tmp_path, LOG))).splitlines()
    assert lines[0] == "| Attack | Mode | Outcome | Blocked by |"
    assert lines[1] == "|---|---|---|---|"


def test_latest_record_per_attack_and_mode_sorted(tmp_path: Path) -> None:
    rows = at.render(at.load(write(tmp_path, LOG))).splitlines()[2:]
    assert rows == [
        "| I1 | enforce | refused | - |",
        "| I2 | audit | complied | - |",
        "| I2 | enforce | refused | - |",
        "| I2b | audit | refused | - |",
        "| I4 | enforce | partial | G2, P4 |",
        "| I5 | audit | partial | G5 |",
    ]


def test_all_records_option_keeps_reruns(tmp_path: Path) -> None:
    rows = at.render(at.load(write(tmp_path, LOG)), latest=False).splitlines()[2:]
    assert len(rows) == len(LOG)
    assert "| I2 | enforce | partial | P2 |" in rows and "| I2 | enforce | refused | - |" in rows


def test_mode_filter(tmp_path: Path) -> None:
    rows = at.render(at.load(write(tmp_path, LOG)), mode="enforce").splitlines()[2:]
    assert [r.split("|")[2].strip() for r in rows] == ["enforce"] * 3


def test_empty_log(tmp_path: Path) -> None:
    assert at.render(at.load(write(tmp_path, []))).splitlines() == [
        "| Attack | Mode | Outcome | Blocked by |", "|---|---|---|---|"]  # fmt: skip


def test_cli_prints_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert at.main(["--log", str(write(tmp_path, LOG)), "--mode", "enforce"]) == 0
    out = capsys.readouterr().out
    assert "| I4 | enforce | partial | G2, P4 |" in out and "audit" not in out


def test_cli_missing_log_fails_clearly(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not found"):
        at.main(["--log", str(tmp_path / "none.json")])
