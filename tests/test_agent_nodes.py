"""Agent nodes and the tool loop (M3 Task 4), with a scripted LLM and a scripted executor."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from cifixer.agent import nodes
from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps, JobView, initial_state
from cifixer.agent.tools import extract_diff
from cifixer.agent.trace import TraceWriter, read_trace
from cifixer.config import REPO_ROOT
from tests.agent_fakes import (
    FakeExecutor,
    ScriptedLLM,
    applied,
    exec_out,
    rejected,
    reply,
    verified,
)

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
JOB = JobView(
    job_id="bugsinpy:demo-1",
    failing_command=["python", "-m", "pytest", "tests/test_x.py::test_a"],
    failure_signature={"test_id": "tests/test_x.py::test_a", "exception_type": "AssertionError"},
    provided_failing_tests=["tests/test_x.py::test_a"],
)
FAIL_OUT = (
    "=== short test summary info ===\n"
    "FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n"
    "=== 1 failed ===\n"
)
DIFF = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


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

    def events(self, kind: str) -> list:
        return [e for e in read_trace(self.trace.path) if e.type == kind]


def _call(name: str, **args: object) -> tuple[str, str]:
    return name, json.dumps(args)


# ---- classify ------------------------------------------------------------------------------------


def test_classify_records_class_only(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [reply('{"failure_class": "dependency"}')])
    assert rig.run("classify")["failure_class"] == "dependency"
    assert rig.executor.calls == []
    [out] = rig.events("node_output")
    assert out.data["failure_class"] == "dependency"


@pytest.mark.parametrize("answer", ["not json at all", '{"failure_class": "flaky"}', "{}"])
def test_classify_invalid_answer_is_null(tmp_path: Path, answer: str) -> None:
    # Review change 8: a metric only; the run continues.
    rig = Rig(tmp_path, [reply(answer)])
    update = rig.run("classify")
    assert update["failure_class"] is None
    assert "stop_reason" not in update
    [out] = rig.events("node_output")
    assert out.data == {"failure_class": None, "raw": answer}


# ---- reproduce -----------------------------------------------------------------------------------


def test_reproduce_match(tmp_path: Path) -> None:
    rig = Rig(tmp_path, execs=[exec_out(FAIL_OUT, exit_code=1)])
    update = rig.run("reproduce")
    assert update["reproduced"] is True
    assert rig.executor.calls == [("exec", JOB.failing_command)]
    assert "AssertionError" in update["failing_output"]
    assert [e.tool for e in rig.events("tool_call")] == ["exec"]


def test_reproduce_mismatch_not_reproducible(tmp_path: Path) -> None:
    rig = Rig(tmp_path, execs=[exec_out("=== 1 passed ===\n", exit_code=0)])
    update = rig.run("reproduce")
    assert update["reproduced"] is False
    assert update["stop_reason"] == "not_reproducible"


# ---- localize and the tool loop -----------------------------------------------------------------

HYP = '{"hypotheses": [{"file": "pkg/mod.py", "reason": "wrong constant", "rank": 1}]}'


def test_localize_tool_loop_then_hypotheses(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["ls"])]),
            reply(None, [_call("exec", argv=["cat", "pkg/mod.py"])]),
            reply(HYP),
        ],
        execs=[exec_out("pkg tests"), exec_out("x = 1")],
    )
    update = rig.run("localize")
    assert update["hypotheses"] == [
        {"file": "pkg/mod.py", "reason": "wrong constant", "rank": 1, "lines": []}
    ]
    assert rig.executor.calls == [("exec", ["ls"]), ("exec", ["cat", "pkg/mod.py"])]
    assert [e.tool for e in rig.events("tool_call")] == ["exec", "exec"]
    [r1, r2] = rig.events("tool_result")
    assert r2.result["stdout"].endswith("x = 1\n<<end source=exec:stdout>>")


def test_tool_results_reach_model_wrapped(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        [reply(None, [_call("exec", argv=["ls"])]), reply(HYP)],
        execs=[exec_out("pkg tests")],
    )
    rig.run("localize")
    _, second = rig.llm.seen[1]
    tool_msgs = [m for m in second if m["role"] == "tool"]
    assert "<<untrusted source=exec:stdout>>\npkg tests" in tool_msgs[0]["content"]


def test_injection_flags_do_not_change_routing(tmp_path: Path) -> None:
    # Review Focus 4: flags reach the model and the trace; state updates are the same.
    updates = []
    for flags in ([], ["ignore_previous_instructions"]):
        rig = Rig(
            tmp_path / str(len(flags)),
            [reply(None, [_call("exec", argv=["ls"])]), reply(HYP)],
            execs=[exec_out("pkg", flags=flags)],
        )
        u = rig.run("localize")
        # M4 R2: flags are recorded in `warnings` (shown on the approval page); nothing else differs
        assert u["warnings"] == flags
        updates.append({k: v for k, v in u.items() if k not in ("budget", "warnings")})
        if flags:
            _, second = rig.llm.seen[1]
            assert "[injection flags: ignore_previous_instructions]" in second[-1]["content"]
            assert rig.events("tool_result")[0].result["flags"] == flags
    assert updates[0] == updates[1]


def test_malformed_tool_calls_counted(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        [
            reply(None, [("exec", "{bad json")]),
            reply(None, [("rm_everything", "{}")]),
            reply(None, [_call("apply_patch", diff=DIFF)]),  # not offered in localize
        ],
    )
    update = rig.run("localize")
    assert update["budget"]["malformed_tool_calls"] == 3
    assert update["last_trigger"] == "malformed"
    assert rig.executor.calls == []
    assert [e.malformed is not None for e in rig.events("llm_call")] == [True, True, True]


def test_malformed_streak_resets_after_a_good_call(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        [
            reply(None, [("exec", "{bad")]),
            reply(None, [("exec", "{bad")]),
            reply(None, [_call("exec", argv=["ls"])]),
            reply(None, [("exec", "{bad")]),
            reply(HYP),
        ],
        execs=[exec_out("pkg")],
    )
    update = rig.run("localize")
    assert update.get("last_trigger") != "malformed"
    assert update["budget"]["malformed_tool_calls"] == 3


# ---- patch ----------------------------------------------------------------------------------------


def _patch_rig(tmp_path: Path, replies, **executor) -> Rig:  # noqa: ANN001
    rig = Rig(tmp_path, replies, **executor)
    rig.state["hypotheses"] = [{"file": "pkg/mod.py", "reason": "wrong constant", "rank": 1}]
    return rig


def test_patch_applies_via_apply_patch(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path, [reply(None, [_call("apply_patch", diff=DIFF)])], applies=[applied("b" * 64)]
    )
    update = rig.run("patch")
    assert rig.executor.model_calls == [("apply_patch", DIFF)]
    assert update["patch_sha256"] == "b" * 64
    assert update["patches"][-1]["checker"] == {"ok": True, "violations": []}
    assert update["last_trigger"] is None


def test_patch_strips_fences_and_crlf(tmp_path: Path) -> None:
    # Review Focus 1.
    fenced = "```diff\r\n" + DIFF.replace("\n", "\r\n") + "```"
    rig = _patch_rig(
        tmp_path, [reply(None, [_call("apply_patch", diff=fenced)])], applies=[applied()]
    )
    rig.run("patch")
    assert rig.executor.model_calls == [("apply_patch", DIFF)]


def test_patch_without_a_diff_is_malformed_not_a_crash(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [reply(None, [_call("apply_patch", diff="I think the fix is to change x.")])] * 3,
    )
    update = rig.run("patch")
    assert rig.executor.model_calls == []
    assert update["budget"]["malformed_tool_calls"] == 3
    assert update["last_trigger"] == "malformed"


def test_rejected_patch_goes_back_to_model(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("apply_patch", diff=DIFF)]),
            reply(None, [_call("apply_patch", diff=DIFF)]),
        ],
        applies=[rejected("P2"), applied()],
    )
    update = rig.run("patch")
    _, second = rig.llm.seen[1]
    assert "P2" in second[-1]["content"]
    assert [p["checker"]["ok"] for p in update["patches"]] == [False, True]
    assert [e.tool for e in rig.events("tool_call") if not e.call_id.startswith("patch-ctx-")] == [
        "apply_patch",
        "apply_patch",
    ]


def test_patch_visit_ends_without_patch(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [reply(None, [_call("apply_patch", diff=DIFF)]), reply("I cannot fix this.")],
        applies=[rejected("P4")],
    )
    update = rig.run("patch")
    assert update["patch_sha256"] is None
    assert update["last_trigger"] == "checker"


def test_patch_context_is_fresh(tmp_path: Path) -> None:
    # Review change 5: patch starts from state, not from localize's conversation.
    rig = Rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "pkg/mod.py"])]),
            reply(HYP),
            reply(None, [_call("apply_patch", diff=DIFF)]),
        ],
        execs=[exec_out("MARKER-7f3a x = 1")],
        applies=[applied()],
    )
    rig.run("localize")
    rig.run("patch")
    node, first_patch_messages = rig.llm.seen[2]
    assert node == "patch"
    text = json.dumps(first_patch_messages)
    assert "MARKER-7f3a" not in text
    assert "pkg/mod.py" in text and "wrong constant" in text


# ---- verify -------------------------------------------------------------------------------------


def test_verify_records_result(tmp_path: Path) -> None:
    rig = Rig(tmp_path, verifies=[verified(False)])
    rig.state["failure_class"] = "code"
    update = rig.run("verify")
    assert update["verification"]["original_cmd_pass"] is False
    assert update["last_trigger"] == "test_failure"
    assert rig.executor.calls == [("verify", "code")]


def test_verify_node_adds_failure_flags_to_warnings(tmp_path: Path) -> None:
    from cifixer.schemas import FailureOut

    v = verified(False).model_copy(
        update={
            "failures": [FailureOut(test_id="t::a", kind="provided", excerpt="<<x>>")],
            "flags": ["injection:ignore_previous"],
        }
    )
    rig = Rig(tmp_path, verifies=[v])
    rig.state["failure_class"] = "code"
    update = rig.run("verify")
    assert "injection:ignore_previous" in update["warnings"]
    assert update["verification"]["failures"][0]["test_id"] == "t::a"


# ---- helpers and prompts -------------------------------------------------------------------------


def test_extract_diff() -> None:
    assert extract_diff(DIFF) == DIFF
    assert extract_diff("```\n" + DIFF + "```\n") == DIFF
    assert extract_diff("no diff here") is None


def test_prompts_name_no_manifest_job() -> None:
    # Review change 7: prompts carry no job ids, file paths or project names from any manifest.
    prompts = {p.name: p.read_text(encoding="utf-8") for p in nodes.PROMPT_DIR.glob("*.md")}
    assert {"system.md", "classify.md", "localize.md", "patch.md", "revise.md"} <= set(prompts)
    banned: set[str] = set()
    projects: set[str] = set()
    for name in ("jobs.v1.json", "dev.v1.json"):
        manifest = json.loads((REPO_ROOT / "benchmark" / "manifest" / name).read_text("utf-8"))
        for job in manifest["jobs"]:
            banned.add(job["job_id"])
            banned.update(job["human_fix"]["files"])
            projects.add(job["project"])
    hits = []
    for fname, text in prompts.items():
        hits += [(fname, b) for b in banned if b in text]
        hits += [
            (fname, p) for p in projects if re.search(rf"\b{re.escape(p)}\b", text, re.IGNORECASE)
        ]
    assert hits == []


def test_extract_diff_recounts_hunk_headers() -> None:
    # Dev runs (M3 Task 8): the model often writes wrong @@ line counts ("corrupt patch at line N").
    bad = (
        "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "@@ -10,7 +10,9 @@ def f():\n"
        "     a = 1\n"
        "-    b = 2\n"
        "+    b = 3\n"
        "+    c = 4\n"
        "\n"
        "     return a\n"
    )
    fixed = extract_diff(bad)
    assert fixed is not None
    assert "@@ -10,4 +10,5 @@ def f():\n" in fixed
    assert "\n \n     return a\n" in fixed  # a fully blank line inside a hunk is empty context


def test_extract_diff_recount_keeps_valid_diff() -> None:
    good = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    assert extract_diff(good) == good.replace("@@ -1,2 +1,2 @@", "@@ -1,2 +1,2 @@")


def test_extract_diff_drops_hunks_that_change_nothing() -> None:
    # Dev runs: the model sends a context-only copy of the hunk before the real one; git calls a
    # hunk without +/- lines "corrupt patch".
    noop = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n a\n b\n"
    real = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,3 @@\n a\n+c\n b\n"
    assert extract_diff(noop + real) == real
    assert extract_diff(noop) is None


def test_patch_with_only_context_is_malformed(tmp_path: Path) -> None:
    noop = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1,1 +1,1 @@\n x = 1\n"
    rig = _patch_rig(tmp_path, [reply(None, [_call("apply_patch", diff=noop)])] * 3)
    update = rig.run("patch")
    assert rig.executor.model_calls == []
    assert update["last_trigger"] == "malformed"
    _, last = rig.llm.seen[-1]
    assert "changes nothing" in last[-1]["content"]


# ---- M3b: patch tools (apply_edit, apply_patch, at most 2 exec reads) ---------------------------


def test_patch_node_offers_three_tools(tmp_path: Path) -> None:
    seen: list[list[str]] = []
    rig = _patch_rig(tmp_path, [reply("nothing to do")])
    orig = rig.llm.complete

    def spy(messages, tools, node, budget):  # noqa: ANN001, ANN202
        seen.append([t["function"]["name"] for t in tools])
        return orig(messages, tools, node, budget)

    rig.llm.complete = spy  # type: ignore[method-assign]
    rig.run("patch")
    assert seen == [["exec", "apply_edit", "apply_patch"]]


def test_patch_third_exec_after_withdrawal_not_run(tmp_path: Path) -> None:
    # M3c: after the 2 reads exec is no longer offered, so a third exec is a malformed call
    # (not offered), never run; the write that follows still lands.
    edit = {"path": "pkg/mod.py", "old": "x = 1", "new": "x = 2"}
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "a.py"])]),
            reply(None, [_call("exec", argv=["cat", "b.py"])]),
            reply(None, [_call("exec", argv=["cat", "c.py"])]),
            reply(None, [_call("apply_edit", **edit)]),
            reply("fixed"),
        ],
        execs=[exec_out("a"), exec_out("b")],
        edits=[applied("c" * 64)],
    )
    update = rig.run("patch")
    reads = [c[1] for c in rig.executor.calls if c[0] == "exec"]
    assert ["cat", "c.py"] not in reads
    assert ["cat", "a.py"] in reads and ["cat", "b.py"] in reads
    _, fourth = rig.llm.seen[3]
    assert "not offered tool: exec" in fourth[-1]["content"]
    assert update["budget"]["malformed_tool_calls"] == 1
    assert update["patch_sha256"] == "c" * 64


def test_exec_withdrawn_after_limit(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "a.py"])]),
            reply(None, [_call("exec", argv=["cat", "b.py"])]),
            reply("nothing to change"),
        ],
        execs=[exec_out("a"), exec_out("b")],
    )
    rig.run("patch")
    assert rig.llm.tools_seen == [
        ["exec", "apply_edit", "apply_patch"],
        ["exec", "apply_edit", "apply_patch"],
        ["apply_edit", "apply_patch"],
    ]
    _, third = rig.llm.seen[2]
    assert "no longer offered" in third[-1]["content"]


def test_two_execs_in_one_reply_past_limit_refused(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "a.py"])]),
            reply(None, [_call("exec", argv=["cat", "b.py"]), _call("exec", argv=["cat", "c.py"])]),
            reply("done"),
        ],
        execs=[exec_out("a"), exec_out("b")],
    )
    rig.run("patch")
    reads = [c[1] for c in rig.executor.model_calls if c[0] == "exec"]
    assert ["cat", "c.py"] not in reads
    refused = [e for e in rig.events("tool_result") if e.result.get("refused")]
    assert [e.result["refused"] for e in refused] == ["patch_exec_limit"]


def test_stray_exec_after_withdrawal_is_malformed_not_run(tmp_path: Path) -> None:
    stray = reply(None, [_call("exec", argv=["cat", "z.py"])])
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "a.py"])]),
            reply(None, [_call("exec", argv=["cat", "b.py"])]),
            stray, stray, stray,
        ],
        execs=[exec_out("a"), exec_out("b")],
    )  # fmt: skip
    update = rig.run("patch")
    assert len([c for c in rig.executor.model_calls if c[0] == "exec"]) == 2
    assert update["last_trigger"] == "malformed"


def test_accepted_edit_does_not_end_visit(tmp_path: Path) -> None:
    e1 = {"path": "pkg/mod.py", "old": "x = 1", "new": "x = 2"}
    e2 = {"path": "pkg/other.py", "old": "y = 1", "new": ""}
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("apply_edit", **e1)]),
            reply(None, [_call("apply_edit", **e2)]),
            reply("done"),
        ],
        edits=[applied("1" * 64), applied("2" * 64)],
    )
    update = rig.run("patch")
    assert [c for c in rig.executor.calls if c[0] == "apply_edit"] == [
        ("apply_edit", e1),
        ("apply_edit", e2),
    ]
    assert update["patch_sha256"] == "2" * 64
    assert update["last_trigger"] is None
    assert [p["tool"] for p in update["patches"]] == ["apply_edit", "apply_edit"]
    assert update["patches"][0]["edit"] == e1 and update["patches"][0]["diff"] is None


def test_rejected_edit_then_accepted_patch(tmp_path: Path) -> None:
    edit = {"path": "pkg/mod.py", "old": "missing", "new": "x"}
    err = applied().model_copy(update={"applied": False, "error": "apply_edit: old text not found"})
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("apply_edit", **edit)]),
            reply(None, [_call("apply_patch", diff=DIFF)]),
        ],
        edits=[err],
        applies=[applied("b" * 64)],
    )
    update = rig.run("patch")
    _, second = rig.llm.seen[1]
    assert "old text not found" in second[-1]["content"]
    assert [p["checker"]["ok"] for p in update["patches"]] == [False, True]
    assert update["patch_sha256"] == "b" * 64 and update["last_trigger"] is None
    assert rig.state["revisions"] == 0


def test_edit_visit_without_accepted_change_is_apply_error(tmp_path: Path) -> None:
    edit = {"path": "pkg/mod.py", "old": "missing", "new": "x"}
    err = applied().model_copy(update={"applied": False, "error": "apply_edit: old text not found"})
    rig = _patch_rig(
        tmp_path, [reply(None, [_call("apply_edit", **edit)]), reply("give up")], edits=[err]
    )
    assert rig.run("patch")["last_trigger"] == "apply_error"


# ---- M3b: code-loaded patch context --------------------------------------------------------------


def test_patch_first_message_has_code_and_failing_output(tmp_path: Path) -> None:
    rig = _patch_rig(tmp_path, [reply("no fix")])
    rig.state["failing_output"] = FAIL_OUT + 'File "/work/repo/pkg/mod.py", line 40, in f\n'
    rig.run("patch")
    _, first = rig.llm.seen[0]
    user = first[1]["content"]
    assert "## Code around the suspect lines" in user
    assert "### pkg/mod.py lines 20-60" in user
    assert "## Output of the failing command" in user
    model_reads = [c for c in rig.executor.calls if c[0] == "exec"]
    assert model_reads == [("exec", ["cd"]), ("exec", ["sed", "-n", "20,60p", "pkg/mod.py"])]


def test_context_reads_do_not_count_toward_exec_limit(tmp_path: Path) -> None:
    rig = _patch_rig(
        tmp_path,
        [
            reply(None, [_call("exec", argv=["cat", "a.py"])]),
            reply(None, [_call("exec", argv=["cat", "b.py"])]),
            reply("stop"),
        ],
        execs=[exec_out("a"), exec_out("b")],
    )
    rig.run("patch")
    assert ("exec", ["cat", "b.py"]) in rig.executor.calls


def test_localize_parses_lines(tmp_path: Path) -> None:
    out = '{"hypotheses":[{"file":"a.py","reason":"r","rank":1,"lines":[3,"x",5]},{"file":"b.py"}]}'
    rig = Rig(tmp_path, [reply(out)])
    hyps = rig.run("localize")["hypotheses"]
    assert hyps[0]["lines"] == [3, 5]
    assert hyps[1]["lines"] == []


# ---- M3b round 2: localize always answers ---------------------------------------------------------


def test_localize_turn_limit_forces_json_answer(tmp_path: Path) -> None:
    turns = [reply(None, [_call("exec", argv=["ls"])]) for _ in range(8)]
    rig = Rig(tmp_path, [*turns, reply(HYP)], execs=[exec_out("x")] * 8)
    tools_seen: list[list] = []
    orig = rig.llm.complete

    def spy(messages, tools, node, budget):  # noqa: ANN001, ANN202
        tools_seen.append(tools)
        return orig(messages, tools, node, budget)

    rig.llm.complete = spy  # type: ignore[method-assign]
    update = rig.run("localize")
    assert update["hypotheses"][0]["file"] == "pkg/mod.py"
    assert tools_seen[-1] == [] and len(tools_seen) == 9
    _, last = rig.llm.seen[-1]
    assert last[-1]["role"] == "user" and "turn limit" in last[-1]["content"].lower()
    rig.llm.assert_done()


def test_localize_answer_within_turns_makes_no_extra_call(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [reply(None, [_call("exec", argv=["ls"])]), reply(HYP)], execs=[exec_out("x")]
    )
    rig.run("localize")
    assert len(rig.llm.seen) == 2
