"""Postgres checkpoints (SPEC §3): a run paused at request_approval is visible from a new graph
object on a new connection. Needs the compose Postgres (checkpoints-db on 127.0.0.1:5432)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import psycopg
import pytest

from cifixer.agent.budgets import Budget
from cifixer.agent.graph import build_graph
from cifixer.agent.state import Deps, JobView, initial_state
from cifixer.agent.trace import TraceWriter
from cifixer.config import load_settings
from cifixer.store.checkpointer import host_side_url, make_checkpointer
from tests.agent_fakes import FakeExecutor, ScriptedLLM, applied, exec_out, reply, verified

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
JOB = JobView(
    job_id="bugsinpy:demo-1",
    failing_command=["python", "-m", "pytest", "tests/test_x.py::test_a"],
    failure_signature={"test_id": "tests/test_x.py::test_a", "exception_type": "AssertionError"},
    provided_failing_tests=["tests/test_x.py::test_a"],
)
FAIL_OUT = "=== short test summary info ===\nFAILED tests/test_x.py::test_a - AssertionError: x\n"
DIFF = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


def test_host_side_url() -> None:
    url = "postgresql://u:p@host.openshell.internal:5432/checkpoints"
    assert host_side_url(url) == "postgresql://u:p@127.0.0.1:5432/checkpoints"
    assert host_side_url("postgresql://u:p@db:5432/x") == "postgresql://u:p@db:5432/x"


@pytest.fixture
def pg_url() -> str:
    url = host_side_url(load_settings().checkpoint_db_url)
    if not url:
        pytest.skip("CHECKPOINT_DB_URL not set")
    try:
        psycopg.connect(url, connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"checkpoint Postgres not reachable: {type(exc).__name__}")
    return url


@pytest.mark.postgres
def test_postgres_checkpoint_survives_new_graph(tmp_path: Path, pg_url: str) -> None:
    run_id = f"m3-test-{uuid.uuid4().hex[:12]}"
    trace = TraceWriter(tmp_path / "t.jsonl", run_id=run_id, model_id=MODEL)
    llm = ScriptedLLM(
        [
            reply('{"failure_class": "code"}'),
            reply('{"hypotheses": [{"file": "pkg/mod.py", "reason": "r", "rank": 1}]}'),
            reply(None, [("apply_patch", json.dumps({"diff": DIFF}))]),
        ],
        trace,
    )
    executor = FakeExecutor(
        execs=[exec_out(FAIL_OUT, exit_code=1)],
        applies=[applied("e" * 64)],
        verifies=[verified(True)],
    )
    deps = Deps(llm=llm, executor=executor, trace=trace, job=JOB)
    config = {"configurable": {"thread_id": run_id, "deps": deps}}
    state = initial_state(
        run_id=run_id, job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=Budget.new().as_state(),
    )  # fmt: skip
    with make_checkpointer(pg_url) as saver:
        build_graph(saver).invoke(state, config)

    with make_checkpointer(pg_url) as saver2:  # new connection, new graph object
        snap = build_graph(saver2).get_state({"configurable": {"thread_id": run_id}})
    assert snap.next == ("request_approval",)
    payload = snap.tasks[0].interrupts[0].value
    assert payload["patch_sha256"] == "e" * 64
    assert snap.values["budget"]["llm_calls"] == 3
