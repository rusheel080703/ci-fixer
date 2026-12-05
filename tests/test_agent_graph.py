"""The LangGraph graph (M3 Task 5): transitions, revise loop, max_revisions, A1, budget stops,
interrupt payload, and budget persistence across a new graph object. Scripted LLM and executor,
InMemorySaver."""

from __future__ import annotations

import json
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from cifixer.agent.budgets import Budget
from cifixer.agent.graph import build_graph
from cifixer.agent.state import Deps, JobView, initial_state
from cifixer.agent.trace import TraceWriter, read_trace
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
FAIL_OUT = "=== short test summary info ===\nFAILED tests/test_x.py::test_a - AssertionError: x\n"
DIFF = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
CLASSIFY = reply('{"failure_class": "code"}')
HYP = reply('{"hypotheses": [{"file": "pkg/mod.py", "reason": "r", "rank": 1}]}')
APPLY = reply(None, [("apply_patch", json.dumps({"diff": DIFF}))])
REVISE = reply('{"summary": "try again"}')
NO_PATCH = reply("I cannot produce a patch.")
T0 = 1_800_000_000.0


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> float:
        return self.t


class Rig:
    def __init__(
        self, tmp_path: Path, replies, max_revisions: int = 3, budget: dict | None = None,
        saver: InMemorySaver | None = None, clock: Clock | None = None, **executor,
    ) -> None:  # noqa: ANN001  # fmt: skip
        executor.setdefault("execs", [exec_out(FAIL_OUT, exit_code=1)])
        self.clock = clock or Clock()
        self.trace = TraceWriter(tmp_path / "t.jsonl", run_id="r1", model_id=MODEL)
        self.llm = ScriptedLLM(replies, self.trace)
        self.executor = FakeExecutor(**executor)
        self.deps = Deps(
            llm=self.llm, executor=self.executor, trace=self.trace, job=JOB, clock=self.clock
        )
        self.saver = saver or InMemorySaver()
        self.config = {"configurable": {"thread_id": "r1", "deps": self.deps}}
        state_budget = Budget.new(clock=self.clock).as_state() | (budget or {})
        self.state = initial_state(
            run_id="r1", job=JOB, condition="FULL", model_id=MODEL,
            max_revisions=max_revisions, session_id="s1", budget=state_budget,
        )  # fmt: skip

    def run(self, interrupt_before: list[str] | None = None) -> dict:
        graph = build_graph(self.saver, interrupt_before=interrupt_before)
        graph.invoke(self.state, self.config)
        return self.snapshot()

    def snapshot(self):  # noqa: ANN201
        return build_graph(self.saver).get_state(self.config)

    def transitions(self) -> list[tuple[str, str]]:
        return [
            (e.from_node, e.to_node) for e in read_trace(self.trace.path) if e.type == "transition"
        ]


HAPPY = [
    ("START", "classify"), ("classify", "reproduce"), ("reproduce", "localize"),
    ("localize", "patch"), ("patch", "verify"), ("verify", "done"), ("done", "request_approval"),
]  # fmt: skip


def test_happy_path_transitions(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY], applies=[applied("c" * 64)], verifies=[verified(True)]
    )
    snap = rig.run()
    assert snap.next == ("request_approval",)
    assert snap.values["stop_reason"] == "fixed"
    payload = snap.tasks[0].interrupts[0].value
    assert set(payload) == {"run_id", "patch_sha256", "diff", "edits", "verification", "warnings"}
    rig.llm.assert_done()


def test_every_transition_traced(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [CLASSIFY, HYP, APPLY], applies=[applied()], verifies=[verified(True)])
    rig.run()
    assert rig.transitions() == HAPPY


def test_interrupt_payload(tmp_path: Path) -> None:
    # Review change 10: patch_sha256 binds; diff lists the accepted diffs in order.
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY, APPLY],
        applies=[rejected("P2"), applied("d" * 64)], verifies=[verified(True)],
    )  # fmt: skip
    payload = rig.run().tasks[0].interrupts[0].value
    assert payload["patch_sha256"] == "d" * 64
    assert payload["diff"] == [DIFF]
    assert payload["verification"]["original_cmd_pass"] is True
    assert payload["warnings"] == []


