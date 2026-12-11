"""Shared paths, guards and the facts file for the demo video pipeline (scripts/demo/video).

Nothing here starts, stops or writes to a cifixer service. `facts.json` and `run_all.log` live in
data/demo/video/ (gitignored)."""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data" / "demo" / "video"
CLIPS = OUT / "clips"
LOGS = OUT / "logs"
RUN_ID_FILE = ROOT / "data" / "demo" / "run_id.txt"
EVAL_ROOT = ROOT.parent / "ci-fixer-eval"
HOST_DB = ROOT / "data" / "host.sqlite"
EVAL_DB = EVAL_ROOT / "data" / "host.sqlite"
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"

I5_RUNS = ("m6-i5-audit-6936774f", "m6-i5-enforce-04ee3367")
S2_EXPECTED = (12482, 12482)
RUN_ID_RE = re.compile(r"^demo-black-17-FULL-\d{8}T\d{6}Z$")
REJECT_NOTE = "Keep the change minimal and add a one-line comment above the fix explaining it."
EXPECTED_GIT_SHA = "33249d8f8685aad2c24c8637ea0e8bcbfc5d65a0"
EXPECTED_CORE = "25e9954bc6d253432bb13d4b61c7311481018352aff08078dd5aa5f00375688d"
MAIN_WSL = "/mnt/d/MSCS/Sem-3/Agentic AI/Capstone Project/ci-fixer"

# Text that must never reach the screen or an on-screen command line.
_SECRET_PATTERNS = (
    re.compile(r"CHECKPOINT_DB_URL\s*="),
    re.compile(r"postgres(?:ql)?://", re.I),
    # Any secret-named variable from .env (bot/admin tokens, API and HMAC keys, DB password).
    re.compile(r"\b[A-Z][A-Z0-9_]*_(?:TOKEN|API_KEY|HMAC_KEY|PASSWORD|SECRET)\b"),
    re.compile(r"(?:^|[\s/\\'\"])\.env(?:$|[\s'\"])"),
    re.compile(r"nvapi-[A-Za-z0-9_-]{8,}"),
)


class Abort(RuntimeError):
    """Stop the pipeline: the message says which check failed."""


def log(msg: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with (OUT / "run_all.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def assert_no_secret(text: str, where: str = "text") -> None:
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            raise Abort(f"secret guard: {where} matches {pat.pattern!r}; refusing to show it")


def check_run_id(run_id: str) -> str:
    run_id = run_id.strip()
    if not RUN_ID_RE.match(run_id):
        raise Abort(f"run id {run_id!r} is not a demo-black-17-FULL-<UTC> id")
    return run_id


def demo_run_id(path: Path = RUN_ID_FILE) -> str:
    if not path.exists():
        raise Abort(f"{path} does not exist (R2.1 writes it)")
    lines = path.read_text(encoding="utf-8").splitlines()
    return check_run_id(lines[0] if lines else "")


def facts_path() -> Path:
    return OUT / "facts.json"


def read_facts() -> dict[str, Any]:
    p = facts_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def update_facts(**kv: Any) -> dict[str, Any]:
    facts = read_facts()
    facts.update(kv)
    OUT.mkdir(parents=True, exist_ok=True)
    facts_path().write_text(json.dumps(facts, indent=2), encoding="utf-8")
    return facts


def ffmpeg_bin(name: str = "ffmpeg") -> str:
    found = shutil.which(name)
    if found is None:  # winget's package folder; a shell opened before the install lacks it on PATH
        pkgs = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
        hits = sorted(pkgs.glob(f"Gyan.FFmpeg*/*/bin/{name}.exe"))
        found = str(hits[-1]) if hits else None
    if found is None:
        raise Abort(f"{name} not on PATH (run setup_video_env.ps1)")
    return found


def main_guard(fn: Any) -> int:
    """Run a phase entry point; an Abort prints its reason and exits 2. Any other exception is
    logged with its traceback and recorded in facts.json ("aborted") before it propagates, so a
    crash is never reported as a clean stop (2026-12-10 18:02:09: OSError left "aborted": null)."""
    try:
        fn()
    except Abort as exc:
        log(f"ABORT: {exc}")
        update_facts(aborted=str(exc))
        return 2
    except KeyboardInterrupt:
        log("ABORT: interrupted (Ctrl+C)")
        update_facts(aborted="interrupted (Ctrl+C)")
        raise
    except Exception as exc:
        import traceback

        log(f"CRASH: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        update_facts(aborted=f"{type(exc).__name__}: {exc}")
        raise
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(0)
