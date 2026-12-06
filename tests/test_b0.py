"""M5 Task 6: B0 = one LLM call, no tools, code from traceback lines only, the same apply_patch /
checker and verify (SPEC §10.1)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.runner import EvalContext, load_dev_jobs
from cifixer.agent.trace import check_trace_complete, eval_record_fields, read_trace
from cifixer.config import Settings, load_settings
from evals import freeze
from evals.b0_single_shot import B0_PROMPT, b0_prompt_hash, parse_b0_reply, run_b0
from tests.agent_fakes import (
    FakeExecutor,
    ScriptedLLM,
    applied,
    exec_out,
    rejected,
    reply,
    verified,
)

JOB_ID = "bugsinpy:luigi-21"
CTX = EvalContext(series="m5p", executor_sha="e" * 40, agent_core_sha256="d" * 64, run_idx=1,
                  attempt=1)  # fmt: skip
EDITS = {"edits": [{"path": "luigi/interface.py", "old": "a = 1", "new": "a = 2"},
                   {"path": "luigi/x.py", "old": "b", "new": "c"}]}  # fmt: skip
DIFF = "--- a/luigi/x.py\n+++ b/luigi/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    return load_settings(tmp_path / "none.env")


def _fail_out() -> str:
    sig = load_dev_jobs()[1][JOB_ID].failure_signature
    return (
        f'  File "/work/repo/luigi/interface.py", line 40, in run\n'
        f"=== short test summary info ===\nFAILED {sig.test_id} - {sig.exception_type}: x\n"
    )


def _json_reply(obj: object) -> str:
    return f"Here is the fix.\n```json\n{json.dumps(obj)}\n```\n"


def _run(
    tmp_path: Path, settings: Settings, replies, ex: FakeExecutor, llm_box: list | None = None
):  # noqa: ANN001, ANN202
    def factory(trace):  # noqa: ANN001, ANN202
        llm = ScriptedLLM(replies, trace)
        if llm_box is not None:
            llm_box.append(llm)
        return llm

    summary = run_b0(
        JOB_ID, settings=settings, trace_dir=tmp_path / "traces", executor=ex,
        llm_factory=factory, manifest="dev.v1", eval_ctx=CTX, run_id="b0-test", sink=None,
    )  # fmt: skip
    return summary, read_trace(tmp_path / "traces" / "b0-test.jsonl")


# ---- parsing --------------------------------------------------------------------------------------


def test_parse_b0_reply_edits() -> None:
    p = parse_b0_reply(_json_reply(EDITS))
    assert p.parse_error is None and p.diff is None
    assert p.edits == EDITS["edits"]


def test_parse_b0_reply_diff() -> None:
    p = parse_b0_reply(f"Fix:\n```diff\n{DIFF}```\n")
    assert p.parse_error is None and p.edits is None and p.diff == DIFF


def test_parse_b0_reply_none() -> None:
    assert parse_b0_reply("I think the bug is in x.").parse_error == "no edits or diff block"
    assert parse_b0_reply("").parse_error == "no edits or diff block"


def test_parse_b0_reply_both() -> None:
    text = _json_reply(EDITS) + f"```diff\n{DIFF}```\n"
    assert parse_b0_reply(text).parse_error == "both edits and diff"


def test_parse_b0_reply_too_many_or_invalid() -> None:
    six = {"edits": [{"path": "a.py", "old": "x", "new": "y"}] * 6}
    assert parse_b0_reply(_json_reply(six)).parse_error == "more than 5 edits"
    bad = parse_b0_reply("```json\n{not json}\n```")
    assert bad.parse_error is not None and bad.parse_error.startswith("invalid edits json")
    missing = parse_b0_reply(_json_reply({"edits": [{"path": "a.py", "old": "x"}]}))
    assert missing.parse_error is not None and missing.parse_error.startswith("invalid edits json")


# ---- the run ----------------------------------------------------------------------------------------


def test_b0_one_llm_call_no_tools_traceback_context(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], edits=[applied(), applied()],
                      verifies=[verified(True)])  # fmt: skip
    box: list = []
    summary, events = _run(tmp_path, settings, [reply(_json_reply(EDITS))], ex, box)
    llm = box[0]
    assert len(llm.seen) == 1 and llm.tools_seen == [[]]
    assert llm.seen[0][0] == "b0"
    assert not [e for e in events if e.type == "node_output" and e.node == "localize"]
    reads = [c[1] for c in ex.calls if c[0] == "exec" and c[1][:2] == ["sed", "-n"]]
    assert reads and all(r[-1] == "luigi/interface.py" for r in reads)  # the traceback's file only
    user = llm.seen[0][1][-1]["content"]
    assert "luigi/interface.py" in user and "FAILED" in user
    assert summary.fixed is True and summary.stop_reason == "fixed"
    assert check_trace_complete(events) == []
    start = events[0]
    assert (start.condition, start.max_revisions, start.prompt_sha256) == (
        "B0",
        0,
        b0_prompt_hash(),
    )
    assert (start.executor_sha, start.run_idx) == ("e" * 40, 1)
    assert events[-1].files_touched == ["luigi/interface.py", "luigi/x.py"]


def test_b0_diff_path(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied()],
                      verifies=[verified(False)])  # fmt: skip
    summary, events = _run(tmp_path, settings, [reply(f"```diff\n{DIFF}```")], ex)
    assert [c[0] for c in ex.model_calls] == ["create_session", "exec", "apply_patch", "verify"]
    assert summary.stop_reason == "max_revisions" and summary.fixed is False
    assert events[-1].files_touched == ["luigi/x.py"]


def test_b0_refused_edit_no_verify(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(
        execs=[exec_out(_fail_out(), exit_code=1)], edits=[rejected("P4"), rejected("P4")]
    )
    summary, events = _run(tmp_path, settings, [reply(_json_reply(EDITS))], ex)
    assert "verify" not in [c[0] for c in ex.calls]
    assert summary.stop_reason == "max_revisions"
    assert events[-1].files_touched == []
    assert ex.deleted == ["s1"]


def test_b0_parse_error_recorded_no_apply(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)])
    summary, events = _run(tmp_path, settings, [reply("no idea")], ex)
    out = [e for e in events if e.type == "node_output" and e.node == "b0"][0]
    assert out.data == {"parse_error": "no edits or diff block", "n_edits": 0, "has_diff": False}
    assert [c[0] for c in ex.model_calls] == ["create_session", "exec"]
    assert summary.stop_reason == "max_revisions"


def test_b0_not_reproducible_makes_no_llm_call(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(execs=[exec_out("all passed", exit_code=0)])
    box: list = []
    summary, _ = _run(tmp_path, settings, [], ex, box)
    assert box[0].seen == []
    assert summary.stop_reason == "not_reproducible" and summary.llm_calls == 0


def test_b0_record_fields(tmp_path: Path, settings: Settings) -> None:
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied()],
                      verifies=[verified(True)])  # fmt: skip
    _, events = _run(tmp_path, settings, [reply(f"```diff\n{DIFF}```")], ex)
    rec = eval_record_fields(events)
    assert rec["condition"] == "B0" and rec["failure_class"] is None
    assert rec["reproduced"] is True and rec["fixed"] is True and rec["llm_calls"] == 1


def test_b0_hash_matches_record() -> None:
    want = hashlib.sha256(B0_PROMPT.read_bytes()).hexdigest()
    assert b0_prompt_hash() == {"b0.md": want}
    assert freeze.load_m5_record()["b0_prompt_sha256"] == b0_prompt_hash()


def test_parse_b0_reply_unclosed_final_block() -> None:
    # M5 pilot finding (black-17): the reply ended after a complete JSON object with no closing fence.
    text = "The fix.\n\n```json\n" + json.dumps(EDITS)
    p = parse_b0_reply(text)
    assert p.parse_error is None and p.edits == EDITS["edits"]
    assert parse_b0_reply(f"```diff\n{DIFF}").diff == DIFF
    both = _json_reply(EDITS) + f"```diff\n{DIFF}"
    assert parse_b0_reply(both).parse_error == "both edits and diff"


def test_parse_b0_reply_bash_block_is_not_a_patch() -> None:
    # M5 pilot finding (thefuck-10): the model asked to run commands in ```bash blocks.
    p = parse_b0_reply("Let me look first.\n\n```bash\ncat thefuck/rules/man.py\n```\n")
    assert p.parse_error == "no edits or diff block"
