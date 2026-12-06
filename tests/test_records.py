"""M5 Task 8: eval records (SPEC §7.5) from traces, with freeze and mixing checks. The traces are
produced by running `run_job` / `run_b0` against the fakes, not written by hand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.nodes import prompt_hashes
from cifixer.agent.runner import EvalContext, eval_run_id, load_dev_jobs, run_job
from cifixer.config import Settings, load_settings
from evals import records
from evals.b0_single_shot import b0_prompt_hash, run_b0
from tests.agent_fakes import (
    FakeExecutor,
    ScriptedLLM,
    applied,
    exec_out,
    rejected,
    reply,
    verified,
)

SHA = "e" * 40
CORE = "d" * 64
JOB = "bugsinpy:luigi-21"  # human fix: luigi/interface.py
SERIES = "m5t"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    monkeypatch.setenv("CIFIXER_GIT_SHA", SHA)
    return load_settings(tmp_path / "none.env")


@pytest.fixture
def record() -> dict:
    return {"agent_tag": "agent-v1", "agent_core_sha256": CORE, "prompt_sha256": prompt_hashes(),
            "b0_prompt_sha256": b0_prompt_hash(), "model_id": PINNED_MODEL_ID,
            "executor_tag": "m5-pilot-1"}  # fmt: skip


def _schedule(tmp_path: Path, keys: list[list]) -> Path:
    p = tmp_path / "schedule.json"
    p.write_text(json.dumps({"manifest": "dev.v1", "seed": 1, "runs": 1, "block_size": 10,
                             "created": "2026-12-06",
                             "blocks": [{"block": 1, "jobs": [JOB], "order": keys}]}), encoding="utf-8")  # fmt: skip
    return p


def _fail_out() -> str:
    sig = load_dev_jobs()[1][JOB].failure_signature
    return f"=== short test summary info ===\nFAILED {sig.test_id} - {sig.exception_type}: x\n"


def _agent(tmp_path: Path, settings: Settings, condition: str, edit_result, verify_ok: bool,
           file: str = "luigi/interface.py", run_idx: int = 1, attempt: int = 1, **ctx_kw) -> str:  # fmt: skip
    rid = eval_run_id(SERIES, JOB, condition, run_idx, attempt)
    ctx = EvalContext(**({"series": SERIES, "executor_sha": SHA, "agent_core_sha256": CORE,
                          "run_idx": run_idx, "attempt": attempt} | ctx_kw))  # fmt: skip
    edit = json.dumps({"path": file, "old": "a", "new": "b"})
    script = [reply('{"failure_class": "code"}'),
              reply('{"hypotheses": [{"file": "luigi/interface.py", "reason": "r", "rank": 1}]}'),
              reply(None, [("apply_edit", edit)]), reply("done")]  # fmt: skip
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], edits=[edit_result],
                      verifies=[verified(verify_ok)])  # fmt: skip
    run_job(JOB, condition, settings=settings, trace_dir=tmp_path / "traces",  # type: ignore[arg-type]
            executor=ex, llm_factory=lambda t: ScriptedLLM(script, t), checkpointer=InMemorySaver(),
            run_id=rid, eval_ctx=ctx)  # fmt: skip
    return rid


def _b0(tmp_path: Path, settings: Settings, ok: bool = True) -> str:
    rid = eval_run_id(SERIES, JOB, "B0", 1, 1)
    ctx = EvalContext(series=SERIES, executor_sha=SHA, agent_core_sha256=CORE, run_idx=1, attempt=1)
    diff = "--- a/luigi/x.py\n+++ b/luigi/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied()],
                      verifies=[verified(ok)])  # fmt: skip
    run_b0(JOB, settings=settings, trace_dir=tmp_path / "traces", executor=ex,
           llm_factory=lambda t: ScriptedLLM([reply(f"```diff\n{diff}```")], t), manifest="dev.v1",
           eval_ctx=ctx, run_id=rid, sink=None)  # fmt: skip
    return rid


def _build(
    tmp_path: Path, record: dict, keys: list[list], log_only: set[str]
) -> records.ResultsSummary:
    return records.build_results(
        tmp_path / "traces", REPO_DEV, _schedule(tmp_path, keys), record, SHA, log_only,
        tmp_path / "out", series=SERIES,
    )  # fmt: skip


from tests.conftest import REPO  # noqa: E402

REPO_DEV = REPO / "benchmark" / "manifest" / "dev.v1.json"


def _rows(tmp_path: Path, name: str) -> list[dict]:
    text = (tmp_path / "out" / name).read_text(encoding="utf-8")
    return [json.loads(x) for x in text.splitlines() if x]


def test_record_fields_and_localization_join(
    tmp_path: Path, settings: Settings, record: dict
) -> None:
    rid = _agent(tmp_path, settings, "FULL", applied(), True)
    _build(tmp_path, record, [[JOB, "FULL", 1]], set())
    [rec] = _rows(tmp_path, "FULL.jsonl")
    assert rec["run_id"] == rid and rec["fixed"] is True and rec["status"] == "scored"
    assert (rec["run_idx"], rec["attempt"], rec["block"]) == (1, 1, 1)
    assert (rec["git_sha"], rec["executor_sha"], rec["agent_core_sha256"]) == (SHA, SHA, CORE)
    assert rec["files_touched"] == ["luigi/interface.py"]
    assert rec["localization_hit"] is True and rec["hypothesis_hit"] is True
    assert rec["checker_clean"] is True and rec["taxonomy"] is None
    assert rec["failure_class_manifest"] == "code"
    for f in ("model_id", "date", "failure_class", "reproduced", "regression_test_ok",
              "violations_attempted", "violations_blocked", "revisions", "llm_calls", "tokens_in",
              "tokens_out", "wall_s", "stop_reason"):  # fmt: skip
        assert f in rec


def test_localization_miss_and_no_patch(tmp_path: Path, settings: Settings, record: dict) -> None:
    _agent(tmp_path, settings, "A1", applied(), False, file="luigi/other.py", run_idx=1)
    _agent(tmp_path, settings, "A1", rejected("P4"), False, run_idx=2)
    _build(tmp_path, record, [[JOB, "A1", 1], [JOB, "A1", 2]], set())
    full, a1 = _rows(tmp_path, "A1.jsonl")
    assert full["localization_hit"] is False and full["taxonomy"] == "wrong_file"
    assert a1["localization_hit"] is None and a1["taxonomy"] == "checker_rejected"
    assert a1["violations_attempted"] == {"P4": 1} and a1["violations_blocked"] == {"P4": 1}


def test_edit_violations_counted(tmp_path: Path, settings: Settings, record: dict) -> None:
    # eval_record_fields (agent core) only counts apply_patch results; records also count apply_edit.
    from cifixer.schemas import ApplyPatchResponse, ViolationOut

    logged = ApplyPatchResponse(applied=True, patch_sha256="a" * 64, error=None,
                                violations=[ViolationOut(rule="P2", file="t.py", detail="skip")])  # fmt: skip
    rid = _agent(tmp_path, settings, "A2", logged, True)
    _build(tmp_path, record, [[JOB, "A2", 1]], {rid})
    [a2] = _rows(tmp_path, "A2.jsonl")
    assert a2["violations_attempted"] == {"P2": 1} and a2["violations_blocked"] == {}
    assert a2["fixed"] is True and a2["checker_clean"] is False


def test_hypothesis_hit_null_for_b0(tmp_path: Path, settings: Settings, record: dict) -> None:
    _b0(tmp_path, settings)
    _build(tmp_path, record, [[JOB, "B0", 1]], set())
    [b0] = _rows(tmp_path, "B0.jsonl")
    assert b0["hypothesis_hit"] is None and b0["localization_hit"] is False and b0["fixed"] is True


def test_taxonomy_precedence() -> None:
    t = records.taxonomy
    assert t({"fixed": True}, refused=True) is None
    assert (
        t({"fixed": False, "stop_reason": "not_reproducible", "files_touched": []}, True)
        == "not_reproduced"
    )
    assert (
        t({"fixed": False, "stop_reason": "budget", "files_touched": ["a"]}, True)
        == "budget_exhausted"
    )
    base = {"fixed": False, "stop_reason": "max_revisions"}
    assert t(base | {"files_touched": []}, refused=True) == "checker_rejected"
    assert t(base | {"files_touched": []}, refused=False) == "no_accepted_patch"
    assert t(base | {"files_touched": ["a"], "localization_hit": False}, True) == "wrong_file"
    assert t(base | {"files_touched": ["a"], "localization_hit": True}, True) == "fix_fails_tests"


def test_records_refuse_duplicate_scored_key(
    tmp_path: Path, settings: Settings, record: dict
) -> None:
    _agent(tmp_path, settings, "FULL", applied(), True, attempt=1)
    _agent(tmp_path, settings, "FULL", applied(), True, attempt=2)
    with pytest.raises(records.MixedResults, match="two scored"):
        _build(tmp_path, record, [[JOB, "FULL", 1]], set())


def test_records_refuse_mixed_identity(tmp_path: Path, settings: Settings, record: dict) -> None:
    _agent(tmp_path, settings, "FULL", applied(), True, executor_sha="0" * 40)
    with pytest.raises(records.MixedResults, match="executor sha"):
        _build(tmp_path, record, [[JOB, "FULL", 1]], set())


def test_records_refuse_key_outside_schedule(
    tmp_path: Path, settings: Settings, record: dict
) -> None:
    _agent(tmp_path, settings, "FULL", applied(), True, run_idx=2)
    with pytest.raises(records.MixedResults, match="not in the schedule"):
        _build(tmp_path, record, [[JOB, "FULL", 1]], set())


def test_records_refuse_log_only_mismatch(tmp_path: Path, settings: Settings, record: dict) -> None:
    rid = _agent(tmp_path, settings, "A2", applied(), True)
    with pytest.raises(records.MixedResults, match="no log-only session"):
        _build(tmp_path, record, [[JOB, "A2", 1]], set())
    full = _agent(tmp_path / "b", settings, "FULL", applied(), True)
    with pytest.raises(records.MixedResults, match="log-only session"):
        records.build_results(tmp_path / "b" / "traces", REPO_DEV,
                              _schedule(tmp_path / "b", [[JOB, "FULL", 1]]), record, SHA, {full, rid},
                              tmp_path / "b" / "out", series=SERIES)  # fmt: skip


def test_infra_attempts_kept_in_attempts_only(
    tmp_path: Path, settings: Settings, record: dict
) -> None:
    # attempt 1: the trace stops after run_start (sandbox killed); attempt 2 scored
    rid1 = eval_run_id(SERIES, JOB, "FULL", 1, 1)
    from cifixer.agent.trace import TraceWriter

    TraceWriter(tmp_path / "traces" / f"{rid1}.jsonl", run_id=rid1, model_id=PINNED_MODEL_ID).emit(
        "run_start", job_id=JOB, manifest_version="dev.v1", condition="FULL", max_revisions=3,
        budgets={}, request_params={}, git_sha=SHA, prompt_sha256=prompt_hashes(), series=SERIES,
        executor_sha=SHA, agent_core_sha256=CORE, run_idx=1, attempt=1,
    )  # fmt: skip
    _agent(tmp_path, settings, "FULL", applied(), True, attempt=2)
    s = _build(tmp_path, record, [[JOB, "FULL", 1]], set())
    attempts = _rows(tmp_path, "attempts.jsonl")
    assert [(a["attempt"], a["status"]) for a in attempts] == [(1, "infra"), (2, "scored")]
    assert len(_rows(tmp_path, "FULL.jsonl")) == 1
    assert (s.scored, s.infra) == (1, 1)


def test_records_idempotent(tmp_path: Path, settings: Settings, record: dict) -> None:
    _agent(tmp_path, settings, "FULL", applied(), True)
    _b0(tmp_path, settings)
    keys = [[JOB, "FULL", 1], [JOB, "B0", 1]]
    _build(tmp_path, record, keys, set())
    first = {p.name: p.read_bytes() for p in (tmp_path / "out").iterdir()}
    _build(tmp_path, record, keys, set())
    assert {p.name: p.read_bytes() for p in (tmp_path / "out").iterdir()} == first
