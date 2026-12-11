"""M4 Task 4 (R7): approval service on 127.0.0.1:8701. Decisions sign the G5 token for the
executor's stored hash; the page shows the stored diff, verification, warnings and the command
stream from audit_events. Human-only: tests call the decision function and the form directly."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cifixer.approval import service
from cifixer.approval.config import ApprovalSettings
from cifixer.approval.service import create_app, decide, form_token
from cifixer.security.tokens import verify_token
from cifixer.store.db import HostDB

KEY = b"k" * 32
SHA = "a" * 64
DIFF = "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-x = '<script>alert(1)</script>'\n+x = 2\n"
REPO = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8701"


@pytest.fixture
def db(tmp_path: Path) -> HostDB:
    d = HostDB(tmp_path / "h.sqlite")
    d.record_approval_request(
        "r1", "bugsinpy:thefuck-10", SHA, DIFF,
        {"original_cmd_pass": True, "suite_new_failures": [], "p9": None},
        ["ignore_previous"], "agent <b>summary</b>",
    )  # fmt: skip
    return d


@pytest.fixture
def client(db: HostDB, tmp_path: Path) -> TestClient:
    s = ApprovalSettings(approval_hmac_key=KEY.decode(), host_db_path=tmp_path / "h.sqlite")
    return TestClient(create_app(s, db))


def _post(
    client: TestClient,
    decision: str,
    note: str = "",
    tok: str | None = None,
    origin: str | None = ORIGIN,
):  # noqa: ANN202
    data = {"decision": decision, "note": note, "form_token": tok or form_token(KEY, "r1", SHA)}
    headers = {"Origin": origin} if origin else {}
    return client.post("/approvals/r1", data=data, headers=headers)


def test_page_shows_stored_diff_escaped(client: TestClient) -> None:
    html = client.get("/approvals/r1").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)" not in html
    assert "agent &lt;b&gt;summary&lt;/b&gt;" in html and "untrusted" in html


def test_page_shows_verification_and_warnings(client: TestClient) -> None:
    html = client.get("/approvals/r1").text
    assert "original_cmd_pass" in html and "ignore_previous" in html
    assert SHA in html
    assert re.search(r'name="form_token" value="[0-9a-f]{64}"', html)


def test_events_endpoint_after_id(client: TestClient, db: HostDB) -> None:
    a = db.append_audit("r1", "executor", "command_run", {"argv": ["ls"]})
    db.append_audit("r1", "executor", "agent_failure_class", {"x": 1})  # not a stream kind
    db.append_audit("r2", "executor", "command_run", {"argv": ["other run"]})
    b = db.append_audit("r1", "executor", "injection_flag", {"flags": ["f"]})
    ev = client.get("/approvals/r1/events", params={"after": 0}).json()
    assert [e["id"] for e in ev] == [a, b]
    assert [e["id"] for e in client.get("/approvals/r1/events", params={"after": a}).json()] == [b]


def test_approve_signs_token_for_stored_hash(client: TestClient, db: HostDB) -> None:
    r = _post(client, "approve")
    assert r.status_code == 200
    row = db.get_approval("r1")
    assert (row.status, row.decided_via) == ("approve", "web")
    verify_token(KEY, row.token, "r1", SHA)  # raises if wrong
    detail = db.audit_events("r1", "approval_decided")[0].detail
    assert detail == {"decision": "approve", "via": "web", "patch_sha256": SHA}


def test_reject_note_stored_no_token(client: TestClient, db: HostDB) -> None:
    assert _post(client, "reject", note="use the helper").status_code == 200
    row = db.get_approval("r1")
    assert (row.status, row.note, row.token) == ("reject", "use the helper", None)


def test_decide_twice_first_wins(db: HostDB) -> None:
    assert decide(db, KEY, "r1", "approve", None, "telegram") == "decided"
    token = db.get_approval("r1").token
    assert decide(db, KEY, "r1", "reject", "late", "web") == "already_decided"
    row = db.get_approval("r1")
    assert (row.status, row.token, row.decided_via) == ("approve", token, "telegram")
    assert decide(db, KEY, "nope", "approve", None, "web") == "unknown"


def test_second_form_post_409(client: TestClient) -> None:
    assert _post(client, "approve").status_code == 200
    assert _post(client, "reject").status_code == 409


def test_form_post_without_form_token_403(client: TestClient, db: HostDB) -> None:
    r = client.post("/approvals/r1", data={"decision": "approve"}, headers={"Origin": ORIGIN})
    assert r.status_code == 403
    assert _post(client, "approve", tok="0" * 64).status_code == 403
    assert db.get_approval("r1").status == "pending"


def test_form_post_foreign_origin_403(client: TestClient, db: HostDB) -> None:
    assert _post(client, "approve", origin="https://evil.example").status_code == 403
    assert _post(client, "approve", origin="null").status_code == 403
    assert db.get_approval("r1").status == "pending"
    assert _post(client, "approve", origin="http://localhost:8701").status_code == 200


def test_bad_decision_or_long_note_400(client: TestClient) -> None:
    assert _post(client, "maybe").status_code == 400
    assert _post(client, "reject", note="x" * 2001).status_code == 400


def test_unknown_run_404(client: TestClient) -> None:
    assert client.get("/approvals/nope").status_code == 404
    r = client.post("/approvals/nope", data={"decision": "approve", "form_token": "0" * 64})
    assert r.status_code == 404


def test_service_binds_loopback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = {}
    monkeypatch.setattr(service.uvicorn, "run", lambda app, **kw: seen.update(kw))
    s = ApprovalSettings(approval_hmac_key=KEY.decode(), host_db_path=tmp_path / "h.sqlite")
    monkeypatch.setattr(service, "load_approval_settings", lambda: s)
    service.main([])
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8701


def test_no_llm_import_in_approval() -> None:
    for p in (REPO / "src" / "cifixer" / "approval").rglob("*.py"):
        src = p.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(from|import)\s+(cifixer\.agent|openai)\b", src, re.M), p


def test_run_page_referrer_policy_keeps_the_form_origin(client: TestClient) -> None:
    # Demo prep, 2026-12-10: `no-referrer` made Edge/Chromium send `Origin: null` on the form POST,
    # which this service refuses (test_form_post_foreign_origin_403), so every web-form decision
    # failed in the browser with a raw 403 JSON page. `same-origin` sends the real origin to this
    # service and still no referrer to other sites (the PR link keeps rel="noreferrer").
    for path in ("/runs/r1", "/approvals/r1"):
        html = client.get(path).text
        assert '<meta name="referrer" content="same-origin">' in html
        assert 'content="no-referrer"' not in html
