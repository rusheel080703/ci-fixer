"""LangGraph checkpoints in Postgres (SPEC §3 Persistence). `thread_id = run_id`. The sandbox
reaches Postgres as host.openshell.internal:5432 (G1 allows only that port); on the host the same
database is at 127.0.0.1:5432 (`host_side_url`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

from langgraph.checkpoint.postgres import PostgresSaver

SANDBOX_HOST = "host.openshell.internal"


def host_side_url(url: str) -> str:
    """The checkpoint URL as seen from the host: `host.openshell.internal` -> 127.0.0.1."""
    parts = urlsplit(url)
    if parts.hostname != SANDBOX_HOST:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.replace(SANDBOX_HOST, "127.0.0.1")))


@contextmanager
def make_checkpointer(url: str) -> Iterator[PostgresSaver]:
    with PostgresSaver.from_conn_string(url) as saver:
        saver.setup()
        yield saver
