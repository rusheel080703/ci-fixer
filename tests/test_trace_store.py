"""M4 Task 1 (R1): trace events mirrored to Postgres so a deleted sandbox loses nothing.

Postgres tests need the compose checkpoints-db (skipped otherwise, like test_agent_checkpointer)."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path

import psycopg
import pytest

from cifixer.agent.trace import TraceWriter, read_trace
from cifixer.store.trace_store import PgTraceSink, export_trace

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
REPO = Path(__file__).resolve().parents[1]


def _run_id() -> str:
    return f"m4-test-{uuid.uuid4().hex[:12]}"


def _emit3(w: TraceWriter) -> None:
    w.emit("transition", from_node="START", to_node="classify", reason="next", revision=0)
    w.emit("node_output", node="classify", data={"failure_class": "code", "s": "é\n漢"})
    w.emit("transition", from_node="classify", to_node="reproduce", reason="next", revision=0)


@pytest.mark.postgres
def test_emit_writes_postgres_then_file(tmp_path: Path, pg_url: str) -> None:
    run_id = _run_id()
    with PgTraceSink(pg_url) as sink:
        w = TraceWriter(tmp_path / "t.jsonl", run_id=run_id, model_id=MODEL, sink=sink)
        _emit3(w)
        rows = sink.events(run_id)
    lines = (tmp_path / "t.jsonl").read_text(encoding="utf-8").splitlines()
    assert rows == lines
    assert [e.seq for e in read_trace(tmp_path / "t.jsonl")] == [1, 2, 3]


class _BrokenSink:
    def insert(self, run_id: str, seq: int, type: str, ts: datetime, event_json: str) -> None:
        raise psycopg.OperationalError("connection lost")


def test_postgres_error_writes_nothing_to_file(tmp_path: Path) -> None:
    w = TraceWriter(tmp_path / "t.jsonl", run_id="r1", model_id=MODEL, sink=_BrokenSink())
    with pytest.raises(psycopg.OperationalError):
        w.emit("transition", from_node="START", to_node="classify", reason="next", revision=0)
    assert not (tmp_path / "t.jsonl").exists() or (tmp_path / "t.jsonl").read_text() == ""


@pytest.mark.postgres
def test_duplicate_seq_rejected(tmp_path: Path, pg_url: str) -> None:
    run_id = _run_id()
    with PgTraceSink(pg_url) as sink:
        TraceWriter(tmp_path / "a.jsonl", run_id=run_id, model_id=MODEL, sink=sink).emit(
            "transition", from_node="START", to_node="classify", reason="next", revision=0
        )
        again = TraceWriter(tmp_path / "b.jsonl", run_id=run_id, model_id=MODEL, sink=sink)
        with pytest.raises(psycopg.errors.UniqueViolation):
            again.emit("transition", from_node="START", to_node="x", reason="next", revision=0)


@pytest.mark.postgres
def test_resume_continues_seq(tmp_path: Path, pg_url: str) -> None:
    run_id = _run_id()
    with PgTraceSink(pg_url) as sink:
        _emit3(TraceWriter(tmp_path / "a.jsonl", run_id=run_id, model_id=MODEL, sink=sink))
        assert sink.max_seq(run_id) == 3
        assert sink.max_seq(_run_id()) == 0
        b = TraceWriter(
            tmp_path / "b.jsonl", run_id=run_id, model_id=MODEL, sink=sink,
            start_seq=sink.max_seq(run_id),
        )  # fmt: skip
        ev = b.emit("transition", from_node="reproduce", to_node="END", reason="x", revision=0)
    assert ev.seq == 4


@pytest.mark.postgres
def test_export_rebuilds_jsonl(tmp_path: Path, pg_url: str) -> None:
    run_id = _run_id()
    with PgTraceSink(pg_url) as sink:
        _emit3(TraceWriter(tmp_path / "a.jsonl", run_id=run_id, model_id=MODEL, sink=sink))
        n = export_trace(sink, run_id, tmp_path / "out.jsonl")
    assert n == 3
    assert (tmp_path / "out.jsonl").read_bytes() == (tmp_path / "a.jsonl").read_bytes()


def test_trace_store_has_no_update_or_delete() -> None:
    src = (REPO / "src" / "cifixer" / "store" / "trace_store.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(UPDATE|DELETE|TRUNCATE|DROP)\b", src, re.IGNORECASE)
    assert "ON CONFLICT" not in src.upper()


def test_export_script_refuses_overwrite(tmp_path: Path) -> None:
    import runpy

    out = tmp_path / "x.jsonl"
    out.write_text("keep\n", encoding="utf-8")
    mod = runpy.run_path(str(REPO / "scripts" / "export_trace.py"))
    with pytest.raises(SystemExit, match="exists"):
        mod["main"](["--run-id", "r", "--out", str(out)])
    assert out.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.postgres
def test_run_ids_and_last_run_end(tmp_path: Path, pg_url: str) -> None:
    # M5 Task 5: the harness resumes from the Postgres mirror.
    prefix = f"m5t-{uuid.uuid4().hex[:8]}"
    done, open_ = f"{prefix}-a", f"{prefix}-b"
    with PgTraceSink(pg_url) as sink:
        w = TraceWriter(tmp_path / "a.jsonl", run_id=done, model_id=MODEL, sink=sink)
        _emit3(w)
        w.emit("run_end", stop_reason=None, error="ExecutorUnavailable: down", revisions=0,
               llm_calls=1, tokens_in=1, tokens_out=1, wall_s=1.0, malformed_tool_calls=0,
               patch_sha256=None, files_touched=[], verification=None)  # fmt: skip
        _emit3(TraceWriter(tmp_path / "b.jsonl", run_id=open_, model_id=MODEL, sink=sink))
        assert sink.run_ids(prefix) == [done, open_]
        end = sink.last_run_end(done)
        assert end is not None and end.error == "ExecutorUnavailable: down"
        assert end.stop_reason is None
        assert sink.last_run_end(open_) is None
        assert sink.run_ids(prefix + "-zz") == []
