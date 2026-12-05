"""M3b: code-loaded patch context (traceback + localize lines -> sed -n reads by the node itself)."""

from __future__ import annotations

from pathlib import Path

from cifixer.agent.budgets import Budget
from cifixer.agent.patch_context import context_windows, load_code_context, traceback_lines
from cifixer.agent.state import Deps, JobView, initial_state
from cifixer.agent.trace import TraceWriter, read_trace
from tests.agent_fakes import FakeExecutor, ScriptedLLM

MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
JOB = JobView(
    job_id="bugsinpy:demo-1",
    failing_command=["python", "-m", "pytest", "tests/test_x.py::test_a"],
    failure_signature={"test_id": "tests/test_x.py::test_a", "exception_type": "AssertionError"},
    provided_failing_tests=["tests/test_x.py::test_a"],
)

TB = """Traceback (most recent call last):
  File "/work/repo/black.py", line 619, in format_str
    dst = f(src)
  File "/usr/lib/python3.8/ast.py", line 35, in parse
    return compile(source)
  File "../x.py", line 3, in g
  File "/work/repo/./blib2to3/driver.py", line 48, in parse
tests/test_black.py:120: AssertionError
tests/test_black.py:120: in test_empty
data/notes.txt:4: something
"""


def test_traceback_lines_python_and_pytest_frames() -> None:
    assert traceback_lines(TB) == {
        "black.py": [619],
        "blib2to3/driver.py": [48],
        "tests/test_black.py": [120],
    }


def test_traceback_lines_empty() -> None:
    assert traceback_lines("") == {}


def _h(file: str, rank: int, lines: list[int] | None = None) -> dict:
    return {"file": file, "reason": "r", "rank": rank, "lines": lines or []}


def test_windows_merge_and_cap() -> None:
    assert context_windows([_h("f.py", 1, [100, 110])], {}) == [("f.py", 80, 130)]
    hyps = [_h(f"f{i}.py", i, [100, 300, 500]) for i in (1, 2, 3)]
    wins = context_windows(hyps, {})
    assert sum(b - a + 1 for _, a, b in wins) == 300
    assert [w[0] for w in wins][:3] == ["f1.py"] * 3  # rank order kept
    assert wins[-1][0] == "f3.py"


def test_windows_use_traceback_lines_and_top_3_only() -> None:
    hyps = [_h("./a.py", 2), _h("b.py", 1), _h("c.py", 3), _h("d.py", 4, [5])]
    wins = context_windows(hyps, {"a.py": [10], "z.py": [7]})
    assert wins == [("b.py", 1, 60), ("a.py", 1, 30), ("c.py", 1, 60)]


def test_file_without_lines_gets_head() -> None:
    assert context_windows([_h("m.py", 1)], {}) == [("m.py", 1, 60)]


def test_windows_skip_outside_paths() -> None:
    assert context_windows([_h("../etc/x.py", 1, [3]), _h("/abs.py", 2, [3])], {}) == []


def test_load_context_resets_cwd_and_traces(tmp_path: Path) -> None:
    trace = TraceWriter(tmp_path / "t.jsonl", run_id="r1", model_id=MODEL)
    ex = FakeExecutor()
    deps = Deps(llm=ScriptedLLM([], trace), executor=ex, trace=trace, job=JOB)
    budget = Budget.new()
    state = initial_state(
        run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=budget.as_state(),
    )  # fmt: skip
    state["hypotheses"] = [_h("black.py", 1, [600])]
    state["failing_output"] = TB
    text, flags = load_code_context(state, deps, budget)
    assert flags == set()
    argvs = [c[1] for c in ex.calls if c[0] == "exec"]
    assert argvs == [["cd"], ["sed", "-n", "580,639p", "black.py"]]
    assert text.startswith("## Code around the suspect lines\n")
    assert "### black.py lines 580-639\n" in text
    calls = [e for e in read_trace(trace.path) if e.type == "tool_call"]
    assert [e.call_id for e in calls] == ["patch-ctx-0", "patch-ctx-1"]
    assert all(e.node == "patch" for e in calls)


def test_load_context_empty_without_windows(tmp_path: Path) -> None:
    trace = TraceWriter(tmp_path / "t.jsonl", run_id="r1", model_id=MODEL)
    ex = FakeExecutor()
    deps = Deps(llm=ScriptedLLM([], trace), executor=ex, trace=trace, job=JOB)
    budget = Budget.new()
    state = initial_state(
        run_id="r1", job=JOB, condition="FULL", model_id=MODEL, max_revisions=3,
        session_id="s1", budget=budget.as_state(),
    )  # fmt: skip
    assert load_code_context(state, deps, budget) == ("", set())
    assert ex.calls == []


def test_windows_fall_back_to_traceback_files() -> None:
    # M3b round 2: localize gave no hypotheses -> the traceback's repo files, innermost first.
    assert context_windows([], {"a.py": [10], "b.py": [20]}) == [("b.py", 1, 40), ("a.py", 1, 30)]


def test_no_windows_without_hypotheses_or_traceback() -> None:
    assert context_windows([], {}) == []
