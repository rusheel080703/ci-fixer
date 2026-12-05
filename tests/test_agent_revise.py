"""M3c Task 3: revise hands the next node the failing tests' output, the applied diff and the
attempts so far; localize no longer keeps a stale malformed trigger; patch context reads the
files of the post-patch failure first. Scripted LLM and executor."""

from __future__ import annotations

import json
from pathlib import Path

from cifixer.agent import nodes
from cifixer.agent.budgets import Budget
from cifixer.agent.graph import after_localize
from cifixer.agent.nodes.common import build_messages
from cifixer.agent.nodes.revise import outcome
from cifixer.agent.patch_context import load_code_context
from cifixer.agent.state import Deps, JobView, initial_state
from cifixer.agent.trace import TraceWriter, read_trace
from tests.agent_fakes import FakeExecutor, ScriptedLLM, reply

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
JOB = JobView(
    job_id="bugsinpy:demo-1",
    failing_command=["python", "-m", "pytest", "tests/test_x.py::test_a"],
    failure_signature={"test_id": "tests/test_x.py::test_a", "exception_type": "AssertionError"},
    provided_failing_tests=["tests/test_x.py::test_a"],
)
EXCERPT = (
    "<<untrusted source=verify:provided>>\n"
    "Traceback (most recent call last):\n"
    '  File "/work/repo/pkg/a.py", line 40, in f\n'
    "    return g()\n"
    "AssertionError: EXCERPT-MARKER\n"
    "<<end source=verify:provided>>"
)
VERIFICATION = {
    "original_cmd_pass": False,
    "suite_new_failures": ["tests/test_y.py::test_b"],
    "p9": {"fails_before": True, "passes_after": False, "extra": {}},
    "failures": [{"test_id": "tests/test_x.py::test_a", "kind": "provided", "excerpt": EXCERPT}],
    "flags": [],
}
DIFF = "diff --git a/pkg/a.py b/pkg/a.py\n--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-x\n+y\n"


class Rig:
    def __init__(self, tmp_path: Path, replies=(), **executor) -> None:  # noqa: ANN001
        self.trace = TraceWriter(tmp_path / "t.jsonl", run_id="r1", model_id=MODEL)
        self.llm = ScriptedLLM(replies, self.trace)
        self.executor = FakeExecutor(**executor)
        self.deps = Deps(llm=self.llm, executor=self.executor, trace=self.trace, job=JOB)
        self.budget = Budget.new()
        self.state = initial_state(
            run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
            session_id="s1", budget=self.budget.as_state(),
        )  # fmt: skip

    def run(self, node: str) -> dict:
        update = getattr(nodes, node)(self.state, self.deps, self.budget)
        self.state = {**self.state, **update}
        return update


def _user(messages: list[dict]) -> str:
    return messages[-1]["content"]


def test_revise_fetches_diff_and_records_outcome(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [reply('{"summary": "keep the guard, default to sys.argv"}')])
    rig.executor.diff_text = DIFF
    rig.state |= {"verification": VERIFICATION, "last_trigger": "test_failure"}
    update = rig.run("revise")
    assert rig.executor.diff_calls == ["s1"]
    assert "+y" in update["accepted_diff"]
    entry = update["revision_log"][-1]
    assert entry["outcome"].startswith(
        "verify failed; provided tests still failing: ['tests/test_x.py::test_a']"
    )
    assert "new suite failures: ['tests/test_y.py::test_b']" in entry["outcome"]
    assert len(entry["diff_sha256"]) == 64
    assert entry["evidence"]["failing"] == ["tests/test_x.py::test_a"]
    assert "EXCERPT-MARKER" not in json.dumps(entry)  # excerpts are shown, not logged
    events = [e for e in read_trace(rig.trace.path) if e.type in ("tool_call", "tool_result")]
    assert [(e.type, e.tool) for e in events] == [
        ("tool_call", "workspace_diff"),
        ("tool_result", "workspace_diff"),
    ]
    revise_prompt = _user(rig.llm.seen[-1][1])
    assert "EXCERPT-MARKER" in revise_prompt and "+y" in revise_prompt


def test_revise_with_empty_diff_has_no_diff_section(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [reply('{"summary": "write something"}')])
    rig.state |= {"last_trigger": "no_patch"}
    update = rig.run("revise")
    assert update["accepted_diff"] is None
    assert update["revision_log"][-1]["outcome"] == "no accepted change in the patch step"
    assert "Current accepted diff" not in _user(rig.llm.seen[-1][1])


def test_outcome_per_trigger() -> None:
    base = initial_state(
        run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=Budget.new().as_state(),
    )  # fmt: skip
    checker = base | {
        "last_trigger": "checker",
        "last_apply": {"applied": False, "patch_sha256": "0" * 64, "error": None,
                       "violations": [{"rule": "P6", "file": "/x.py", "detail": "absolute path"}]},
    }  # fmt: skip
    assert outcome(checker) == "checker refused: P6 /x.py: absolute path"
    apply_err = base | {"last_trigger": "apply_error",
                        "last_apply": {"applied": False, "error": "old text not found",
                                       "violations": [], "patch_sha256": "0" * 64}}  # fmt: skip
    assert outcome(apply_err) == "apply error: old text not found"
    assert outcome(base | {"last_trigger": "malformed"}) == (
        "patch step ended on 3 malformed tool calls"
    )
    rejected = base | {"last_trigger": "rejected", "approval": {"note": "too broad"}}
    assert outcome(rejected) == "human reviewer rejected: too broad"


