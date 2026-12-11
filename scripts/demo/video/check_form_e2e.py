"""End-to-end check of the approval form in a real browser (headless Edge), on an ISOLATED second
approval service: its own port, a temporary SQLite DB with two fake approval requests, a throwaway
HMAC key, no Telegram poller, no trace reader, no executor. It never touches the real host DB or
the running :8701 service.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\check_form_e2e.py [--port 8799]

Clicks "Reject with a note" (+ note, "Send to the agent") on run e2e-reject and "Approve and open
PR" on run e2e-approve, and reports each POST's status, the page shown after it, and the DB row.
Background (2026-12-10): run_page.html's `no-referrer` policy made Edge send `Origin: null`, which
the service refuses (403, JSON shown in the browser)."""

from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SHA = "b" * 64
DIFF = "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
NOTE = "Keep the change minimal."


def serve(port: int, db_path: Path, key: str) -> None:
    """Run in the project .venv: the isolated instance (no Telegram, no trace, no executor)."""
    import uvicorn

    from cifixer.approval.config import ApprovalSettings
    from cifixer.approval.service import create_app
    from cifixer.store.db import HostDB

    db = HostDB(db_path)
    for run_id in ("e2e-reject", "e2e-approve"):
        db.record_approval_request(run_id, "bugsinpy:thefuck-10", SHA, DIFF,
                                   {"original_cmd_pass": True, "suite_new_failures": [], "p9": None},
                                   [], "fake approval for the form check")  # fmt: skip
    settings = ApprovalSettings(approval_hmac_key=key, host_db_path=db_path, port=port)
    uvicorn.run(create_app(settings, db), host="127.0.0.1", port=port, log_level="warning")


def _wait_up(url: str, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError(f"isolated approval service did not come up at {url}")


def drive(port: int) -> int:
    """Run in .venv-video (Playwright): click both decisions in headless Edge, report, return rc."""
    from playwright.sync_api import sync_playwright

    if port == 8701:
        raise SystemExit("refusing to use port 8701 (the real approval service)")
    tmp = Path(tempfile.mkdtemp(prefix="cifixer-form-e2e-"))
    db_path = tmp / "host.sqlite"
    key = secrets.token_hex(32)
    server = subprocess.Popen(
        [str(ROOT / ".venv" / "Scripts" / "python.exe"), str(Path(__file__).resolve()), "--serve",
         "--port", str(port), "--db", str(db_path), "--key", key],
        cwd=ROOT,
    )  # fmt: skip
    base = f"http://127.0.0.1:{port}"
    ok = True
    try:
        _wait_up(f"{base}/runs/e2e-reject")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            for run_id, decision in (("e2e-reject", "reject"), ("e2e-approve", "approve")):
                page.goto(f"{base}/runs/{run_id}", wait_until="networkidle")
                policy = page.evaluate(
                    "document.querySelector('meta[name=referrer]')?.content || '(none)'"
                )
                if decision == "reject":
                    page.locator("details.reject > summary").first.click()
                    page.fill("#note", NOTE)
                    button = page.locator("button[name=decision][value=reject]").first
                else:
                    button = page.locator("button[name=decision][value=approve]").first
                with page.expect_response(lambda r: r.request.method == "POST") as resp_info:
                    button.click()
                resp = resp_info.value
                origin = resp.request.headers.get("origin")
                page.wait_for_load_state()
                body = page.inner_text("body")[:120].replace("\n", " ")
                print(f"{decision:7s} referrer-policy={policy!r} Origin={origin!r} "
                      f"POST -> {resp.status}; page: {body!r}")  # fmt: skip
                ok &= resp.status == 200 and "detail" not in body
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=30)
    # The isolated DB's rows (read after the server stopped).
    import sqlite3

    with sqlite3.connect(db_path) as c:
        for row in c.execute(
            "select run_id, status, decided_via, note from approvals order by run_id"
        ):
            print("db row:", row)
            ok &= row[1] in ("approve", "reject") and row[2] == "web"
    print("FORM E2E:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--db", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--key", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.serve:
        serve(a.port, a.db, a.key)
        return 0
    return drive(a.port)


if __name__ == "__main__":
    sys.exit(main())
