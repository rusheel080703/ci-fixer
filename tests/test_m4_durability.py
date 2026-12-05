"""M4 Task 9: the durability script's pure checks (the live run is the script itself)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("m4_durability", REPO / "scripts/m4_durability.py")
assert _spec and _spec.loader
dur = importlib.util.module_from_spec(_spec)
sys.modules["m4_durability"] = dur
_spec.loader.exec_module(dur)

GOOD = {
    "run_id": "m4-thefuck-10-FULL-20261205T101010Z-abcdef",
    "job_id": "bugsinpy:thefuck-10",
    "sandbox_a": "m4-a-1", "sandbox_b": "m4-b-1",
    "interrupt_at": "2026-12-05T10:20:00+00:00",
    "approval_pending_after_interrupt": True,
    "sandbox_deleted_at": "2026-12-05T10:21:00+00:00",
    "sandbox_a_gone": True,
    "sandbox_b_ready_at": "2026-12-05T10:22:00+00:00",
    "pr_count_before_approval": 0,
    "decided_via": "telegram",
    "decided_at": "2026-12-05T10:25:00+00:00",
    "pr_url": "http://localhost:3000/cifixer/thefuck-10/pulls/1",
    "pr_head": "bot/m4-thefuck-10-FULL-20261205T101010Z-abcdef",
    "pr_tree_matches_stored_diff": True,
    "pr_parent_is_baseline": True,
    "resume_exit_code": 0,
    "trace_events": 120,
    "trace_complete": True,
    "trace_problems": [],
}  # fmt: skip


def test_good_evidence_passes() -> None:
    assert dur.check_evidence(GOOD) == []


def test_each_failure_is_reported() -> None:
    cases = {
        "pr_count_before_approval": 1,
        "decided_via": "web",
        "pr_head": "bot/other",
        "trace_complete": False,
        "sandbox_b": GOOD["sandbox_a"],
        "sandbox_a_gone": False,
        "pr_tree_matches_stored_diff": False,
        "pr_parent_is_baseline": False,
        "resume_exit_code": 1,
        "approval_pending_after_interrupt": False,
        "pr_url": None,
    }
    for key, bad in cases.items():
        assert dur.check_evidence(GOOD | {key: bad}), key


def test_event_order_enforced() -> None:
    late_delete = GOOD | {"sandbox_deleted_at": "2026-12-05T10:23:00+00:00"}
    assert any("order" in p for p in dur.check_evidence(late_delete))
    early_decision = GOOD | {"decided_at": "2026-12-05T10:21:30+00:00"}
    assert any("order" in p for p in dur.check_evidence(early_decision))


def test_tamper_cases_cover_hash_diff_and_run() -> None:
    assert set(dur.TAMPER_CASES) == {
        "edited_stored_hash",
        "edited_stored_diff",
        "token_for_other_run",
    }
    assert dur.TAMPER_CASES["edited_stored_hash"] == "token:patch_mismatch"
    assert dur.TAMPER_CASES["edited_stored_diff"] == "diff_hash_mismatch"
    assert dur.TAMPER_CASES["token_for_other_run"] == "token:run_mismatch"
