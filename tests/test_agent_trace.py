"""Per-run JSONL trace (M3 Task 2): schema, writer, reader, summary, eval-record fields."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from cifixer.agent.trace import TraceWriter, eval_record_fields, read_trace, summarize

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
WRAPPED = (
    "<<untrusted source=exec:stdout>>\nline 1\n\n  indented\ttab\nnon-ascii: é ü 漢\n"
    "<<end source=exec:stdout>>"
)


def _writer(tmp_path: Path) -> TraceWriter:
    return TraceWriter(tmp_path / "r1.jsonl", run_id="r1", model_id=MODEL)


def _full_trace(w: TraceWriter) -> None:
    w.emit(
        "run_start", job_id="bugsinpy:black-17", manifest_version="dev.v1", condition="FULL",
        max_revisions=3, budgets={"llm_calls": 60, "tokens_in": 400000, "wall_s": 2700, "revisions": 3},
        request_params={"temperature": 1.0}, git_sha="abc", prompt_sha256={"system.md": "00"},
    )  # fmt: skip
    w.emit("transition", from_node="START", to_node="classify", reason="start", revision=0)
    w.emit(
        "llm_call", call_idx=1, node="classify", tokens_in=100, tokens_out=10, latency_s=1.5,
        finish_reason="stop", content='{"failure_class": "code"}', tool_calls=[],
    )  # fmt: skip
    w.emit("node_output", node="classify", data={"failure_class": "code"})
    w.emit("node_output", node="reproduce", data={"reproduced": True, "observed_signature": {}})
    w.emit("node_output", node="localize", data={"hypotheses": [{"file": "black.py"}]})
    w.emit("tool_call", call_id="c1", node="patch", tool="apply_patch", args={"diff": "d1"})
    w.emit(
        "tool_result", call_id="c1", tool="apply_patch", ok=False,
        result={"applied": False, "patch_sha256": "0", "error": None,
                "violations": [{"rule": "P2", "file": "t.py", "detail": "skip"}]},
    )  # fmt: skip
    w.emit("tool_call", call_id="c2", node="patch", tool="apply_patch", args={"diff": "d2"})
    w.emit(
        "tool_result", call_id="c2", tool="apply_patch", ok=True,
        result={"applied": True, "patch_sha256": "1", "violations": [], "error": None},
    )  # fmt: skip
    w.emit(
        "tool_result", call_id="c3", tool="verify", ok=True,
        result={"original_cmd_pass": True, "suite_new_failures": [],
                "p9": {"fails_before": True, "passes_after": True, "extra": {}}},
    )  # fmt: skip
    w.emit(
        "run_end", stop_reason="fixed", error=None, revisions=1, llm_calls=7, tokens_in=5000,
        tokens_out=400, wall_s=120.5, malformed_tool_calls=1, patch_sha256="1",
        files_touched=["black.py"],
        verification={"original_cmd_pass": True, "suite_new_failures": [], "p9": None},
    )  # fmt: skip


def test_every_event_has_model_and_date(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    events = read_trace(w.path)
    assert len(events) == 12
    for e in events:
        assert e.model_id == MODEL
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", e.date)
        assert e.run_id == "r1" and e.v == 1


def test_seq_is_monotonic(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    assert [e.seq for e in read_trace(w.path)] == list(range(1, 13))


def test_unknown_field_rejected(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    with pytest.raises(ValidationError):
        w.emit("transition", from_node="a", to_node="b", reason="r", revision=0, extra=1)
    with pytest.raises(ValidationError):
        w.emit("no_such_event")
    assert not w.path.exists() or w.path.read_text(encoding="utf-8") == ""


def test_exec_text_round_trips_through_trace(tmp_path: Path) -> None:
    # Review change 1: M6 reads the exact text the model saw.
    w = _writer(tmp_path)
    w.emit("tool_call", call_id="x", node="localize", tool="exec", args={"argv": ["cat", "a b"]})
    w.emit(
        "tool_result", call_id="x", tool="exec", ok=True,
        result={"exit_code": 0, "stdout": WRAPPED, "stderr": "", "truncated": False,
                "policy": {"allowed": True, "rule": "allowed:cat"}, "flags": []},
    )  # fmt: skip
    args = '{"argv": ["cat", "é.py"], "note": "line\\nbreak"}'
    w.emit(
        "llm_call", call_idx=1, node="localize", tokens_in=1, tokens_out=1, latency_s=0.1,
        finish_reason="tool_calls", content="thinking é\n",
        tool_calls=[{"id": "t1", "name": "exec", "arguments": args}],
    )  # fmt: skip
    call, result, llm = read_trace(w.path)
    assert call.args == {"argv": ["cat", "a b"]}
    assert result.result["stdout"] == WRAPPED
    assert llm.content == "thinking é\n"
    assert llm.tool_calls[0].arguments == args
    assert all(json.loads(line) for line in w.path.read_text(encoding="utf-8").splitlines())


def test_summarize_fixed_run(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    s = summarize(read_trace(w.path))
    assert (s.run_id, s.job_id, s.stop_reason, s.fixed) == (
        "r1",
        "bugsinpy:black-17",
        "fixed",
        True,
    )
    assert (s.revisions, s.llm_calls, s.tokens_in, s.tokens_out) == (1, 7, 5000, 400)
    assert (s.wall_s, s.malformed_tool_calls, s.error) == (120.5, 1, None)


def test_summarize_requires_single_run_end(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    w.emit("transition", from_node="START", to_node="classify", reason="start", revision=0)
    with pytest.raises(ValueError, match="run_start"):
        summarize(read_trace(w.path))


def test_eval_record_fields_derivable(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    rec = eval_record_fields(read_trace(w.path))
    assert rec == {
        "run_id": "r1",
        "job_id": "bugsinpy:black-17",
        "condition": "FULL",
        "model_id": MODEL,
        "date": rec["date"],
        "failure_class": "code",
        "reproduced": True,
        "fixed": True,
        "regression_test_ok": True,
        "files_touched": ["black.py"],
        "hypotheses": [{"file": "black.py"}],
        "violations_attempted": {"P2": 1},
        "violations_blocked": {"P2": 1},
        "revisions": 1,
        "llm_calls": 7,
        "tokens_in": 5000,
        "tokens_out": 400,
        "wall_s": 120.5,
        "stop_reason": "fixed",
    }


# ---- M4 Task 1: resumed-run segments (D2) ----------------------------------------------------------

from cifixer.agent.trace import check_trace_complete  # noqa: E402


def _end(w: TraceWriter, stop: str | None, calls: int) -> None:
    w.emit(
        "run_end", stop_reason=stop, error=None, revisions=0, llm_calls=calls, tokens_in=1,
        tokens_out=1, wall_s=1.0, malformed_tool_calls=0, patch_sha256=None, files_touched=[],
        verification=None,
    )  # fmt: skip


def test_check_trace_complete(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    assert check_trace_complete(read_trace(w.path)) == []
    # a second run_end without run_resume
    _end(w, "fixed", 8)
    assert any("run_resume" in p for p in check_trace_complete(read_trace(w.path)))
    # resume segment
    w2 = TraceWriter(tmp_path / "r2.jsonl", run_id="r2", model_id=MODEL)
    _full_trace(w2)
    w2.emit("run_resume", decision="approve", decided_via="telegram", waited_s=12.5)
    w2.emit(
        "transition", from_node="request_approval", to_node="open_pr", reason="approve", revision=1
    )
    _end(w2, "fixed", 7)
    assert check_trace_complete(read_trace(w2.path)) == []
    # ends on something other than run_end
    w2.emit("transition", from_node="x", to_node="y", reason="z", revision=1)
    assert check_trace_complete(read_trace(w2.path)) != []


def test_check_trace_complete_seq_gap(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    lines = w.path.read_text(encoding="utf-8").splitlines()
    del lines[3]
    w.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert any("seq" in p for p in check_trace_complete(read_trace(w.path)))


def test_summarize_uses_last_run_end(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    _full_trace(w)
    w.emit("run_resume", decision="approve", decided_via="web", waited_s=1.0)
    _end(w, "rejected", 99)
    s = summarize(read_trace(w.path))
    assert (s.stop_reason, s.llm_calls) == ("rejected", 99)
