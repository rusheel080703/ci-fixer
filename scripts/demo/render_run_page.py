"""Render the approval service's run page to a static HTML file for design review (M7). No server,
no database, no network: the inputs are a trace file and a fake approvals row built here.

    python scripts/demo/render_run_page.py                     # -> docs/evidence/ui/run_page_preview.html
    python scripts/demo/render_run_page.py --trace evals/traces/m3c/r1/m3-black-17-FULL-20261205T232042Z-a6fc9e.jsonl \
        --out docs/evidence/ui/run_page_preview_m3c.html

Default trace: tests/fixtures/demo/trace_excerpt.jsonl, events up to the first `run_end` (seq <= 79,
the part copied from the M3c black-17 run; seq 80-89 are hand-made events after the approval, which
would contradict a pending row). Preview data, labelled as such in the output: a pending approvals
row whose diff is the black-17 human fix (benchmark/fixes/black-17.diff) as a stand-in for the
agent's stored diff, the verification of the trace's last verify, audit rows derived from the
trace's exec and apply results, and a guardrail mode of "enforce". The form token uses a dummy key.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from cifixer.approval.run_view import build_view, clean
from cifixer.approval.service import render_page
from cifixer.store.db import ApprovalRow, AuditEvent

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests" / "fixtures" / "demo" / "trace_excerpt.jsonl"
OUT = REPO / "docs" / "evidence" / "ui" / "run_page_preview.html"
HUMAN_FIX = REPO / "benchmark" / "fixes" / "black-17.diff"
PREVIEW_KEY = b"preview-only-dummy-key-not-a-secret-0000"


def load_events(path: Path, *, first_segment: bool) -> list[dict[str, Any]]:
    events = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if first_segment:
        end = next((i for i, e in enumerate(events) if e.get("type") == "run_end"), len(events) - 1)
        events = events[: end + 1]
    return events


def audit_from_trace(events: list[dict[str, Any]]) -> list[AuditEvent]:
    """Preview stand-in for the executor's audit rows: one per exec / apply result in the trace."""
    calls = {e.get("call_id"): e for e in events if e.get("type") == "tool_call"}
    out: list[AuditEvent] = []
    for e in events:
        if e.get("type") != "tool_result":
            continue
        call, r = calls.get(e.get("call_id")) or {}, e.get("result") or {}
        args = call.get("args") or {}
        if e.get("tool") == "exec":
            policy = r.get("policy") or {}
            if policy.get("allowed", True):
                kind, detail = "command_run", {"argv": args.get("argv", []), "rule": policy.get("rule"),
                                               "exit_code": r.get("exit_code")}  # fmt: skip
            else:
                kind, detail = (
                    "command_refused",
                    {"argv": args.get("argv", []), "rule": policy.get("rule")},
                )
        elif e.get("tool") in ("apply_edit", "apply_patch"):
            kind = "patch_applied" if r.get("applied") else "patch_rejected"
            detail = {"violations": r.get("violations") or []}
        else:
            continue
        out.append(AuditEvent(len(out) + 1, e["ts"], e["run_id"], "executor", kind, detail))
    return out


def fake_row(events: list[dict[str, Any]]) -> ApprovalRow:
    start = events[0]
    ver = next((e["result"] for e in reversed(events) if e.get("type") == "tool_result"
                and e.get("tool") == "verify"), None)  # fmt: skip
    sha = next((e["result"]["patch_sha256"] for e in reversed(events) if e.get("type") == "tool_result"
                and (e.get("result") or {}).get("applied")), "0" * 64)  # fmt: skip
    return ApprovalRow(
        run_id=start["run_id"], patch_sha256=sha, status="pending", note=None, token=None,
        requested_at=events[-1]["ts"], decided_at=None, decided_via=None, job_id=start.get("job_id"),
        diff=HUMAN_FIX.read_text(encoding="utf-8") if HUMAN_FIX.is_file() else "",
        summary="Fix IndexError in decode_bytes: return early when the source has no lines. "
                "(preview text standing in for the agent's summary)",
        verification={k: v for k, v in (ver or {}).items() if k in ("original_cmd_pass", "suite_new_failures", "p9")},
        warnings=[], notified_at=None, telegram_message_id=None, pr_url=None,
    )  # fmt: skip


def render(trace: Path, *, first_segment: bool) -> str:
    events = load_events(trace, first_segment=first_segment)
    from datetime import datetime

    now = datetime.fromisoformat(events[-1]["ts"].replace("Z", "+00:00"))
    view = build_view(events[0]["run_id"], fake_row(events), events, audit_from_trace(events),
                      executor_info={"guardrail_mode": "enforce"}, now=now)  # fmt: skip
    note = clean(f"preview: trace {trace.relative_to(REPO).as_posix()}, fake pending approvals row "
                 "(diff = black-17 human fix as a stand-in), audit rows derived from the trace; "
                 "rendered by scripts/demo/render_run_page.py")  # fmt: skip
    # fonts from the repo tree, relative to docs/evidence/ui/ (the service serves them at /static)
    html = render_page(view, PREVIEW_KEY, static_url="../../../src/cifixer/approval/static")
    return html.replace(
        "<!doctype html>", f"<!doctype html>\n<!-- {note.replace('--', '- -')} -->", 1
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--trace", type=Path, default=FIXTURE)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    trace = args.trace if args.trace.is_absolute() else (REPO / args.trace)
    html = render(trace.resolve(), first_segment=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8", newline="\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
