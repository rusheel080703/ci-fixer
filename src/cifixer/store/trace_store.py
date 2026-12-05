"""Trace events mirrored to Postgres (M4, R1): the checkpoints database, same role as the
checkpointer, so a run's trace survives deleting the sandbox. The local JSONL file is still
written; `export_trace` rebuilds it from here byte for byte (the event is stored as the exact JSON
line, not JSONB, which would reorder keys and reformat numbers).

Insert-only: rows are never changed or removed by code (source check in tests/test_trace_store.py).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import TracebackType

import psycopg

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_events(
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  ts TIMESTAMPTZ NOT NULL,
  event TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
)
"""


class PgTraceSink:
    def __init__(self, url: str) -> None:
        self._conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
        self.setup()

    def setup(self) -> None:
        self._conn.execute(_SCHEMA)

    def insert(self, run_id: str, seq: int, type: str, ts: datetime, event_json: str) -> None:
        self._conn.execute(
            "INSERT INTO trace_events(run_id, seq, type, ts, event) VALUES (%s, %s, %s, %s, %s)",
            (run_id, seq, type, ts, event_json),
        )

    def max_seq(self, run_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM trace_events WHERE run_id = %s", (run_id,)
        ).fetchone()
        assert row is not None
        return int(row[0])

    def events(self, run_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT event FROM trace_events WHERE run_id = %s ORDER BY seq", (run_id,)
        ).fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PgTraceSink:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def export_trace(sink: PgTraceSink, run_id: str, out: Path) -> int:
    """Write the run's events as JSONL (one line each, `\\n` endings). Returns the line count."""
    lines = sink.events(run_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as fh:
        fh.writelines(line + "\n" for line in lines)
    return len(lines)
