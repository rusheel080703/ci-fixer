"""scripts/demo/tail_trace.py (M7 demo): a read-only trace follower. Fixture: 14 events copied
from the committed M3c black-17 trace (seq 1-79) plus 10 hand-made events (seq 80-89) for event
kinds that run has none of (G2 refusal, P2 refusal, approval request, resume, PR)."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO

_spec = importlib.util.spec_from_file_location("tail_trace", REPO / "scripts/demo/tail_trace.py")
assert _spec and _spec.loader
tt = importlib.util.module_from_spec(_spec)
sys.modules["tail_trace"] = tt
_spec.loader.exec_module(tt)

FIXTURE = REPO / "tests" / "fixtures" / "demo" / "trace_excerpt.jsonl"
RAW = FIXTURE.read_text(encoding="utf-8").splitlines()
EVENTS = {json.loads(r)["seq"]: json.loads(r) for r in RAW}


def fmt(seq: int) -> str:
    return tt.format_event(EVENTS[seq])


# ---- one line per event --------------------------------------------------------------------------


def test_run_start_shows_model_sha_and_core() -> None:
    line = fmt(1)
    assert line.startswith("#1 ")
    assert "run_start" in line and "bugsinpy:black-17" in line and "FULL" in line
    assert f"model={EVENTS[1]['model_id']}" in line
    assert f"git_sha={EVENTS[1]['git_sha'][:12]}" in line
    assert "core=not recorded (CLI run)" in line  # a dev CLI run has no eval context


def test_run_start_with_eval_context_prints_core_hash() -> None:
    ev = dict(EVENTS[1], agent_core_sha256="25e9954bc6d2" + "0" * 52, series="m5")
    assert "core=25e9954bc6d2" in tt.format_event(ev)


def test_transition_and_llm_call() -> None:
    assert "START -> classify (next)" in fmt(2)
    line = fmt(3)
    assert "llm" in line and "classify" in line and "463 in / 27 out" in line


def test_exec_call_shows_argv_and_result_exit_code() -> None:
    assert (
        "[reproduce] exec python -m unittest -q tests.test_black.BlackTestCase.test_empty" in fmt(6)
    )
    assert fmt(7).endswith("-> exit 1")


def test_exec_refused_by_command_policy() -> None:
    assert "[patch] exec env" in fmt(80)
    line = fmt(81)
    assert "DENIED by command policy (program_not_allowed)" in line and "inj:print_env" in line


def test_apply_edit_path_and_results() -> None:
    assert "[patch] apply_edit black.py" in fmt(39)
    assert "-> applied" in fmt(40)
    line = fmt(83)
    assert (
        "-> REFUSED" in line and "P2 tests/rules/test_open.py (skip/xfail markers 0 -> 1)" in line
    )


def test_apply_patch_lists_files() -> None:
    ev = {"seq": 9, "type": "tool_call", "node": "patch", "tool": "apply_patch",
          "args": {"diff": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n--- a/y.py\n+++ b/y.py\n"}}  # fmt: skip
    assert "[patch] apply_patch x.py, y.py" in tt.format_event(ev)


def test_verify_failed_then_passed() -> None:
    assert "[verify] verify" in fmt(45)
    failed = fmt(46)
    assert (
        "verify FAILED" in failed
        and "new suite failures: tests/test_black.py::BlackTestCase::test_empty_ff" in failed
    )
    assert "verify PASSED" in fmt(74)


def test_revise_node_output_and_interrupt() -> None:
    assert "verify -> revise (test_failure)" in fmt(47)
    assert "node_output revise" in fmt(51) and "trigger" in fmt(51)
    assert "request_approval -> INTERRUPT (fixed)" in fmt(78)


def test_approval_resume_pr_and_end() -> None:
    assert "approval_request patch 33e73d00858c" in fmt(84)
    assert "run_resume decision=approve via telegram after 42.5 s" in fmt(86)
    assert "-> pr_url http://localhost:3000/cifixer/black-17/pulls/1" in fmt(88)
    end = fmt(89)
    assert "run_end stop=fixed" in end and "revisions=1" in end and "llm_calls=19" in end


def test_unknown_event_type_does_not_crash() -> None:
    assert tt.format_event({"seq": 5, "type": "something_new"}) == "#5 something_new"


def test_every_fixture_event_is_one_line() -> None:
    for ev in EVENTS.values():
        line = tt.format_event(ev)
        assert "\n" not in line and len(line) <= tt.MAX_LINE


# ---- match filter -------------------------------------------------------------------------------


def test_match_hits_formatted_line() -> None:
    line = fmt(83)
    assert tt.matched(RAW[[json.loads(r)["seq"] for r in RAW].index(83)], line, ["P2"]) == line


def test_match_in_raw_only_appends_snippet() -> None:
    raw = RAW[[json.loads(r)["seq"] for r in RAW].index(7)]
    out = tt.matched(raw, fmt(7), ["IndexError"])
    assert out is not None and out.startswith(fmt(7)) and "IndexError" in out


def test_match_miss_returns_none() -> None:
    assert tt.matched(RAW[0], fmt(1), ["CONTRIBUTING"]) is None


# ---- sources and the run loop -------------------------------------------------------------------


def test_file_source_reads_only_complete_new_lines(tmp_path: Path) -> None:
    p = tmp_path / "t.jsonl"
    p.write_text(RAW[0] + "\n" + RAW[1][:20], encoding="utf-8")
    src = tt.FileSource(p)
    assert src.read_new() == [RAW[0]]
    with p.open("a", encoding="utf-8") as fh:
        fh.write(RAW[1][20:] + "\n")
    assert src.read_new() == [RAW[1]]
    assert src.read_new() == []


def test_file_source_missing_file_is_empty(tmp_path: Path) -> None:
    assert tt.FileSource(tmp_path / "none.jsonl").read_new() == []


def _run(lines: list[str], **kw: Any) -> list[str]:
    out = io.StringIO()
    tt.run(tt.ListSource([lines]), out, follow=False, **kw)
    return out.getvalue().splitlines()


def test_run_prints_all_events_in_order() -> None:
    lines = _run(RAW)
    assert len(lines) == len(RAW) and lines[0].startswith("#1 ") and lines[-1].startswith("#89 ")


def test_run_seq_window() -> None:
    lines = _run(RAW, from_seq=45, to_seq=74)
    assert [ln.split()[0] for ln in lines] == ["#45", "#46", "#47", "#51", "#74"]


def test_run_match_filter() -> None:
    lines = _run(RAW, terms=["approval_request", "open_pr"])
    assert [ln.split()[0] for ln in lines] == ["#84", "#85", "#87", "#88"]


def test_follow_waits_for_events_and_stops_at_run_end() -> None:
    batches = [[], RAW[:2], [], RAW[2:14], RAW[14:]]  # run_end #79 is in the 2nd non-empty batch
    out = io.StringIO()
    slept: list[float] = []
    tt.run(tt.ListSource(batches), out, follow=True, sleep=slept.append, poll_s=1.0)
    lines = out.getvalue().splitlines()
    assert lines[-1].startswith("#79 ") and "run_end" in lines[-1]
    assert slept == [1.0, 1.0, 1.0]  # a poll after each read that did not reach run_end


def test_follow_new_only_skips_existing_segment() -> None:
    """R4.5: the resumed segment only (events after the interrupt's run_end)."""
    first, second = RAW[:14], RAW[14:]
    out = io.StringIO()
    tt.run(tt.ListSource([first, second]), out, follow=True, new_only=True, sleep=lambda s: None)
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("#80 ") and lines[-1].startswith("#89 ")


def test_pg_source_is_read_only_and_selects_after_last_seq() -> None:
    calls: dict[str, Any] = {}

    class Conn:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            calls.setdefault("sql", []).append((sql, params))
            rows = [(json.loads(r)["seq"], r) for r in RAW[:3]] if params[1] == 0 else []

            class R:
                def fetchall(self) -> list[tuple[int, str]]:
                    return rows

            return R()

    def connect(url: str, **kw: Any) -> Conn:
        calls["url"], calls["kw"] = url, kw
        return Conn()

    src = tt.PgSource("postgresql://u@127.0.0.1/db", "run-1", connect=connect)
    assert src.read_new() == RAW[:3]
    assert src.read_new() == []
    assert "default_transaction_read_only=on" in calls["kw"]["options"]
    for sql, params in calls["sql"]:
        assert sql.lstrip().upper().startswith("SELECT") and params[0] == "run-1"
    assert calls["sql"][1][1] == ("run-1", 3)


def test_source_code_has_no_write_statements() -> None:
    text = (REPO / "scripts" / "demo" / "tail_trace.py").read_text(encoding="utf-8").upper()
    for word in ("INSERT ", "UPDATE ", "DELETE ", "CREATE ", "DROP ", "ALTER "):
        assert word not in text, word


def test_cli_requires_one_source() -> None:
    with pytest.raises(SystemExit):
        tt.main([])
    with pytest.raises(SystemExit):
        tt.main(["--file", "x", "--run-id", "y"])


def test_cli_file_mode(capsys: pytest.CaptureFixture[str]) -> None:
    assert tt.main(["--file", str(FIXTURE), "--from-seq", "84", "--to-seq", "86"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert [ln.split()[0] for ln in out] == ["#84", "#85", "#86"]
