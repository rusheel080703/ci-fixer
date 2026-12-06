"""The agent-v1 freeze (M3c, SPEC §10): M5 refuses to run an agent that is not agent-v1.

`evals/agent_v1.json` records the tag, the git sha the sandbox image was built from, the sha256 of
every prompt file and the model id. The M5 harness calls `require_agent_v1(image)` before its first
run (the image's stamped `/app/GIT_SHA` and its prompt files must match the record) and
`check_run_start(event)` on every trace it scores (the runner's own `run_start` must match). The
check runs on the host: an image built at agent-v1 cannot carry a record written after the tag.
"""

from __future__ import annotations

import hashlib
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


# ---- M5 (SPEC §10 M5 freeze): agent core byte-identical to agent-v1, run harness at executor-v1 ----

M5_FREEZE = Path(__file__).resolve().parent / "m5_freeze.json"
# The agent-v1 files that decide what the model sees and does. runner.py is the run harness: it
# changed for M5 (jobs.v1, A2, eval context in run_start) and is frozen at executor-v1 instead.
AGENT_CORE_PATHS: tuple[str, ...] = ("src/cifixer/agent", "src/cifixer/testoutput.py")
AGENT_CORE_EXCLUDE: frozenset[str] = frozenset({"src/cifixer/agent/runner.py"})
_EVAL_IDENTITY_SCRIPT = (
    "import hashlib, json, pathlib, sys\n"
    "sys.path.insert(0, '/app')\n"
    "from cifixer.agent.nodes.common import prompt_hashes\n"
    "from evals.freeze import agent_core_sha256\n"
    "b0 = pathlib.Path('/app/evals/prompts/b0.md')\n"
    "print(json.dumps({'git_sha': pathlib.Path('/app/GIT_SHA').read_text().strip(),"
    " 'agent_core_sha256': agent_core_sha256(pathlib.Path('/app')),"
    " 'prompt_sha256': prompt_hashes(),"
    " 'b0_prompt_sha256': {b0.name: hashlib.sha256(b0.read_bytes()).hexdigest()}"
    " if b0.is_file() else {}}))\n"
)


def load_m5_record(path: Path = M5_FREEZE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _core_files(root: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for rel in AGENT_CORE_PATHS:
        p = root / rel
        found = [p] if p.is_file() else sorted(q for q in p.rglob("*") if q.is_file())
        for q in found:
            r = q.relative_to(root).as_posix()
            if r in AGENT_CORE_EXCLUDE or "__pycache__" in q.parts or q.suffix == ".pyc":
                continue
            files.append((r, q))
    return sorted(files)


def agent_core_sha256(root: Path) -> str:
    """sha256 over the sorted relative paths and bytes of the agent core under `root` (the repo
    root, a `git archive agent-v1` tree, or /app in the sandbox image). CRLF is read as LF: the core
    is text stored with LF (`.gitattributes`), and an editor on Windows may rewrite a working-tree
    copy with CRLF without changing what git stores."""
    h = hashlib.sha256()
    for rel, path in _core_files(root):
        data = path.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + data + b"\0")
    return h.hexdigest()


def _prompt_problems(got: dict[str, str], frozen: dict[str, str], label: str) -> list[str]:
    problems = []
    for name in sorted(frozen):
        if name not in got:
            problems.append(f"prompt {name} missing ({label} has it)")
        elif got[name] != frozen[name]:
            problems.append(f"prompt {name} differs from {label}")
    problems += [f"prompt {name} not in {label}" for name in sorted(set(got) - set(frozen))]
    return problems


def _identity_problems(
    git_sha: object, core: object, prompts: dict[str, str], condition: str,
    record: dict[str, Any], expected_sha: str,
) -> list[str]:  # fmt: skip
    problems = []
    if git_sha != expected_sha:
        problems.append(f"image git sha {git_sha} != {record['executor_tag']} {expected_sha}")
    if core != record["agent_core_sha256"]:
        problems.append(f"agent core differs from {record['agent_tag']}")
    if condition == "B0":
        problems += _prompt_problems(prompts, record["b0_prompt_sha256"], "B0")
    else:
        problems += _prompt_problems(prompts, record["prompt_sha256"], record["agent_tag"])
    return problems


def check_eval_run_start(
    event: dict[str, Any], record: dict[str, Any], expected_sha: str
) -> list[str]:
    """One problem per difference between an M5 run_start and the freeze record."""
    problems = _identity_problems(
        event.get("git_sha"), event.get("agent_core_sha256"), dict(event.get("prompt_sha256") or {}),
        str(event.get("condition")), record, expected_sha,
    )  # fmt: skip
    if event.get("executor_sha") != expected_sha:
        problems.insert(
            1,
            f"executor sha {event.get('executor_sha')} != {record['executor_tag']} {expected_sha}",
        )
    if event.get("model_id") != record["model_id"]:
        problems.append(f"model {event.get('model_id')} != {record['model_id']}")
    return problems


def check_executor_version(version: dict[str, Any], expected_sha: str) -> list[str]:
    """The executor's GET /version against the eval sha (checked before every run)."""
    problems = []
    if version.get("git_sha") != expected_sha:
        problems.append(f"executor sha {version.get('git_sha')} != expected {expected_sha}")
    if version.get("dirty", True):
        problems.append("executor checkout dirty")
    if not version.get("frozen", False):
        problems.append("executor not frozen")
    return problems


def require_eval_image(
    image: str,
    record: dict[str, Any],
    expected_sha: str,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Raise FreezeViolation unless `image` was built at `expected_sha` and carries the agent-v1
    core, the agent-v1 prompts and the recorded B0 prompt."""
    argv = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "python3.12", image,
            "-c", _EVAL_IDENTITY_SCRIPT]  # fmt: skip
    r = run(argv, capture_output=True, text=True, timeout=IDENTITY_TIMEOUT_S)
    if r.returncode != 0:
        raise FreezeViolation(f"cannot read the identity of {image}: {r.stderr.strip()[-500:]}")
    data = json.loads(r.stdout)
    problems = _identity_problems(
        data["git_sha"], data["agent_core_sha256"], data["prompt_sha256"], "FULL", record,
        expected_sha,
    )  # fmt: skip
    problems += _prompt_problems(data["b0_prompt_sha256"], record["b0_prompt_sha256"], "B0")
    if problems:
        raise FreezeViolation(f"{image} is not the M5 eval image: " + "; ".join(problems))
