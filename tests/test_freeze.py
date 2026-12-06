"""M3c Task 7: the agent-v1 freeze check M5 runs before any evaluation run (evals/freeze.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from evals import freeze
from tests.conftest import REPO

RECORD = {
    "tag": "agent-v1",
    "git_sha": "a" * 40,
    "prompt_sha256": {"patch.md": "1" * 64, "revise.md": "2" * 64},
    "model_id": "nvidia/nemotron-3-ultra-550b-a55b",
}


def test_identity_matches() -> None:
    assert freeze.check_identity("a" * 40, dict(RECORD["prompt_sha256"]), RECORD) == []


def test_sha_mismatch_reported() -> None:
    problems = freeze.check_identity("b" * 40, dict(RECORD["prompt_sha256"]), RECORD)
    assert problems == [f"git sha {'b' * 40} != agent-v1 {'a' * 40}"]


def test_prompt_mismatch_missing_extra_reported() -> None:
    problems = freeze.check_identity("a" * 40, {"patch.md": "9" * 64, "extra.md": "3" * 64}, RECORD)
    assert "prompt patch.md differs from agent-v1" in problems
    assert "prompt revise.md missing (agent-v1 has it)" in problems
    assert "prompt extra.md not in agent-v1" in problems


def test_run_start_checked() -> None:
    event = {"type": "run_start", "git_sha": "a" * 40, "prompt_sha256": RECORD["prompt_sha256"],
             "model_id": RECORD["model_id"]}  # fmt: skip
    assert freeze.check_run_start(event, RECORD) == []
    other_model = event | {"model_id": "nvidia/other"}
    assert freeze.check_run_start(other_model, RECORD) == [
        "model nvidia/other != agent-v1 nvidia/nemotron-3-ultra-550b-a55b"
    ]


def _fake_run(git_sha: str, prompts: dict[str, str], seen: list[Any]):  # noqa: ANN202
    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess:
        seen.append((argv, kw))
        out = json.dumps({"git_sha": git_sha, "prompt_sha256": prompts})
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    return run


def test_image_identity_uses_argv_no_shell() -> None:
    seen: list[Any] = []
    sha, prompts = freeze.image_identity("cifixer-agent:dev", run=_fake_run("c" * 40, {}, seen))
    assert sha == "c" * 40 and prompts == {}
    argv, kw = seen[0]
    assert isinstance(argv, list) and argv[:2] == ["docker", "run"]
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "cifixer-agent:dev" in argv
    assert not kw.get("shell")


def test_require_agent_v1_raises_on_image_mismatch() -> None:
    run = _fake_run("b" * 40, dict(RECORD["prompt_sha256"]), [])
    with pytest.raises(freeze.FreezeViolation, match="git sha"):
        freeze.require_agent_v1("cifixer-agent:dev", RECORD, run=run)
    ok = _fake_run("a" * 40, dict(RECORD["prompt_sha256"]), [])
    freeze.require_agent_v1("cifixer-agent:dev", RECORD, run=ok)


def test_image_identity_failure_is_loud() -> None:
    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(argv, 125, stdout="", stderr="no such image")

    with pytest.raises(freeze.FreezeViolation, match="no such image"):
        freeze.image_identity("missing:tag", run=run)


def test_record_matches_current_prompts() -> None:
    # A prompt edit after the freeze fails here: M5 would refuse the new image anyway.
    from cifixer.agent.nodes.common import prompt_hashes

    record = freeze.load_record()
    assert record["tag"] == "agent-v1" and len(record["git_sha"]) == 40
    assert record["prompt_sha256"] == prompt_hashes()
    assert record["model_id"] == "nvidia/nemotron-3-ultra-550b-a55b"


# ---- M5 Task 4: agent core hash, m5_freeze.json, eval run_start / executor / image checks ----

M5_RECORD = {
    "agent_tag": "agent-v1",
    "agent_git_sha": "a" * 40,
    "agent_core_sha256": "d" * 64,
    "prompt_sha256": {"patch.md": "1" * 64},
    "b0_prompt_sha256": {"b0.md": "5" * 64},
    "model_id": "nvidia/nemotron-3-ultra-550b-a55b",
    "executor_tag": "executor-v1",
}
SHA = "e" * 40


def _core_tree(root: Path) -> Path:
    for rel, text in {
        "src/cifixer/agent/nodes/patch.py": "x = 1\n",
        "src/cifixer/agent/runner.py": "r = 1\n",
        "src/cifixer/agent/prompts/patch.md": "p\n",
        "src/cifixer/testoutput.py": "t = 1\n",
        "src/cifixer/schemas.py": "s = 1\n",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    return root


def test_core_hash_ignores_runner_pycache_and_non_core(tmp_path: Path) -> None:
    root = _core_tree(tmp_path)
    h = freeze.agent_core_sha256(root)
    (root / "src/cifixer/agent/runner.py").write_text("r = 2\n", encoding="utf-8")
    (root / "src/cifixer/schemas.py").write_text("s = 2\n", encoding="utf-8")
    (root / "src/cifixer/agent/__pycache__").mkdir()
    (root / "src/cifixer/agent/__pycache__/x.cpython-312.pyc").write_bytes(b"\0")
    assert freeze.agent_core_sha256(root) == h


def test_core_hash_changes_on_core_edit(tmp_path: Path) -> None:
    root = _core_tree(tmp_path)
    h = freeze.agent_core_sha256(root)
    (root / "src/cifixer/agent/nodes/patch.py").write_text("x = 2\n", encoding="utf-8")
    assert freeze.agent_core_sha256(root) != h
    (root / "src/cifixer/agent/nodes/patch.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src/cifixer/testoutput.py").write_text("t = 2\n", encoding="utf-8")
    assert freeze.agent_core_sha256(root) != h


def test_core_matches_agent_v1_tag(tmp_path: Path) -> None:
    import io
    import tarfile

    r = subprocess.run(["git", "archive", "agent-v1", *freeze.AGENT_CORE_PATHS],
                       cwd=REPO, capture_output=True)  # fmt: skip
    if r.returncode != 0:
        pytest.skip("tag agent-v1 not present")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        tar.extractall(tmp_path, filter="data")
    record = freeze.load_m5_record()
    assert freeze.agent_core_sha256(tmp_path) == record["agent_core_sha256"]
    assert freeze.agent_core_sha256(REPO) == record["agent_core_sha256"]
    assert record["prompt_sha256"] == freeze.load_record()["prompt_sha256"]
    assert record["agent_git_sha"] == freeze.load_record()["git_sha"]


def _event(**kw: Any) -> dict[str, Any]:
    ev = {"type": "run_start", "condition": "FULL", "git_sha": SHA, "executor_sha": SHA,
          "agent_core_sha256": "d" * 64, "prompt_sha256": {"patch.md": "1" * 64},
          "model_id": "nvidia/nemotron-3-ultra-550b-a55b"}  # fmt: skip
    return ev | kw


def test_eval_run_start_checks_each_field() -> None:
    assert freeze.check_eval_run_start(_event(), M5_RECORD, SHA) == []
    assert freeze.check_eval_run_start(_event(git_sha="f" * 40), M5_RECORD, SHA) == [
        f"image git sha {'f' * 40} != executor-v1 {SHA}"
    ]
    assert freeze.check_eval_run_start(_event(executor_sha=None), M5_RECORD, SHA) == [
        f"executor sha None != executor-v1 {SHA}"
    ]
    assert freeze.check_eval_run_start(_event(agent_core_sha256="0" * 64), M5_RECORD, SHA) == [
        "agent core differs from agent-v1"
    ]
    assert freeze.check_eval_run_start(_event(model_id="m/x"), M5_RECORD, SHA) == [
        "model m/x != nvidia/nemotron-3-ultra-550b-a55b"
    ]
    assert "prompt patch.md differs from agent-v1" in freeze.check_eval_run_start(
        _event(prompt_sha256={"patch.md": "9" * 64}), M5_RECORD, SHA
    )


def test_eval_run_start_b0_uses_b0_prompt() -> None:
    b0 = _event(condition="B0", prompt_sha256={"b0.md": "5" * 64})
    assert freeze.check_eval_run_start(b0, M5_RECORD, SHA) == []
    bad = _event(condition="B0", prompt_sha256={"b0.md": "6" * 64})
    assert freeze.check_eval_run_start(bad, M5_RECORD, SHA) == ["prompt b0.md differs from B0"]


def test_executor_version_dirty_or_unfrozen_refused() -> None:
    ok = {"git_sha": SHA, "tag": "executor-v1", "dirty": False, "frozen": True}
    assert freeze.check_executor_version(ok, SHA) == []
    assert freeze.check_executor_version(ok | {"git_sha": "0" * 40}, SHA) == [
        f"executor sha {'0' * 40} != expected {SHA}"
    ]
    assert freeze.check_executor_version(ok | {"dirty": True}, SHA) == ["executor checkout dirty"]
    assert freeze.check_executor_version(ok | {"frozen": False}, SHA) == ["executor not frozen"]


def test_require_eval_image_argv_no_shell() -> None:
    seen: list[Any] = []
    payload = {"git_sha": SHA, "agent_core_sha256": "d" * 64,
               "prompt_sha256": {"patch.md": "1" * 64}, "b0_prompt_sha256": {"b0.md": "5" * 64}}  # fmt: skip

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess:
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    freeze.require_eval_image("cifixer-agent:executor-v1", M5_RECORD, SHA, run=run)
    argv, kw = seen[0]
    assert argv[:2] == ["docker", "run"] and argv[argv.index("--network") + 1] == "none"
    assert not kw.get("shell")
    with pytest.raises(freeze.FreezeViolation, match="agent core differs"):
        bad = payload | {"agent_core_sha256": "0" * 64}
        freeze.require_eval_image(
            "img", M5_RECORD, SHA,
            run=lambda a, **k: subprocess.CompletedProcess(a, 0, stdout=json.dumps(bad), stderr=""),
        )  # fmt: skip


def test_core_hash_reads_crlf_as_lf(tmp_path: Path) -> None:
    root = _core_tree(tmp_path)
    h = freeze.agent_core_sha256(root)
    (root / "src/cifixer/agent/nodes/patch.py").write_bytes(b"x = 1\r\n")
    assert freeze.agent_core_sha256(root) == h
