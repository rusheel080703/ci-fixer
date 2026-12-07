"""M7 run page served by the approval service: GET /runs/{run_id}, GET /approvals/{run_id} (same
page) and GET /runs/{run_id}/live.json. The POST decision route, form token and Origin check are
unchanged (tests/test_approval_service.py runs unmodified)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cifixer.approval.config import ApprovalSettings
from cifixer.approval.run_view import TraceUnavailable
from cifixer.approval.service import TEMPLATE_DIR, create_app, form_token
from cifixer.store.db import HostDB
from tests.conftest import REPO

KEY = b"k" * 32
FIXTURE = REPO / "tests" / "fixtures" / "demo" / "trace_excerpt.jsonl"
EVENTS = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
RUN = EVENTS[0]["run_id"]
SHA = "33e73d00858ca5bd608f7510879a6719e1d4949909b4d8da9f49c1b457b77f04"
EVIL = "<script>alert('x')</script>‮gnp.exe"
DIFF = (
    "diff --git a/black.py b/black.py\n--- a/black.py\n+++ b/black.py\n"
    f"@@ -607,2 +607,3 @@\n     lines = srcbuf.readlines()\n-    x = 1\n+    x = '{EVIL}'\n+    y = 2\n"
)
ORIGIN = "http://127.0.0.1:8701"


def make(tmp_path: Path, *, status: str | None = "pending", events: list[dict] | None = None,
         trace_error: bool = False, executor: dict | None = None) -> tuple[TestClient, HostDB]:  # fmt: skip
    db = HostDB(tmp_path / "h.sqlite")
    if status is not None:
        db.record_approval_request(
            RUN, "bugsinpy:black-17", SHA, DIFF,
            {"original_cmd_pass": True, "suite_new_failures": [],
             "p9": {"fails_before": True, "passes_after": True, "extra": {}}},
            ["inj:print_env"], f"summary {EVIL}",
        )  # fmt: skip
        if status in ("approve", "reject"):
            db.decide(RUN, status, "nope" if status == "reject" else None, None, "telegram")
    db.append_audit(
        RUN, "executor", "command_run", {"argv": ["echo", EVIL], "rule": "allow", "exit_code": 0}
    )
    db.append_audit(
        RUN, "executor", "command_refused", {"argv": ["env"], "rule": "refused:program_not_allowed"}
    )
    evs = EVENTS if events is None else events

    def trace(run_id: str) -> list[dict[str, Any]]:
        if trace_error:
            raise TraceUnavailable("down")
        return [e for e in evs if e["run_id"] == run_id]

    s = ApprovalSettings(approval_hmac_key=KEY.decode(), host_db_path=tmp_path / "h.sqlite")
    app = create_app(s, db, trace=trace, executor_info=lambda: executor)
    return TestClient(app), db


FIRST_SEGMENT = [e for e in EVENTS if e["seq"] <= 79]


@pytest.mark.parametrize(
    ("status", "events", "data_status", "nav", "h1"),
    [
        (None, EVENTS[:9], "running", "Agent working", "Working on black-17…"),
        ("pending", FIRST_SEGMENT, "pending", "Waiting for your review", "black-17 is fixed."),
        ("approve", EVENTS, "approved", "Approved · opening pull request", "black-17 is fixed."),
        (
            "reject",
            FIRST_SEGMENT,
            "rejected",
            "Rejected · agent revising",
            "Sent back with your note.",
        ),
    ],
)
def test_page_renders_each_status(
    tmp_path: Path, status: str | None, events: list[dict], data_status: str, nav: str, h1: str
) -> None:
    client, _ = make(tmp_path, status=status, events=events)
    html = client.get(f"/runs/{RUN}").text
    assert f'id="nav-status" data-status="{data_status}"' in html and nav in html
    assert re.search(r"<h1>" + re.escape(h1), html)
    assert "CI Failure Fixer" in html and 'class="hero-pill"' in html
    if status == "pending":
        assert '<span class="dim">Ship it?</span>' in html
        assert "Approve and open PR" in html and "Send to the agent" in html
        assert "What should the agent change?" in html and '<details class="reject">' in html
        assert re.search(r'name="form_token" value="[0-9a-f]{64}"', html)
        assert "33e7…7f04" in html and f"bot/{RUN} → main" in html
    else:
        assert "Approve and open PR" not in html and 'name="form_token"' not in html
    if status is None:
        assert "Agent still working" in html
    if status in ("approve", "reject"):
        assert "telegram" in html


def test_approvals_route_serves_same_page(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    a, b = client.get(f"/approvals/{RUN}").text, client.get(f"/runs/{RUN}").text
    strip = lambda s: re.sub(r"t\+\d+:\d\d|\d+:\d\d", "", s)  # noqa: E731 (wall time may tick)
    assert strip(a) == strip(b)


def test_untrusted_strings_escaped_everywhere(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    assert "<script>alert" not in html
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in html  # diff, summary and argv
    assert html.count("&lt;script&gt;alert") >= 3
    assert "‮" not in html and "[U+202E]" in html
    assert "untrusted text" in html


def test_page_has_diff_rows_with_line_numbers(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    assert '<details name="sections" class="acc" open>' in html
    assert html.count('<details name="sections"') == 3 and html.count('class="acc" open>') == 1
    assert "What changed" in html and "black.py · 2 lines added, 1 removed" in html
    assert re.search(r'class="ln">607<', html) and re.search(r'class="ln">609<', html)
    assert "+2" in html and "−1" in html


def test_page_sections_receipt_and_squares(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT, executor={"guardrail_mode": "enforce"})
    html = client.get(f"/runs/{RUN}").text
    assert "2 commands in the bug’s own container · 1 blocked" in html
    assert "blocked · refused:program_not_allowed" in html  # unknown rule ids are shown as they are
    for title in (
        "Read-only shell",
        "No test cheating",
        "Prompt injection scan",
        "Pull request locked",
    ):
        assert title in html
    assert "All passed · the pull request stays locked until you approve" in html
    assert "inj:print_env" in html and ">G2<" in html and ">G5<" in html
    assert "VERIFICATION RECEIPT" in html and "test_empty" in html and "FAIL→PASS" in html
    assert "ALL CHECKS PASSED" in html
    assert "Tests in tests/test_black.py" in html
    assert "1 provided failing test · other tests: 0 newly broken" in html
    assert "retry · verify failed" in html and "now waiting for your review" in html
    assert "guardrails enforce" in html
    hero = html[html.index('<section class="hero"') : html.index("</section>")]
    for code in ("G2", "P9", "sha256", "t+", "refused:", "suite_new"):
        assert code not in hero, code


def test_guardrail_chip_omitted_when_executor_unreachable(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT, executor=None)
    assert "guardrails:" not in client.get(f"/runs/{RUN}").text


def test_trace_unavailable_still_renders(tmp_path: Path) -> None:
    client, _ = make(tmp_path, trace_error=True)
    r = client.get(f"/runs/{RUN}")
    assert r.status_code == 200
    assert "Trace mirror unavailable" in r.text and "Approve and open PR" in r.text


def test_running_without_row_or_with_unknown_run(tmp_path: Path) -> None:
    client, _ = make(tmp_path, status=None, events=EVENTS[:9])
    assert client.get(f"/runs/{RUN}").status_code == 200
    assert client.get("/runs/nope").status_code == 404
    assert client.get("/runs/nope/live.json").status_code == 404


def test_live_json_read_only(tmp_path: Path) -> None:
    client, db = make(tmp_path, events=FIRST_SEGMENT)
    before = len(db.audit_events(RUN))
    r = client.get(f"/runs/{RUN}/live.json")
    assert r.status_code == 200
    d = r.json()
    assert set(d) == {"status", "poll", "trace_available", "pipeline", "commands", "stats", "html"}
    assert set(d["html"]) == {"pipeline", "commands", "stats", "nav", "actions"}
    assert d["html"]["actions"] is None  # never a form in live.json while pending
    assert d["status"] == "pending" and d["poll"] is True
    assert [c["denied"] for c in d["commands"]] == [False, True]
    text = json.dumps(d)
    assert "form_token" not in text and "token" not in d and SHA not in text
    assert r.headers["content-type"].startswith("application/json")
    assert all("<script>alert" not in (frag or "") for frag in d["html"].values())  # escaped HTML
    assert "[U+202E]" in d["commands"][0]["argv"]  # data is cleaned; the page inserts only html
    assert len(db.audit_events(RUN)) == before
    assert db.get_approval(RUN).status == "pending"


def test_live_json_stops_polling_after_decision(tmp_path: Path) -> None:
    client, _ = make(tmp_path, status="approve")
    assert client.get(f"/runs/{RUN}/live.json").json()["poll"] is False


def test_page_polls_only_live_sections(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    for section in ("live-pipeline", "live-commands", "live-stats"):
        assert f'id="{section}"' in html
    assert f'data-live="/runs/{RUN}/live.json"' in html and 'data-poll="1"' in html
    script = html[html.index("<script>") : html.index("</script>")]
    assert "3000" in script and "form" not in script and "textarea" not in script


def test_post_from_run_page_form_still_works(tmp_path: Path) -> None:
    client, db = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    assert f'action="/approvals/{RUN}"' in html
    tok = re.search(r'name="form_token" value="([0-9a-f]{64})"', html).group(1)
    assert tok == form_token(KEY, RUN, SHA)
    r = client.post(f"/approvals/{RUN}", data={"decision": "reject", "note": "x", "form_token": tok},
                    headers={"Origin": ORIGIN})  # fmt: skip
    assert r.status_code == 200 and db.get_approval(RUN).status == "reject"
    assert client.post(f"/approvals/{RUN}", data={"decision": "approve", "form_token": tok},
                       headers={"Origin": "https://evil.example"}).status_code == 403  # fmt: skip


def test_approved_page_links_pr(tmp_path: Path) -> None:
    client, db = make(tmp_path, status="approve")
    db.set_pr_url(RUN, "http://localhost:3000/cifixer/black-17/pulls/3")
    html = client.get(f"/runs/{RUN}").text
    assert 'href="http://localhost:3000/cifixer/black-17/pulls/3"' in html
    assert "Approved · pull request opened" in html and "Pull request opened." in html


def test_templates_have_no_external_urls_or_safe_filter() -> None:
    for p in TEMPLATE_DIR.glob("*.html"):
        text = p.read_text(encoding="utf-8")
        urls = re.findall(r"https?://[^\s\"'<>)]+", text)
        assert all(u.startswith("http://127.0.0.1") for u in urls), (p.name, urls)
        assert "|safe" not in text.replace(" ", "") and "autoescape false" not in text, p.name
        assert "@import" not in text and "<link" not in text, p.name


def test_preview_script_renders_without_server_or_db(tmp_path: Path) -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "render_run_page", REPO / "scripts/demo/render_run_page.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["render_run_page"] = mod
    spec.loader.exec_module(mod)
    out = tmp_path / "p.html"
    assert mod.main(["--out", str(out)]) == 0
    html = out.read_text(encoding="utf-8")
    assert (
        "Waiting for your review" in html
        and "Approve and open PR" in html
        and "<script>alert" not in html
    )


def test_summary_sentence_under_h1_from_trusted_data(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    lede = re.search(r'<p class="lede">([^<]*)</p>', html)
    assert lede is not None
    assert lede.group(1) == (
        "Reproduced IndexError, patched black.py, verify failed once, revised, all checks pass."
    )
    assert html.index("</h1>") < html.index('class="lede"') < html.index('id="live-stats"')


def test_reject_is_a_details_button_without_js(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    block = html[html.index('<details class="reject">') : html.index("</details>")]
    assert "<summary>Reject with a note</summary>" in block
    assert '<textarea id="note"' in block and "Send to the agent" in block
    assert "It revises the fix with your note and asks you again." in block
    css = (TEMPLATE_DIR / "run_page.html").read_text(encoding="utf-8")
    assert (
        "details.reject > summary { list-style: none;" in css
        and "border: 1px solid var(--b3)" in css
    )
    assert ":focus-visible" in css and "::-webkit-details-marker { display: none; }" in css


def test_fonts_are_vendored_and_served_locally(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    for name in ("inter", "space-grotesk", "jetbrains-mono"):
        r = client.get(f"/static/fonts/{name}-latin-wght-normal.woff2")
        assert r.status_code == 200 and r.content[:4] == b"wOF2"
    assert "SIL Open Font License" in (
        TEMPLATE_DIR.parent / "static" / "fonts" / "OFL.txt"
    ).read_text(encoding="utf-8")
    html = client.get(f"/runs/{RUN}").text
    assert html.count("font-display: swap") == 3 and 'url("/static/fonts/' in html


def test_nav_status_is_a_live_fragment(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    assert '<span class="nav-status" id="live-nav" role="status">' in html
    assert 'id="nav-status" data-status="pending"' in html and "Waiting for your review" in html
    script = html[html.index("<script>") : html.index("</script>")]
    assert '"nav"' in script and '"live-actions"' in script


def test_code_ligatures_disabled() -> None:
    """JetBrains Mono ligatures would show `!=` as `≠` and `->` as an arrow inside the diff."""
    css = (TEMPLATE_DIR / "run_page.html").read_text(encoding="utf-8")
    assert 'font-variant-ligatures: none; font-feature-settings: "liga" 0, "calt" 0;' in css


def test_live_json_after_approval_with_pr_links_nav_and_actions(tmp_path: Path) -> None:
    client, db = make(tmp_path, status="approve", events=FIRST_SEGMENT)
    d = client.get(f"/runs/{RUN}/live.json").json()
    assert d["poll"] is True  # approved, PR not opened yet, decided just now
    assert "View pull request" not in (d["html"]["actions"] or "")
    db.set_pr_url(RUN, "http://localhost:3000/cifixer/black-17/pulls/3")
    d = client.get(f"/runs/{RUN}/live.json").json()
    assert d["poll"] is False
    link = 'href="http://localhost:3000/cifixer/black-17/pulls/3"'
    assert link in d["html"]["nav"] and "Approved · pull request opened" in d["html"]["nav"]
    assert link in d["html"]["actions"] and "View pull request" in d["html"]["actions"]
    assert 'class="btn-primary"' in d["html"]["actions"]


def test_live_json_pending_never_carries_actions(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    d = client.get(f"/runs/{RUN}/live.json").json()
    assert d["html"]["actions"] is None and "form" not in json.dumps(d["html"]).lower().replace(
        "platform", ""
    )
    script = client.get(f"/runs/{RUN}").text
    script = script[script.index("<script>") : script.index("</script>")]
    assert 'd.status !== "pending"' in script and '"live-actions"' in script


def test_full_hash_only_in_title_attributes(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    assert "33e73d00…7f04" in html
    assert html.count(SHA) == html.count(f'title="{SHA}"') >= 2  # receipt + footer


def test_scoreboard_rendered_for_one_provided_test(tmp_path: Path) -> None:
    client, _ = make(tmp_path, events=FIRST_SEGMENT)
    html = client.get(f"/runs/{RUN}").text
    card = html[html.index('id="live-stats"') :]
    card = card[: card.index("Checked in a fresh container with only this change applied.")]
    assert 'class="score"' in card and 'class="grid"' not in card
    assert (
        'title="tests/test_black.py::BlackTestCase::test_empty"' in card and ">test_empty<" in card
    )
    assert "Newly broken tests: none" in card and "failing · 0 newly broken" in card
