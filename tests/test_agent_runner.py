"""Runner (M3 Task 6): dev.v1-only guard, model pin, run_start/run_end framing, error paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from cifixer.agent.executor_client import SessionLost
from cifixer.agent.llm import PINNED_MODEL_ID, LLMUnavailable, ModelPinError
from cifixer.agent.runner import load_dev_jobs, run_job
from cifixer.agent.trace import read_trace
from cifixer.config import Settings, load_settings
from tests.agent_fakes import FakeExecutor, ScriptedLLM, applied, exec_out, reply, verified

JOB_ID = "bugsinpy:luigi-21"  # dev.v1, single pytest command
DIFF = "--- a/luigi/x.py\n+++ b/luigi/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    return load_settings(tmp_path / "none.env")


def _fail_out() -> str:
    sig = load_dev_jobs()[1][JOB_ID].failure_signature
    return f"=== short test summary info ===\nFAILED {sig.test_id} - {sig.exception_type}: x\n"


def _script(verify_ok: bool = True) -> list:
    return [
        reply('{"failure_class": "code"}'),
        reply('{"hypotheses": [{"file": "luigi/x.py", "reason": "r", "rank": 1}]}'),
        reply(None, [("apply_patch", json.dumps({"diff": DIFF}))]),
    ]


def _run(tmp_path: Path, settings: Settings, llm_factory, executor, condition: str = "FULL"):  # noqa: ANN001, ANN202
    return run_job(
        JOB_ID, condition, settings=settings, trace_dir=tmp_path / "traces",
        executor=executor, llm_factory=llm_factory, checkpointer=InMemorySaver(),
        run_id="r-test",
    )  # fmt: skip


def _scripted(replies):  # noqa: ANN001, ANN202
    return lambda trace: ScriptedLLM(replies, trace)


def test_refuses_jobs_v1_ids(tmp_path: Path, settings: Settings) -> None:
    with pytest.raises(SystemExit, match="dev.v1"):
        run_job(
            "bugsinpy:black-10", "FULL", settings=settings, trace_dir=tmp_path,
            executor=FakeExecutor(), llm_factory=_scripted([]), checkpointer=InMemorySaver(),
        )  # fmt: skip


def test_refuses_wrong_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_ID", "nvidia/other")
    s = load_settings(tmp_path / "none.env")
    with pytest.raises(ModelPinError):
        _run(tmp_path, s, _scripted([]), FakeExecutor())


def test_run_start_and_single_run_end(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(
        execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied("f" * 64)],
        verifies=[verified(True)],
    )  # fmt: skip
    summary = _run(tmp_path, settings, _scripted(_script()), ex)
    events = read_trace(tmp_path / "traces" / "r-test.jsonl")
    assert events[0].type == "run_start" and events[-1].type == "run_end"
    assert [e.type for e in events].count("run_end") == 1
    start, end = events[0], events[-1]
    assert start.job_id == JOB_ID and start.manifest_version == "dev.v1"
    assert start.request_params["temperature"] == 1.0
    assert start.budgets["rate_per_min"] == 6
    assert set(start.prompt_sha256) >= {"system.md", "patch.md"}
    assert end.stop_reason == "fixed" and end.error is None
    assert end.patch_sha256 == "f" * 64
    assert end.files_touched == ["luigi/x.py"]
    assert end.llm_calls == 3
    assert summary.fixed is True
    assert ex.deleted == ["s1"]
    transitions = [(e.from_node, e.to_node) for e in events if e.type == "transition"]
    assert transitions[-1] == ("request_approval", "INTERRUPT")


def test_llm_error_recorded_in_run_end(tmp_path: Path, settings: Settings) -> None:
    # Review Focus 2: the run ends with the error, no stop reason, session deleted.
    class Down:
        def complete(self, *a: object, **k: object):  # noqa: ANN202
            raise LLMUnavailable("model endpoint failed after 3 retries: 503")

    ex = FakeExecutor()
    _run(tmp_path, settings, lambda trace: Down(), ex)
    end = read_trace(tmp_path / "traces" / "r-test.jsonl")[-1]
    assert end.type == "run_end"
    assert end.stop_reason is None
    assert end.error.startswith("LLMUnavailable")
    assert ex.deleted == ["s1"]


def test_session_lost_recorded(tmp_path: Path, settings: Settings) -> None:
    # Review Focus 3.
    ex = FakeExecutor()

    def lost(*a: object, **k: object):  # noqa: ANN202
        raise SessionLost("executor session lost: s1")

    ex.exec = lost  # type: ignore[method-assign]
    _run(tmp_path, settings, _scripted([reply('{"failure_class": "code"}')]), ex)
    end = read_trace(tmp_path / "traces" / "r-test.jsonl")[-1]
    assert "executor session lost" in end.error
    assert end.stop_reason is None


def test_a1_sets_max_revisions_0(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(
        execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied()],
        verifies=[verified(False)],
    )  # fmt: skip
    summary = _run(tmp_path, settings, _scripted(_script()), ex, condition="A1")
    start = read_trace(tmp_path / "traces" / "r-test.jsonl")[0]
    assert (start.condition, start.max_revisions) == ("A1", 0)
    assert summary.stop_reason == "max_revisions"


def test_git_sha_from_file_in_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # OpenShell does not pass image ENV into the sandbox, so the image stores the sha in a file.
    import cifixer.agent.runner as runner

    monkeypatch.delenv("CIFIXER_GIT_SHA", raising=False)
    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    (tmp_path / "GIT_SHA").write_text("abc123\n", encoding="utf-8")
    assert runner._git_sha() == "abc123"


def test_unexpected_error_still_writes_run_end_then_raises(
    tmp_path: Path, settings: Settings
) -> None:
    # Self-review finding: every trace ends with exactly one run_end, even when a bug escapes.
    class Broken:
        def complete(self, *a: object, **k: object):  # noqa: ANN202
            raise KeyError("bug in a node")

    ex = FakeExecutor()
    with pytest.raises(KeyError, match="bug in a node"):
        _run(tmp_path, settings, lambda trace: Broken(), ex)
    events = read_trace(tmp_path / "traces" / "r-test.jsonl")
    assert [e.type for e in events].count("run_end") == 1
    assert events[-1].error.startswith("KeyError")
    assert ex.deleted == ["s1"]


def test_files_touched_includes_edit_paths(tmp_path: Path, settings: Settings) -> None:
    edit = {"path": "luigi/y.py", "old": "a", "new": "b"}
    script = [
        reply('{"failure_class": "code"}'),
        reply('{"hypotheses": [{"file": "luigi/y.py", "reason": "r", "rank": 1}]}'),
        reply(None, [("apply_edit", json.dumps(edit))]),
        reply("done"),
    ]
    ex = FakeExecutor(
        execs=[exec_out(_fail_out(), exit_code=1)], edits=[applied("e" * 64)],
        verifies=[verified(True)],
    )  # fmt: skip
    _run(tmp_path, settings, _scripted(script), ex)
    end = read_trace(tmp_path / "traces" / "r-test.jsonl")[-1]
    assert end.files_touched == ["luigi/y.py"]
    assert end.patch_sha256 == "e" * 64


# ---- M5 Task 5: jobs.v1 and A2 under an eval context; run_start identity fields ----


def _ctx(**kw: object):  # noqa: ANN202
    from cifixer.agent.runner import EvalContext

    base = dict(series="m5p", executor_sha="e" * 40, agent_core_sha256="d" * 64, run_idx=2,
                attempt=1)  # fmt: skip
    return EvalContext(**(base | kw))  # type: ignore[arg-type]


def test_jobs_v1_refused_without_eval_ctx(tmp_path: Path, settings: Settings) -> None:
    with pytest.raises(SystemExit, match="eval context"):
        run_job(
            "bugsinpy:black-10", "FULL", settings=settings, trace_dir=tmp_path,
            executor=FakeExecutor(), llm_factory=_scripted([]), checkpointer=InMemorySaver(),
            manifest="jobs.v1",
        )  # fmt: skip


def test_eval_ctx_written_to_run_start(tmp_path: Path, settings: Settings) -> None:
    from cifixer.agent.runner import load_jobs

    job = load_jobs("jobs.v1")[1]["bugsinpy:black-10"]
    out = f"FAILED {job.failure_signature.test_id} - {job.failure_signature.exception_type}: x\n"
    ex = FakeExecutor(execs=[exec_out(out, exit_code=1)])
    run_job(
        "bugsinpy:black-10", "FULL", settings=settings, trace_dir=tmp_path / "traces",
        executor=ex, llm_factory=_scripted([reply("not json")] * 4),
        checkpointer=InMemorySaver(), run_id="r-eval", manifest="jobs.v1", eval_ctx=_ctx(),
    )  # fmt: skip
    start = read_trace(tmp_path / "traces" / "r-eval.jsonl")[0]
    assert start.manifest_version == "jobs.v1"
    assert (start.series, start.executor_sha, start.agent_core_sha256) == (
        "m5p",
        "e" * 40,
        "d" * 64,
    )
    assert (start.run_idx, start.attempt) == (2, 1)


def test_a2_condition_keeps_three_revisions(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(
        execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied("f" * 64)],
        verifies=[verified(True)],
    )  # fmt: skip
    _run(tmp_path, settings, _scripted(_script()), ex, condition="A2")
    start = read_trace(tmp_path / "traces" / "r-test.jsonl")[0]
    assert (start.condition, start.max_revisions) == ("A2", 3)
    assert start.executor_sha is None and start.run_idx is None  # dev runs carry no eval context


def test_eval_run_id_format() -> None:
    from cifixer.agent.runner import eval_run_id

    rid = eval_run_id("m5", "bugsinpy:black-10", "A2", 3, 2)
    assert rid.startswith("m5-black-10-A2-r3-a2-") and len(rid.rsplit("-", 1)[1]) == 6


def test_committed_traces_still_validate() -> None:
    from tests.conftest import REPO

    paths = [
        p
        for d in ("m3", "m3b", "m3c", "m4")
        for p in (REPO / "evals" / "traces" / d).rglob("*.jsonl")
    ]
    assert len(paths) >= 30
    for p in paths:
        assert read_trace(p)[0].type == "run_start", p
