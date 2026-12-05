"""M4 Task 8 (R9): runner live mode and the resume CLI. A run paused at request_approval is found
in the checkpointer, the decision is long-polled from the executor, and the run resumes with
Command(resume=decision). Static G1 checks: the sandbox never reaches the approval service or
Gitea, and the only secret it receives is the checkpoint URL."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import httpx
import pytest
import yaml
from langgraph.checkpoint.memory import InMemorySaver

from cifixer.agent.executor_client import ExecutorClient, ExecutorRefused
from cifixer.agent.llm import PINNED_MODEL_ID
from cifixer.agent.resume import NoPendingApproval, resume_run
from cifixer.agent.runner import load_dev_jobs, new_run_id, run_job
from cifixer.agent.trace import check_trace_complete, read_trace
from cifixer.config import Settings, load_settings
from tests.agent_fakes import FakeExecutor, ScriptedLLM, applied, decided, exec_out, reply, verified

REPO = Path(__file__).resolve().parents[1]
JOB_ID = "bugsinpy:luigi-21"
DIFF = "--- a/luigi/x.py\n+++ b/luigi/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
PR = "http://localhost:3000/cifixer/luigi-21/pulls/1"


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MODEL_ID", PINNED_MODEL_ID)
    return load_settings(tmp_path / "none.env")


def _fail_out() -> str:
    sig = load_dev_jobs()[1][JOB_ID].failure_signature
    return f"=== short test summary info ===\nFAILED {sig.test_id} - {sig.exception_type}: x\n"


SCRIPT = [
    reply('{"failure_class": "code"}'),
    reply('{"hypotheses": [{"file": "luigi/x.py", "reason": "r", "rank": 1}]}'),
    reply(None, [("apply_patch", json.dumps({"diff": DIFF}))]),
]


def _pause(tmp_path: Path, settings: Settings, saver, run_id: str, sink=None, mode: str = "live"):  # noqa: ANN001, ANN202
    ex = FakeExecutor(execs=[exec_out(_fail_out(), exit_code=1)], applies=[applied("d" * 64)],
                      verifies=[verified(True)])  # fmt: skip
    s = run_job(
        JOB_ID, "FULL", settings=settings, trace_dir=tmp_path / "a", executor=ex,
        llm_factory=lambda t: ScriptedLLM(list(SCRIPT), t), checkpointer=saver, run_id=run_id,
        approval_mode=mode, sink=sink,
    )  # fmt: skip
    return s, ex


def _resume(tmp_path: Path, settings: Settings, saver, run_id: str, ex: FakeExecutor, sink=None,
            trace_dir: Path | None = None, **kw):  # noqa: ANN001, ANN202  # fmt: skip
    return resume_run(
        run_id, settings=settings, trace_dir=trace_dir or tmp_path / "a", executor=ex,
        llm_factory=lambda t: ScriptedLLM([], t), checkpointer=saver, sink=sink,
        sleep=lambda s: None, **kw,
    )  # fmt: skip


def test_resume_long_polls_until_decided(tmp_path: Path, settings: Settings) -> None:
    saver = InMemorySaver()
    s1, _ = _pause(tmp_path, settings, saver, "m4-r1")
    assert s1.stop_reason == "fixed"
    ex = FakeExecutor(
        decisions=[decided("pending"), decided("pending"), decided("approve")], pr_url=PR
    )
    s2 = _resume(tmp_path, settings, saver, "m4-r1", ex)
    assert [c[0] for c in ex.calls].count("decision") == 3
    assert s2.stop_reason == "fixed"
    events = read_trace(tmp_path / "a" / "m4-r1.jsonl")
    assert check_trace_complete(events) == []
    [res] = [e for e in events if e.type == "run_resume"]
    assert (res.decision, res.decided_via) == ("approve", "telegram")
    assert [e for e in events if e.type == "tool_call" and e.tool == "open_pr"]
    assert sum(e.type == "transition" and e.to_node == "request_approval" for e in events) == 1


def test_resume_reject_reopens_and_deletes_new_session(tmp_path: Path, settings: Settings) -> None:
    saver = InMemorySaver()
    _pause(tmp_path, settings, saver, "m4-r2")
    ex = FakeExecutor(
        decisions=[decided("reject", note="use the helper")], session_ids=["s9"],
        applies=[applied("e" * 64)], verifies=[verified(True)],
    )  # fmt: skip
    s = resume_run(
        "m4-r2", settings=settings, trace_dir=tmp_path / "a", executor=ex,
        llm_factory=lambda t: ScriptedLLM([reply('{"summary": "s"}'),
                                           reply(None, [("apply_patch", json.dumps({"diff": DIFF}))])], t),
        checkpointer=saver, sink=None, sleep=lambda s: None,
    )  # fmt: skip
    assert s.revisions == 1
    assert ex.deleted == ["s9"]
    ends = [e for e in read_trace(tmp_path / "a" / "m4-r2.jsonl") if e.type == "run_end"]
    assert len(ends) == 2 and ends[-1].revisions == 1


def test_resume_without_pending_exit_3(tmp_path: Path, settings: Settings) -> None:
    with pytest.raises(NoPendingApproval):
        _resume(tmp_path, settings, InMemorySaver(), "m4-none", FakeExecutor())


def test_resume_refuses_eval_mode_run(tmp_path: Path, settings: Settings) -> None:
    saver = InMemorySaver()
    _pause(tmp_path, settings, saver, "m3-e1", mode="eval")
    with pytest.raises(SystemExit, match="eval"):
        _resume(tmp_path, settings, saver, "m3-e1", FakeExecutor(decisions=[decided()]))


def test_resume_wait_timeout(tmp_path: Path, settings: Settings) -> None:
    saver = InMemorySaver()
    _pause(tmp_path, settings, saver, "m4-r3")
    clock = iter(range(0, 10_000, 100))
    ex = FakeExecutor(decisions=[decided("pending")] * 50)
    with pytest.raises(TimeoutError):
        _resume(
            tmp_path, settings, saver, "m4-r3", ex, max_wait_s=250, clock=lambda: float(next(clock))
        )


def test_runner_live_mode_dev_only(tmp_path: Path, settings: Settings) -> None:
    jobs_v1 = json.loads((REPO / "benchmark/manifest/jobs.v1.json").read_text(encoding="utf-8"))
    eval_job = jobs_v1["jobs"][0]["job_id"]
    with pytest.raises(SystemExit, match="dev.v1"):
        run_job(eval_job, "FULL", settings=settings, trace_dir=tmp_path, executor=FakeExecutor(),
                llm_factory=lambda t: ScriptedLLM([], t), checkpointer=InMemorySaver(),
                approval_mode="live")  # fmt: skip


def test_live_run_id_format() -> None:
    for job_id in load_dev_jobs()[1]:
        rid = new_run_id(job_id, "FULL", live=True)
        bug = job_id.split(":", 1)[1]
        assert re.fullmatch(rf"m4-{re.escape(bug)}-FULL-\d{{8}}T\d{{6}}Z-[0-9a-f]{{6}}", rid), rid
    assert new_run_id(JOB_ID, "FULL").startswith("m3-")


@pytest.mark.postgres
def test_resume_finds_pending_interrupt_in_postgres(
    tmp_path: Path, settings: Settings, pg_url: str
) -> None:
    from cifixer.store.checkpointer import make_checkpointer
    from cifixer.store.trace_store import PgTraceSink, export_trace

    run_id = f"m4-test-{uuid.uuid4().hex[:10]}"
    with make_checkpointer(pg_url) as saver, PgTraceSink(pg_url) as sink:
        _pause(tmp_path, settings, saver, run_id, sink=sink)  # sandbox A writes local file "a"
    # sandbox A is gone: new objects, new connection, a trace dir that has no file yet
    with make_checkpointer(pg_url) as saver, PgTraceSink(pg_url) as sink:
        ex = FakeExecutor(decisions=[decided("approve")], pr_url=PR)
        s = _resume(tmp_path, settings, saver, run_id, ex, sink=sink, trace_dir=tmp_path / "b")
        assert s.stop_reason == "fixed"
        local = (tmp_path / "b" / f"{run_id}.jsonl").read_bytes()
        n = export_trace(sink, run_id, tmp_path / "export.jsonl")
    assert local == (tmp_path / "export.jsonl").read_bytes()
    events = read_trace(tmp_path / "export.jsonl")
    assert n == len(events) and check_trace_complete(events) == []
    assert sum(e.type == "run_resume" for e in events) == 1


# ---- executor client: approval endpoints -----------------------------------------------------------


def _client(handler) -> ExecutorClient:  # noqa: ANN001
    return ExecutorClient("http://executor", transport=httpx.MockTransport(handler))


def test_client_approval_request_and_refusal() -> None:
    seen = {}

    def ok(req: httpx.Request) -> httpx.Response:
        seen["path"], seen["body"] = req.url.path, json.loads(req.content)
        return httpx.Response(200, json={"ok": True})

    _client(ok).approval_request("r1", "s1", "a" * 64, "sum")
    assert seen == {"path": "/runs/r1/approval_request",
                    "body": {"session_id": "s1", "patch_sha256": "a" * 64, "summary": "sum"}}  # fmt: skip
    refuse = _client(lambda r: httpx.Response(409, json={"reason": "not_verified"}))
    with pytest.raises(ExecutorRefused) as exc:
        refuse.approval_request("r1", "s1", "a" * 64, "")
    assert exc.value.reason == "not_verified"


def test_client_decision_and_open_pr() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            assert req.url.params["wait_s"] == "30"
            return httpx.Response(200, json={"status": "pending", "note": None, "token": None})
        return httpx.Response(200, json={"pr_url": PR})

    c = _client(h)
    assert c.decision("r1").status == "pending"
    assert c.open_pr("r1", "tok", "t", "b") == PR
    with pytest.raises(ExecutorRefused, match="token:patch_mismatch"):
        _client(lambda r: httpx.Response(403, json={"reason": "token:patch_mismatch"})).open_pr(
            "r1", "t", "t", "b"
        )


# ---- static G1 / secret checks (R9) -----------------------------------------------------------------


def test_policy_never_allows_approval_or_gitea() -> None:
    policy = yaml.safe_load((REPO / "deploy/openshell/policy.yaml").read_text(encoding="utf-8"))
    ports = {e["port"] for p in policy["network_policies"].values() for e in p["endpoints"]}
    assert ports == {5432, 8700}
    text = (REPO / "deploy/openshell/policy.yaml").read_text(encoding="utf-8")
    assert "8701" not in text and "3000" not in text


def test_sandbox_env_only_checkpoint_url() -> None:
    scripts = [
        p
        for p in (REPO / "scripts").glob("*.py")
        if '"sandbox", "create"' in p.read_text(encoding="utf-8")
    ]
    assert REPO / "scripts" / "m3b_round.py" in scripts
    for script in scripts:
        src = script.read_text(encoding="utf-8")
        assert re.findall(r'"--env-from",\s*"([A-Z_]+)"', src) == ["CHECKPOINT_DB_URL"], script
        assert "WSLENV" in src
        for secret in ("NVIDIA_API_KEY", "GITEA_BOT_TOKEN", "TELEGRAM", "APPROVAL_HMAC_KEY"):
            assert secret not in src, (script, secret)
    docker = (REPO / "deploy/openshell/Dockerfile.agent").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(COPY|ADD)\s+.*\.env", docker, re.M)


def test_runner_cli_accepts_run_id(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    import contextlib

    from cifixer.agent import runner

    seen = {}
    monkeypatch.setattr(runner, "load_settings", lambda: settings)
    monkeypatch.setattr(runner, "make_checkpointer", lambda url: contextlib.nullcontext("saver"))
    monkeypatch.setattr(runner, "PgTraceSink", lambda url: contextlib.nullcontext("sink"))
    monkeypatch.setattr(runner, "checkpoint_url", lambda s: "postgresql://x")

    def fake_run_job(job_id, condition, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.update(kw, job_id=job_id)
        raise SystemExit(0)

    monkeypatch.setattr(runner, "run_job", fake_run_job)
    monkeypatch.setattr(
        "sys.argv", ["runner", "--job", JOB_ID, "--approval", "live", "--run-id", "m4-x"]
    )
    with pytest.raises(SystemExit):
        runner.main()
    assert (seen["run_id"], seen["approval_mode"], seen["sink"]) == ("m4-x", "live", "sink")
