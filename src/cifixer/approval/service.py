"""Approval service (SPEC §3, §5.3; M4). The only component that signs G5 tokens. Host only, bound
to 127.0.0.1:8701; the sandbox cannot reach it (G1). Human-only: a decision comes from the web form
or a Telegram button press (`approval/telegram.py`), never from code.

    python -m cifixer.approval.service

M7 run page: `GET /runs/{run_id}` (and the same page at `GET /approvals/{run_id}`, the Telegram
link) renders `templates/run_page.html` from `run_view.build_view`: the executor's approvals row
(stored diff, verification, injection flags), `audit_events`, the trace from the Postgres mirror
(read-only connection) and the executor's `GET /version` (guardrail mode). The page works before
an approval row exists (agent still working) and polls `GET /runs/{run_id}/live.json` every 3 s,
replacing only the pipeline, command stream and stats. The agent's summary is shown labeled
untrusted; Jinja autoescape is on and run text is passed through `run_view.clean`.

The form is protected against cross-site posts from the approver's own browser (M4 D11): a POST
needs `form_token = HMAC(key, "form:{run_id}:{patch_sha256}")` from the page, and a POST whose
`Origin` header is not this service's own origin is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import threading
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from cifixer.approval.config import DEFAULT_HOST, ApprovalSettings, load_approval_settings
from cifixer.approval.run_view import PgTraceReader, RunView, TraceUnavailable, build_view
from cifixer.security.tokens import sign_token
from cifixer.store.db import ApprovalRow, Decision, HostDB, Via

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"  # vendored OFL fonts (no external requests)
# live.json section key -> fragment template (the page element ids stay live-<key>)
FRAGMENTS = {"pipeline": "_subway.html", "commands": "_commands.html", "stats": "_squares.html",
             "nav": "_nav.html"}  # fmt: skip
JINJA = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True, undefined=StrictUndefined,
    trim_blocks=True, lstrip_blocks=True,
)  # fmt: skip
EXECUTOR_VERSION_URL = "http://127.0.0.1:8700/version"
MAX_NOTE_CHARS = 2000
TraceFn = Callable[[str], list[dict[str, Any]]]
ExecutorInfoFn = Callable[[], dict[str, Any] | None]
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


def executor_version(url: str = EXECUTOR_VERSION_URL) -> dict[str, Any] | None:
    """The executor's GET /version (guardrail mode chip); None when it is not reachable."""
    try:
        r = httpx.get(url, timeout=0.5)
    except httpx.HTTPError:
        return None
    return r.json() if r.status_code == 200 else None


def render_page(view: RunView, key: bytes | None, static_url: str = "/static") -> str:
    """The run page. A form token only for a pending row (key None: preview without forms)."""
    tok = (
        form_token(key, view.run_id, view.sha)
        if key is not None and view.status == "pending"
        else None
    )
    run_q = quote(view.run_id, safe="")
    return JINJA.get_template("run_page.html").render(
        v=view, form_token=tok, post_url=f"/approvals/{run_q}", live_url=f"/runs/{run_q}/live.json",
        max_note=MAX_NOTE_CHARS, static_url=static_url,
    )  # fmt: skip


def live_payload(view: RunView) -> dict[str, Any]:
    """Read-only data for the page's 3-second poll: pipeline, commands and stats, plus escaped HTML
    fragments for the subway line, section 02, the test card, the nav status and (never while the
    status is pending) the hero actions. No form token, no hash, no approval token."""
    frag: dict[str, str | None] = {
        k: JINJA.get_template(name).render(v=view) for k, name in FRAGMENTS.items()
    }
    frag["actions"] = (
        None
        if view.status == "pending"
        else JINJA.get_template("_actions.html").render(
            v=view, form_token=None, post_url="", max_note=MAX_NOTE_CHARS
        )
    )
    return {
        "status": view.status, "poll": view.poll, "trace_available": view.trace_available,
        "pipeline": [asdict(n) for n in view.pipeline],
        "commands": [asdict(c) for c in view.commands],
        "stats": asdict(view.stats), "html": frag,
    }  # fmt: skip


def create_app(
    settings: ApprovalSettings,
    db: HostDB,
    *,
    trace: TraceFn | None = None,
    executor_info: ExecutorInfoFn | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    key = settings.hmac_key_bytes()
    origins = {f"http://127.0.0.1:{settings.port}", f"http://localhost:{settings.port}"}
    app = FastAPI(title="cifixer approval service")
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    def _row(run_id: str) -> ApprovalRow:
        row = db.get_approval(run_id)
        if row is None:
            raise HTTPException(404, f"no approval request for run {run_id}")
        return row

    def _view(run_id: str, with_executor: bool) -> RunView:
        row = db.get_approval(run_id)
        events: list[dict[str, Any]] | None = None
        if trace is not None:
            try:
                events = trace(run_id)
            except TraceUnavailable:
                events = None
        audit = db.audit_events(run_id)
        if row is None and not events and not audit:
            raise HTTPException(404, f"no approval request or trace for run {run_id}")
        info = executor_info() if (with_executor and executor_info is not None) else None
        return build_view(run_id, row, events, audit, executor_info=info, now=clock())

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(run_id: str) -> str:
        return render_page(_view(run_id, True), key)

    @app.get("/approvals/{run_id}", response_class=HTMLResponse)
    def page(run_id: str) -> str:
        return render_page(_view(run_id, True), key)

    @app.get("/runs/{run_id}/live.json")
    def live(run_id: str) -> dict[str, Any]:
        return live_payload(_view(run_id, False))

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
    uvicorn.run(
        create_app(settings, db, trace=_trace_reader(), executor_info=executor_version),
        host=DEFAULT_HOST, port=settings.port,
    )  # fmt: skip


def _trace_reader() -> TraceFn | None:
    """The Postgres trace mirror (read-only), from the main `.env`'s CHECKPOINT_DB_URL."""
    from cifixer.config import load_settings
    from cifixer.store.checkpointer import checkpoint_url

    settings = load_settings()
    return PgTraceReader(checkpoint_url(settings)) if settings.checkpoint_db_url else None


if __name__ == "__main__":
    main()
