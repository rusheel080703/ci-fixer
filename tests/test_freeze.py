"""M3c Task 7: the agent-v1 freeze check M5 runs before any evaluation run (evals/freeze.py)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from evals import freeze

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
