"""The agent-v1 freeze (M3c, SPEC §10): M5 refuses to run an agent that is not agent-v1.

`evals/agent_v1.json` records the tag, the git sha the sandbox image was built from, the sha256 of
every prompt file and the model id. The M5 harness calls `require_agent_v1(image)` before its first
run (the image's stamped `/app/GIT_SHA` and its prompt files must match the record) and
`check_run_start(event)` on every trace it scores (the runner's own `run_start` must match). The
check runs on the host: an image built at agent-v1 cannot carry a record written after the tag.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

AGENT_V1 = Path(__file__).resolve().parent / "agent_v1.json"
IDENTITY_TIMEOUT_S = 120
_IDENTITY_SCRIPT = (
    "import json, pathlib\n"
    "from cifixer.agent.nodes.common import prompt_hashes\n"
    "print(json.dumps({'git_sha': pathlib.Path('/app/GIT_SHA').read_text().strip(),"
    " 'prompt_sha256': prompt_hashes()}))\n"
)


class FreezeViolation(RuntimeError):
    pass


def load_record(path: Path = AGENT_V1) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def check_identity(
    git_sha: str, prompt_sha256: dict[str, str], record: dict[str, Any]
) -> list[str]:
    """One problem string per difference from the record; empty when the agent is agent-v1."""
    problems = []
    if git_sha != record["git_sha"]:
        problems.append(f"git sha {git_sha} != {record['tag']} {record['git_sha']}")
    frozen: dict[str, str] = record["prompt_sha256"]
    for name in sorted(frozen):
        if name not in prompt_sha256:
            problems.append(f"prompt {name} missing ({record['tag']} has it)")
        elif prompt_sha256[name] != frozen[name]:
            problems.append(f"prompt {name} differs from {record['tag']}")
    for name in sorted(set(prompt_sha256) - set(frozen)):
        problems.append(f"prompt {name} not in {record['tag']}")
    return problems


def check_run_start(event: dict[str, Any], record: dict[str, Any]) -> list[str]:
    """The trace's run_start against the record: git sha, prompt hashes and model id."""
    problems = check_identity(str(event["git_sha"]), dict(event["prompt_sha256"]), record)
    if event.get("model_id") != record["model_id"]:
        problems.append(f"model {event.get('model_id')} != {record['tag']} {record['model_id']}")
    return problems


def image_identity(
    image: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> tuple[str, dict[str, str]]:
    """(stamped git sha, prompt hashes) read from inside the sandbox image (no network)."""
    argv = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "python3.12", image,
            "-c", _IDENTITY_SCRIPT]  # fmt: skip
    r = run(argv, capture_output=True, text=True, timeout=IDENTITY_TIMEOUT_S)
    if r.returncode != 0:
        raise FreezeViolation(f"cannot read the identity of {image}: {r.stderr.strip()[-500:]}")
    data = json.loads(r.stdout)
    return str(data["git_sha"]), dict(data["prompt_sha256"])


def require_agent_v1(
    image: str,
    record: dict[str, Any] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Raise FreezeViolation listing every difference between `image` and agent-v1."""
    record = record if record is not None else load_record()
    sha, prompts = image_identity(image, run=run)
    problems = check_identity(sha, prompts, record)
    if problems:
        raise FreezeViolation(f"{image} is not {record['tag']}: " + "; ".join(problems))