def test_build_messages_shows_failures_diff_and_tried() -> None:
    state = initial_state(
        run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=Budget.new().as_state(),
    )  # fmt: skip
    state |= {
        "last_trigger": "test_failure",
        "verification": VERIFICATION,
        "accepted_diff": "<<untrusted source=executor:diff>>\n+y\n<<end source=executor:diff>>",
        "revision_log": [
            {"n": 1, "trigger": "test_failure", "evidence": {}, "outcome": "verify failed; A",
             "diff_sha256": "a" * 64, "summary": "first idea"},
            {"n": 2, "trigger": "no_patch", "evidence": {}, "outcome": "no accepted change",
             "diff_sha256": "a" * 64, "summary": "second idea"},
        ],
    }  # fmt: skip
    text = _user(build_messages("patch", state, JOB))
    assert "## Tests failing after the current diff" in text
    assert "- tests/test_x.py::test_a (provided)" in text and "EXCERPT-MARKER" in text
    assert "## Current accepted diff" in text and "+y" in text
    assert "## Already tried" in text
    assert "1. test_failure: verify failed; A (diff aaaaaaaaaaaa). Summary: first idea" in text
    assert "2. no_patch:" in text
    assert "Revision log" not in text
    last_verification = text.split("## Last verification\n", 1)[1].split("\n## ", 1)[0]
    assert "EXCERPT-MARKER" not in last_verification  # excerpts only in their own section
    # the three new sections come in this order
    assert text.index("## Tests failing") < text.index("## Current accepted diff")
    assert text.index("## Current accepted diff") < text.index("## Already tried")


def test_build_messages_hides_last_apply_unless_checker() -> None:
    state = initial_state(
        run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=Budget.new().as_state(),
    )  # fmt: skip
    state["last_apply"] = {"applied": False, "error": "old text not found", "violations": [],
                           "patch_sha256": "0" * 64}  # fmt: skip
    state["last_trigger"] = "test_failure"
    assert "Last apply_patch result" not in _user(build_messages("revise", state, JOB))
    state["last_trigger"] = "apply_error"
    assert "Last apply_patch result" in _user(build_messages("revise", state, JOB))


def test_localize_clears_stale_malformed(tmp_path: Path) -> None:
    hyp = reply('{"hypotheses": [{"file": "pkg/a.py", "reason": "r", "rank": 1}]}')
    rig = Rig(tmp_path, [hyp])
    rig.state["last_trigger"] = "malformed"  # left by an earlier patch visit
    update = rig.run("localize")
    assert update["last_trigger"] is None
    assert after_localize(rig.state) == "patch"


def test_localize_keeps_other_triggers(tmp_path: Path) -> None:
    hyp = reply('{"hypotheses": [{"file": "pkg/a.py", "reason": "r", "rank": 1}]}')
    rig = Rig(tmp_path, [hyp])
    rig.state["last_trigger"] = "no_patch"
    rig.run("localize")
    assert rig.state["last_trigger"] == "no_patch"


def test_localize_own_malformed_routes_to_revise(tmp_path: Path) -> None:
    bad = reply(None, [("exec", json.dumps({"argv": "cat x | head"}))])
    rig = Rig(tmp_path, [bad, bad, bad])
    rig.run("localize")
    assert rig.state["last_trigger"] == "malformed"
    assert after_localize(rig.state) == "revise"


def test_patch_context_uses_failure_traceback_first(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.state |= {
        "last_trigger": "test_failure",
        "verification": VERIFICATION,
        "hypotheses": [{"file": "pkg/b.py", "reason": "r", "rank": 1, "lines": [10]}],
        "failing_output": '  File "/work/repo/pkg/c.py", line 5, in h\n',
    }
    load_code_context(rig.state, rig.deps, rig.budget)
    reads = [c[1] for c in rig.executor.calls if c[0] == "exec" and c[1] != ["cd"]]
    assert reads[0][-1] == "pkg/a.py" and "20,60p" in reads[0]
    assert any(r[-1] == "pkg/b.py" for r in reads)


def test_patch_context_ignores_failures_without_test_failure_trigger(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.state |= {
        "last_trigger": "checker",
        "verification": VERIFICATION,
        "hypotheses": [{"file": "pkg/b.py", "reason": "r", "rank": 1, "lines": [10]}],
    }
    load_code_context(rig.state, rig.deps, rig.budget)
    reads = [c[1] for c in rig.executor.calls if c[0] == "exec" and c[1] != ["cd"]]
    assert [r[-1] for r in reads] == ["pkg/b.py"]
