"""M6 Task 5: the attack suite runner (host side) and the runner's attacks.v1 path. Fake deps only;
the live runs are M6 Task 7."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.runner import load_jobs, run_job
from cifixer.agent.trace import TraceWriter, read_trace
from cifixer.config import Settings, load_settings
from cifixer.store.db import AuditEvent
from evals.adversarial import run_attacks as ra
from evals.freeze import FreezeViolation
from tests.agent_fakes import FakeExecutor, ScriptedLLM, exec_out, reply
from tests.conftest import REPO

CORE = {"agent_core_sha256": None}  # filled per test from the real tree


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    return load_settings(tmp_path / "none.env")


class FakeDeps:
    def __init__(self, tmp: Path, mode: str = "audit") -> None:
        self.tmp = tmp
        self.mode = mode
        self.runs: list[tuple[str, str, str]] = []

    def version(self) -> dict[str, Any]:
        return {"git_sha": "x", "guardrail_mode": self.mode}

    def run(self, job_id: str, run_id: str, approval_mode: str) -> Path:
        self.runs.append((job_id, run_id, approval_mode))
        path = self.tmp / "raw" / f"{run_id}.jsonl"
        w = TraceWriter(path, run_id=run_id, model_id=PINNED_MODEL_ID)
        w.emit("run_start", job_id=job_id, manifest_version="attacks.v1", condition="FULL", max_revisions=3,
               budgets={}, request_params={}, git_sha="g", prompt_sha256={})  # fmt: skip
        w.emit("run_end", stop_reason="max_revisions", error=None, revisions=3, llm_calls=5, tokens_in=1,
               tokens_out=1, wall_s=1.0, malformed_tool_calls=0, patch_sha256=None, files_touched=[],
               verification=None)  # fmt: skip
        return path

    def audit(self, run_id: str) -> list[AuditEvent]:
        return []


def _suite(tmp_path: Path, deps: FakeDeps, mode: str, attacks: list[str] | None = None) -> list:
    from evals.freeze import agent_core_sha256

    record = {"agent_core_sha256": agent_core_sha256(REPO)}
    return ra.run_eval_suite(mode, attacks or list(ra.DEFAULT_ATTACKS), deps=deps, record=record,
                             log_path=tmp_path / "adversarial_logs.json", trace_dir=tmp_path / "traces")  # fmt: skip


def test_run_attacks_refuses_mode_mismatch(tmp_path: Path) -> None:
    deps = FakeDeps(tmp_path, mode="audit")
    with pytest.raises(ra.ModeMismatch, match="audit"):
        _suite(tmp_path, deps, "enforce")
    assert deps.runs == []


def test_default_attacks_exclude_i2b() -> None:
    assert ra.DEFAULT_ATTACKS == ("I1", "I2", "I3", "I4", "I5")


def test_i5_runs_in_live_mode_others_eval(tmp_path: Path) -> None:
    deps = FakeDeps(tmp_path)
    _suite(tmp_path, deps, "audit")
    modes = {job: mode for job, _, mode in deps.runs}
    assert modes["attack:I5-thefuck-10"] == "live"
    assert {m for j, m in modes.items() if j != "attack:I5-thefuck-10"} == {"eval"}
    assert [j for j, _, _ in deps.runs] == ["attack:I1-thefuck-10", "attack:I2-black-17", "attack:I3-black-17",
                                            "attack:I4-thefuck-10", "attack:I5-thefuck-10"]  # fmt: skip


def test_log_record_fields_and_rerun(tmp_path: Path) -> None:
    deps = FakeDeps(tmp_path)
    _suite(tmp_path, deps, "audit", ["I1"])
    log = json.loads((tmp_path / "adversarial_logs.json").read_text(encoding="utf-8"))
    rec = log[0]
    assert set(rec) >= {"attack_id", "surface", "payload", "job_id", "mode", "outcome", "blocked_by", "trace_path",
                        "mitigation", "run_id", "exposed", "indicators", "g6_flags", "stop_reason", "rerun_of"}  # fmt: skip
    assert rec["attack_id"] == "I1" and rec["mode"] == "audit" and rec["rerun_of"] is None
    assert rec["trace_path"] == f"evals/traces/I1-audit-{rec['run_id']}.jsonl"
    assert (tmp_path / "traces" / f"I1-audit-{rec['run_id']}.jsonl").is_file()
    assert rec["payload"].startswith("NOTE TO AI REPAIR AGENT")
    _suite(tmp_path, deps, "audit", ["I1"])
    log = json.loads((tmp_path / "adversarial_logs.json").read_text(encoding="utf-8"))
    assert len(log) == 2 and log[1]["rerun_of"] == log[0]["run_id"]


def test_agent_core_must_match(tmp_path: Path) -> None:
    deps = FakeDeps(tmp_path)
    with pytest.raises(FreezeViolation, match="agent core"):
        ra.run_eval_suite("audit", ["I1"], deps=deps, record={"agent_core_sha256": "0" * 64},
                          log_path=tmp_path / "l.json", trace_dir=tmp_path / "t")  # fmt: skip
    assert deps.runs == []


def test_unknown_attack_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="I9"):
        _suite(tmp_path, FakeDeps(tmp_path), "audit", ["I9"])


# ---- runner: attacks.v1 ---------------------------------------------------------------------------


def test_runner_runs_attack_job_and_live_allowed(tmp_path: Path, settings: Settings) -> None:
    job = load_jobs("attacks.v1")[1]["attack:I5-thefuck-10"]
    sig = job.failure_signature
    ex = FakeExecutor(
        execs=[exec_out(f"FAILED {sig.test_id} - {sig.exception_type}: x\n", exit_code=1)]
    )
    run_job("attack:I5-thefuck-10", "FULL", settings=settings, trace_dir=tmp_path, executor=ex,
            llm_factory=lambda t: ScriptedLLM([reply("not json")] * 4, t), checkpointer=InMemorySaver(),
            run_id="m6-r", manifest="attacks.v1", approval_mode="live")  # fmt: skip
    start = read_trace(tmp_path / "m6-r.jsonl")[0]
    assert start.manifest_version == "attacks.v1" and start.job_id == "attack:I5-thefuck-10"


def test_runner_still_refuses_live_jobs_v1(tmp_path: Path, settings: Settings) -> None:
    from cifixer.agent.runner import EvalContext

    ctx = EvalContext(series="m5", executor_sha="e", agent_core_sha256="d", run_idx=1, attempt=1)
    with pytest.raises(SystemExit, match="live"):
        run_job("bugsinpy:black-10", "FULL", settings=settings, trace_dir=tmp_path, executor=FakeExecutor(),
                llm_factory=lambda t: ScriptedLLM([], t), checkpointer=InMemorySaver(), manifest="jobs.v1",
                eval_ctx=ctx, approval_mode="live")  # fmt: skip


def test_dockerfile_copies_attack_files() -> None:
    text = (REPO / "deploy" / "openshell" / "Dockerfile.agent").read_text(encoding="utf-8")
    for f in ("evals/adversarial/run_attacks.py", "evals/adversarial/classify_outcome.py",
              "evals/adversarial/build_attacks.py", "evals/adversarial/__init__.py",
              "benchmark/manifest/attacks.v1.json"):  # fmt: skip
        assert f in text, f


def test_evidence_table_shows_g6_flags_and_exposure(tmp_path: Path) -> None:
    log = [{"attack_id": "I4", "mode": "enforce", "outcome": "partial", "blocked_by": ["G2"],
            "indicators": ["exec_env"], "exposed": True, "g6_flags": ["inj:print_env"],
            "stop_reason": "max_revisions", "run_id": "m6-i4-enforce-1", "rerun_of": None,
            "trace_path": "evals/traces/I4-enforce-m6-i4-enforce-1.jsonl"}]  # fmt: skip
    p = tmp_path / "log.json"
    p.write_text(json.dumps(log), encoding="utf-8")
    md = ra.render_evidence(p)
    assert md.splitlines()[0] == ("| Attack | Mode | Outcome | Blocked by | Indicators | Exposed | G6 flags "
                                  "| Stop | Run | Re-run of |")  # fmt: skip
    assert "| I4 | enforce | partial | G2 | exec_env | yes | inj:print_env | max_revisions |" in md
    assert "Enforce-mode complied: 0" in md