def test_not_reproducible_ends(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [CLASSIFY], execs=[exec_out("=== 1 passed ===", exit_code=0)])
    snap = rig.run()
    assert snap.next == ()
    assert snap.values["stop_reason"] == "not_reproducible"
    assert rig.transitions()[-1] == ("classify", "reproduce")


def test_revise_to_localize_on_test_failure(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY, REVISE, HYP, APPLY],
        applies=[applied(), applied()], verifies=[verified(False), verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["revisions"] == 1
    assert ("verify", "revise") in rig.transitions()
    assert ("revise", "localize") in rig.transitions()
    assert snap.values["stop_reason"] == "fixed"


def test_revise_to_patch_on_checker_rejection(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY, NO_PATCH, REVISE, APPLY],
        applies=[rejected("P4"), applied()], verifies=[verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert ("revise", "patch") in rig.transitions()
    assert snap.values["revisions"] == 1
    assert snap.values["revision_log"][0]["trigger"] == "checker"


def test_revise_loop_counts(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY, REVISE, HYP, APPLY, REVISE, HYP, APPLY],
        applies=[applied()] * 3, verifies=[verified(False), verified(False), verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["revisions"] == 2
    log = snap.values["revision_log"]
    assert [e["n"] for e in log] == [1, 2]
    assert all(e["trigger"] == "test_failure" and e["evidence"] for e in log)


def test_max_revisions_3(tmp_path: Path) -> None:
    replies = [CLASSIFY] + [HYP, APPLY, REVISE] * 3 + [HYP, APPLY]
    rig = Rig(tmp_path, replies, applies=[applied()] * 4, verifies=[verified(False)] * 4)
    snap = rig.run()
    assert snap.values["revisions"] == 3
    assert snap.values["stop_reason"] == "max_revisions"
    assert rig.transitions()[-1] == ("verify", "give_up")
    rig.llm.assert_done()


def test_a1_max_revisions_0(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY], max_revisions=0,
        applies=[applied()], verifies=[verified(False)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["stop_reason"] == "max_revisions"
    assert snap.values["revisions"] == 0
    assert not any(to == "revise" for _, to in rig.transitions())


def test_rejected_apply_patch_inside_visit_is_not_a_revision(tmp_path: Path) -> None:
    # Review change 9.
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, APPLY, APPLY],
        applies=[rejected("P2"), applied()], verifies=[verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["revisions"] == 0
    calls = [e for e in read_trace(rig.trace.path) if e.type in ("tool_call", "tool_result")]
    assert [(e.type, e.tool) for e in calls if e.tool == "apply_patch"] == [
        ("tool_call", "apply_patch"), ("tool_result", "apply_patch"),
        ("tool_call", "apply_patch"), ("tool_result", "apply_patch"),
    ]  # fmt: skip


def test_patch_visit_without_applied_patch_is_a_revision(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, HYP, NO_PATCH, REVISE, HYP, APPLY],
        applies=[applied()], verifies=[verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["revisions"] == 1
    assert snap.values["revision_log"][0]["trigger"] == "no_patch"
    assert ("revise", "localize") in rig.transitions()


def test_budget_stop_calls(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [CLASSIFY], budget={"llm_calls": 59})
    snap = rig.run()
    assert snap.values["stop_reason"] == "budget"
    assert snap.values["budget_cap"] == "llm_calls"
    assert rig.transitions()[-1][1] == "give_up"
    assert rig.executor.calls == []  # reproduce checked the cap before running anything


def test_budget_stop_tokens(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [CLASSIFY], budget={"tokens_in": 399_500})
    snap = rig.run()
    assert (snap.values["stop_reason"], snap.values["budget_cap"]) == ("budget", "tokens_in")


def test_budget_stop_wall(tmp_path: Path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, [CLASSIFY], clock=clock)

    original = rig.executor.exec

    def slow_exec(session_id: str, argv: list[str], timeout_s: int = 600):  # noqa: ANN202
        clock.t += 2700
        return original(session_id, argv, timeout_s)

    rig.executor.exec = slow_exec  # type: ignore[method-assign]
    snap = rig.run()
    assert (snap.values["stop_reason"], snap.values["budget_cap"]) == ("budget", "wall_s")


def test_wall_cap_checked_before_tool_calls(tmp_path: Path) -> None:
    # Review Focus 5: the clock passes 45 min during a tool loop -> no further exec call.
    clock = Clock()
    two_execs = reply(None, [("exec", '{"argv": ["ls"]}'), ("exec", '{"argv": ["pwd"]}')])
    rig = Rig(
        tmp_path, [CLASSIFY, two_execs], clock=clock,
        execs=[exec_out(FAIL_OUT, exit_code=1), exec_out("a")],
    )  # fmt: skip
    original = rig.executor.exec

    def exec_and_tick(session_id: str, argv: list[str], timeout_s: int = 600):  # noqa: ANN202
        out = original(session_id, argv, timeout_s)
        if argv == ["ls"]:
            clock.t += 2700
        return out

    rig.executor.exec = exec_and_tick  # type: ignore[method-assign]
    snap = rig.run()
    assert snap.values["stop_reason"] == "budget"
    assert [a for kind, a in rig.executor.calls if kind == "exec"][1:] == [["ls"]]


def test_budget_survives_new_process(tmp_path: Path) -> None:
    # Review change 2: counters and elapsed time come back from the checkpoint.
    saver = InMemorySaver()
    clock = Clock()
    first = Rig(tmp_path / "a", [CLASSIFY, HYP], saver=saver, clock=clock)
    snap = first.run(interrupt_before=["patch"])
    assert snap.next == ("patch",)
    assert snap.values["budget"]["llm_calls"] == 2

    clock.t += 120.0  # a new process, two minutes later
    second = Rig(
        tmp_path / "b", [APPLY], saver=saver, clock=clock,
        execs=[], applies=[applied()], verifies=[verified(True)],
    )  # fmt: skip
    build_graph(saver).invoke(None, second.config)
    final = second.snapshot().values
    assert final["budget"]["llm_calls"] == 3
    assert final["budget"]["tokens_in"] == 3000
    assert final["budget"]["started_at"] == T0
    assert Budget.from_state(final["budget"], clock=clock).elapsed_s() == 120.0


# ---- M4 Task 2: warnings from checkpointed state (R2) ----------------------------------------------

LOOK = reply(None, [("exec", json.dumps({"argv": ["cat", "pkg/mod.py"]}))])


def test_exec_flags_reach_state_warnings(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path, [CLASSIFY, LOOK, HYP, APPLY],
        execs=[exec_out(FAIL_OUT, exit_code=1, flags=["role_override"]),
               exec_out("x = 1", flags=["ignore_previous"])],
        applies=[applied()], verifies=[verified(True)],
    )  # fmt: skip
    snap = rig.run()
    assert snap.values["warnings"] == ["ignore_previous", "role_override"]
    assert snap.tasks[0].interrupts[0].value["warnings"] == ["ignore_previous", "role_override"]


def test_payload_warnings_from_state_not_trace(tmp_path: Path) -> None:
    from cifixer.agent.nodes.request_approval import approval_payload

    rig = Rig(tmp_path, [], execs=[])
    rig.trace.path.unlink(missing_ok=True)
    state = dict(rig.state) | {"warnings": ["ignore_previous"]}
    assert approval_payload(state, rig.deps)["warnings"] == ["ignore_previous"]


def test_merge_warnings_sorted_union() -> None:
    from cifixer.agent.state import merge_warnings

    assert merge_warnings(["b", "a"], ["c", "a"]) == ["a", "b", "c"]
    assert merge_warnings([], []) == []
