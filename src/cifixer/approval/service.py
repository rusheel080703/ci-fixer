"""Approval service (SPEC §3, §5.3; M4). The only component that signs G5 tokens. Host only, bound
to 127.0.0.1:8701; the sandbox cannot reach it (G1). Human-only: a decision comes from the web form
or a Telegram button press (`approval/telegram.py`), never from code.

    python -m cifixer.approval.service

Everything shown comes from the executor's approvals row (stored diff, executor verification,
executor injection flags) and from `audit_events`; the agent's summary is shown labeled untrusted.

The form is protected against cross-site posts from the approver's own browser (M4 D11): a POST
needs `form_token = HMAC(key, "form:{run_id}:{patch_sha256}")` from the page, and a POST whose
`Origin` header is not this service's own origin is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import threading
from pathlib import Path
from string import Template
from typing import Literal
from urllib.parse import parse_qs, quote

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from cifixer.approval.config import DEFAULT_HOST, ApprovalSettings, load_approval_settings
from cifixer.security.tokens import sign_token
from cifixer.store.db import ApprovalRow, Decision, HostDB, Via

TEMPLATE = Template(
    (Path(__file__).parent / "templates" / "approval.html").read_text(encoding="utf-8")
)
MAX_NOTE_CHARS = 2000
# Audit kinds shown in the page's command stream (what the executor and this service write).
STREAM_KINDS = frozenset(
    {
        "session_created", "command_run", "command_refused", "command_refused_audit",
        "injection_flag", "git_tampered", "patch_applied", "patch_rejected",
        "patch_failed_to_apply", "patch_violation_audit", "verify_run", "session_deleted",
        "approval_requested", "approval_refused", "approval_decided", "telegram_refused",
        "pr_opened", "token_refused", "secret_scan_blocked",
    }
)  # fmt: skip


def form_token(key: bytes, run_id: str, patch_sha256: str) -> str:
    return hmac.new(key, f"form:{run_id}:{patch_sha256}".encode(), hashlib.sha256).hexdigest()


def decide(
    db: HostDB, key: bytes, run_id: str, decision: Decision, note: str | None, via: Via
) -> Literal["decided", "already_decided", "unknown"]:
    """Record a human decision. Approve signs the token for the row's stored patch_sha256. The
    first decision wins (HostDB.decide only changes a pending row)."""
    row = db.get_approval(run_id)
    if row is None or row.patch_sha256 is None:
        return "unknown"
    token = sign_token(key, run_id, row.patch_sha256) if decision == "approve" else None
    if not db.decide(run_id, decision, note if decision == "reject" else None, token, via):
        return "already_decided"
    db.append_audit(
        run_id, "approval", "approval_decided",
        {"decision": decision, "via": via, "patch_sha256": row.patch_sha256},
    )  # fmt: skip
    return "decided"


def _page(row: ApprovalRow, key: bytes) -> str:
    e = html.escape
    warnings = (
        "<ul>" + "".join(f'<li class="warn">{e(w)}</li>' for w in row.warnings) + "</ul>"
        if row.warnings
        else "<p>none</p>"
    )
    if row.status == "pending":
        tok = form_token(key, row.run_id, row.patch_sha256 or "")
        form = (
            f'<h2>Decision</h2><form method="post" action="/approvals/{e(quote(row.run_id))}">'
            f'<input type="hidden" name="form_token" value="{tok}">'
            "<p><label>Note (sent to the agent as a revision hint on reject)<br>"
            f'<textarea name="note" maxlength="{MAX_NOTE_CHARS}"></textarea></label></p>'
            '<button name="decision" value="approve">Approve</button>'
            '<button name="decision" value="reject">Reject</button></form>'
        )
        decided = ""
    else:
        form = ""
        decided = e(f"({row.decided_via}, {row.decided_at})")
    return TEMPLATE.substitute(
        run_id=e(row.run_id),
        run_id_js=quote(row.run_id, safe=""),
        job_id=e(row.job_id or ""),
        patch_sha256=e(row.patch_sha256 or ""),
        status=e(row.status or ""),
        decided=decided,
        diff=e(row.diff or ""),
        verification=e(json.dumps(row.verification, indent=1, sort_keys=True)),
        warnings=warnings,
        summary=e(row.summary or ""),
        form=form,
    )


def create_app(settings: ApprovalSettings, db: HostDB) -> FastAPI:
    key = settings.hmac_key_bytes()
    origins = {f"http://127.0.0.1:{settings.port}", f"http://localhost:{settings.port}"}
    app = FastAPI(title="cifixer approval service")

    def _row(run_id: str) -> ApprovalRow:
        row = db.get_approval(run_id)
        if row is None:
            raise HTTPException(404, f"no approval request for run {run_id}")
        return row

    @app.get("/approvals/{run_id}", response_class=HTMLResponse)
    def page(run_id: str) -> str:
        return _page(_row(run_id), key)

    @app.post("/approvals/{run_id}", response_class=HTMLResponse)
    async def post(run_id: str, request: Request) -> HTMLResponse:
        row = _row(run_id)
        origin = request.headers.get("origin")
        if origin is not None and origin not in origins:
            db.append_audit(run_id, "approval", "form_refused", {"reason": "origin"})
            raise HTTPException(403, "cross-origin form post refused")
        fields = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
        got = (fields.get("form_token") or [""])[0]
        if not hmac.compare_digest(got, form_token(key, run_id, row.patch_sha256 or "")):
            db.append_audit(run_id, "approval", "form_refused", {"reason": "form_token"})
            raise HTTPException(403, "missing or invalid form token")
        decision = (fields.get("decision") or [""])[0]
        note = (fields.get("note") or [""])[0].strip() or None
        if decision not in ("approve", "reject"):
            raise HTTPException(400, "decision must be approve or reject")
        if note is not None and len(note) > MAX_NOTE_CHARS:
            raise HTTPException(400, f"note longer than {MAX_NOTE_CHARS} characters")
        result = decide(db, key, run_id, decision, note, "web")  # type: ignore[arg-type]
        if result == "already_decided":
            raise HTTPException(409, "this run was already decided")
        return HTMLResponse(f"<p>Recorded: {html.escape(decision)} for {html.escape(run_id)}.</p>")

    @app.get("/approvals/{run_id}/events")
    def events(run_id: str, after: int = Query(default=0, ge=0)) -> list[dict]:
        _row(run_id)
        return [
            {"id": ev.id, "ts": ev.ts, "kind": ev.kind, "actor": ev.actor, "detail": ev.detail}
            for ev in db.audit_events(run_id)
            if ev.id > after and ev.kind in STREAM_KINDS
        ]

    return app


def start_telegram(settings: ApprovalSettings, db: HostDB) -> threading.Thread | None:
    """Start the Telegram notifier/poller thread when a bot token is configured (Task 5)."""
    if not settings.telegram_bot_token:
        return None
    from cifixer.approval.telegram import run_forever

    t = threading.Thread(target=run_forever, args=(settings, db), name="telegram", daemon=True)
    t.start()
    return t


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="cifixer approval service (127.0.0.1:8701)")
    ap.parse_args(argv)
    settings = load_approval_settings()
    db = HostDB(settings.host_db_path)
    start_telegram(settings, db)
    uvicorn.run(create_app(settings, db), host=DEFAULT_HOST, port=settings.port)


if __name__ == "__main__":
    main()
