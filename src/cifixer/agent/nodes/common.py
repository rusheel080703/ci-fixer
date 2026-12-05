"""Shared by the LLM nodes: prompt files and the per-node message list.

Every LLM node starts a fresh message list built from state only (M3 Decision 10): system
prompt, node prompt, the job view, hypotheses, the tests failing after the current diff with
their output, the last verification, the accepted diff, the attempts so far and (for checker or
apply errors) the last apply result (M3c). Never the earlier conversation of another node or
visit.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import Any

from cifixer.agent.state import JobView, RunState

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"
FAILING_OUTPUT_CHARS = 4000


def load_prompt(name: str) -> str:
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")


def prompt_hashes() -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(PROMPT_DIR.glob("*.md"))
    }


def _section(title: str, body: str) -> str:
    return f"## {title}\n{body}"


def _tried(log: list[dict[str, Any]]) -> str:
    lines = []
    for e in log:
        sha = str(e.get("diff_sha256") or "")[:12] or "none"
        outcome = e.get("outcome") or e.get("trigger")
        lines.append(
            f"{e['n']}. {e.get('trigger')}: {outcome} (diff {sha}). Summary: {e['summary']}"
        )
    return "\n".join(lines)


def build_messages(node: str, state: RunState, job: JobView) -> list[dict[str, Any]]:
    sig = job.failure_signature
    parts = [
        load_prompt(node),
        _section(
            "Job",
            f"Failing command: {shlex.join(job.failing_command)}\n"
            f"Expected failure: {sig['test_id']} raises {sig['exception_type']}\n"
            "Provided failing tests (regression tests; read-only, never edit them):\n"
            + "\n".join(f"- {t}" for t in job.provided_failing_tests),
        ),
    ]
    if state.get("failing_output"):
        out = state["failing_output"] or ""
        parts.append(
            _section(
                "Output of the failing command before any change (reproduce)",
                out[-FAILING_OUTPUT_CHARS:],
            )
        )
    if state.get("hypotheses"):
        parts.append(
            _section("Suspect files (from localize)", json.dumps(state["hypotheses"], indent=1))
        )
    verification = state.get("verification")
    if verification and verification.get("failures"):
        parts.append(
            _section(
                "Tests failing after the current diff (verify output)",
                "\n".join(
                    f"- {f['test_id']} ({f['kind']})\n{f['excerpt']}"
                    for f in verification["failures"]
                ),
            )
        )
    if verification:
        brief = {k: v for k, v in verification.items() if k not in ("failures", "flags")}
        parts.append(_section("Last verification", json.dumps(brief, indent=1)))
    if state.get("accepted_diff"):
        parts.append(
            _section(
                "Current accepted diff (still applied in the workspace; new edits apply on top "
                "of it)",
                state["accepted_diff"] or "",
            )
        )
    if state.get("revision_log"):
        parts.append(_section("Already tried", _tried(state["revision_log"])))
    approval = state.get("approval") or {}
    if state.get("last_trigger") == "rejected" and approval.get("decision") == "reject":
        parts.append(
            _section(
                "Human reviewer rejected the last patch",
                f"Reviewer note: {approval.get('note') or '(no note given)'}",
            )
        )
    if state.get("last_apply") and state.get("last_trigger") in ("checker", "apply_error"):
        parts.append(_section("Last apply_patch result", json.dumps(state["last_apply"], indent=1)))
    return [
        {"role": "system", "content": load_prompt("system")},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def parse_json_object(text: str | None) -> dict[str, Any] | None:
    """The first JSON object in a model reply (fences and surrounding prose tolerated)."""
    if not text:
        return None
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return obj if isinstance(obj, dict) else None
    return None
