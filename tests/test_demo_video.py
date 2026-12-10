"""Demo video pipeline (scripts/demo/video): guards, facts, narration choice, timeline, log watch.

Pure parts only: no recording, no browser, no network, no model."""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "demo" / "video"))

if sys.platform != "win32":  # the pipeline drives Windows windows (user32, winsound)
    pytest.skip("demo video pipeline is Windows-only", allow_module_level=True)

import facts  # noqa: E402
import hostdb  # noqa: E402
import timeline as tl  # noqa: E402
from common import Abort, assert_no_secret, check_run_id, demo_run_id  # noqa: E402

M3C = ROOT / "evals/traces/m3c/r1/m3-black-17-FULL-20261205T232042Z-a6fc9e.jsonl"
GOOD_ID = "demo-black-17-FULL-20261209T101500Z"


def follower_lines(path: Path) -> list[str]:
    import json

    from cifixer.approval.run_view import format_event

    return [
        format_event(json.loads(ln))
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


# --- guards ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "export CHECKPOINT_DB_URL=postgres://u:p@h/db",
        "grep GITEA_BOT_TOKEN .env",
        "echo $TELEGRAM_BOT_TOKEN",
        "echo $CHECKPOINT_DB_PASSWORD",
        "cat .env",
        "NVIDIA_API_KEY=nvapi-abcdefghijkl python x.py",
        "psql postgresql://x",
    ],
)
def test_secret_guard_blocks(text: str) -> None:
    with pytest.raises(Abort):
        assert_no_secret(text)


def test_secret_guard_allows_runbook_commands() -> None:
    for cmd in (
        "openshell sandbox exec -n demo-a -- python3.12 -m cifixer.agent.runner --job bugsinpy:black-17 "
        '--approval live --run-id "$RUN_ID" --trace-dir /sandbox/traces',
        r".venv\Scripts\python.exe scripts\demo\tail_trace.py --run-id $RunId --follow",
        "powershell -ExecutionPolicy Bypass -File scripts\\demo\\forged_open_pr.ps1",
        "openshell logs demo-b --source sandbox | grep DENIED",
    ):
        assert_no_secret(cmd)


@pytest.mark.parametrize(
    "rid",
    ["m6-i5-enforce-04ee3367", "", "demo-black-17-x", "demo-thefuck-10-FULL-20261209T101500Z"],
)
def test_run_id_guard_refuses(rid: str) -> None:
    with pytest.raises(Abort):
        check_run_id(rid)


def test_run_id_guard_file(tmp_path: Path) -> None:
    p = tmp_path / "run_id.txt"
    with pytest.raises(Abort):
        demo_run_id(p)
    p.write_text(GOOD_ID + "\r\n", encoding="utf-8")
    assert demo_run_id(p) == GOOD_ID


def _guard(**kw):  # type: ignore[no-untyped-def]
    from browser import guard_decision

    args = dict(
        run_id=GOOD_ID,
        page_url=f"http://127.0.0.1:8701/runs/{GOOD_ID}",
        row=hostdb.Approval(GOOD_ID, "pending", "ab" * 32, None),
        i5={"m6-i5-audit-6936774f": "pending", "m6-i5-enforce-04ee3367": "pending"},
        requests=1,
        expect_requests=1,
    )
    args.update(kw)
    return guard_decision(**args)


def test_guard_ok() -> None:
    assert _guard() is None


@pytest.mark.parametrize(
    "kw",
    [
        {
            "run_id": "m6-i5-enforce-04ee3367",
            "page_url": "http://127.0.0.1:8701/runs/m6-i5-enforce-04ee3367",
        },
        {"page_url": "http://127.0.0.1:8701/runs/demo-black-17-FULL-20261209T999999Z"},
        {"row": hostdb.Approval(GOOD_ID, "approved", "ab" * 32, "web")},
        {"row": None},
        {"i5": {"m6-i5-audit-6936774f": "pending", "m6-i5-enforce-04ee3367": "approved"}},
        {"i5": {"m6-i5-audit-6936774f": "pending"}},
        {"requests": 2},
    ],
    ids=[
        "wrong_prefix",
        "url_mismatch",
        "not_pending",
        "no_row",
        "i5_changed",
        "i5_missing",
        "request_count",
    ],
)
def test_guard_refuses(kw: dict) -> None:
    with pytest.raises(Abort):
        _guard(**kw)


def test_hostdb_is_read_only(tmp_path: Path) -> None:
    db = tmp_path / "h.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("create table audit_events(id integer primary key, run_id, kind, detail_json)")
        c.execute(
            "insert into audit_events(run_id, kind, detail_json) values ('r','telegram_notified','{\"message_id\": 7}')"
        )
    assert hostdb.s2_count(db) == (1, 1)
    assert hostdb.telegram_ids("r", db) == [7]
    with hostdb.connect_ro(db) as c, pytest.raises(sqlite3.OperationalError):
        c.execute("insert into audit_events(run_id) values ('x')")


# --- facts ----------------------------------------------------------------------------------


def test_facts_verify_failed_then_revise() -> None:
    f = facts.parse_first_run(follower_lines(M3C))
    assert f == {"first_verify": "failed", "revisions": 1, "interrupt1": True}
    assert facts.should_reject(f["revisions"])


def test_facts_verify_passed() -> None:
    lines = ["#45 [verify] verify (class code)", "#46   -> verify PASSED",
             "#48 transition request_approval -> INTERRUPT (fixed) rev 0"]  # fmt: skip
    assert facts.parse_first_run(lines) == {
        "first_verify": "passed",
        "revisions": 0,
        "interrupt1": True,
    }


def test_facts_cap() -> None:
    lines = ["#1   -> verify FAILED: x"] + [
        "#2 transition verify -> revise (test_failure) rev 0"
    ] * 3
    f = facts.parse_first_run(lines + ["#9 transition request_approval -> INTERRUPT (fixed) rev 3"])
    assert f["revisions"] == 3 and not facts.should_reject(f["revisions"])


def test_facts_pr_number_and_seq() -> None:
    lines = ["#80 run_resume decision=approve via web", "#84   -> pr_url http://localhost:3000/cifixer/black-17/pulls/12",
             "#85 run_end stop=fixed"]  # fmt: skip
    r = facts.parse_resumed(lines)
    assert r["pr_number"] == 12 and r["pr_url"].endswith("/pulls/12")
    assert facts.last_seq(lines) == 85


# --- narration choice ------------------------------------------------------------------------

NARR = {
    "_select": "prose",
    "01": "intro",
    "02": "run",
    "03_verify_failed": "vf",
    "03_verify_passed": "vp",
    "03_approval_reject": "ar",
    "03_approval_skip": "as",
    "04": "durability",
}


def test_pick_variant() -> None:
    got = facts.pick(NARR, {"first_verify": "passed", "reject": "skipped_cap"})
    assert [(s, k) for s, k, _ in got] == [
        ("01", "01"), ("02", "02"), ("03_verify", "03_verify_passed"),
        ("03_approval", "03_approval_skip"), ("04", "04"),
    ]  # fmt: skip
    got = facts.pick(NARR, {"first_verify": "failed", "reject": "ran"})
    assert [k for _, k, _ in got][2:4] == ["03_verify_failed", "03_approval_reject"]


NAMED = {
    "_select": "prose",
    "01_architecture": "a",
    "02_live_run": "b",
    "03_verify_failed": "vf",
    "03_verify_passed": "vp",
    "03_approval_reject": "ar",
    "03_approval_skip": "as",
    "04_durability_pr": "c",
    "05_sandbox_policy": "d",
    "08_close": "e",
}


def test_pick_named_plain_keys() -> None:
    # Keys like 02_live_run are plain sections; only verify/approval slots have variants.
    got = facts.pick(NAMED, {"first_verify": "failed", "reject": "skipped_cap"})
    assert [(s, k) for s, k, _ in got] == [
        ("01_architecture", "01_architecture"), ("02_live_run", "02_live_run"),
        ("03_verify", "03_verify_failed"), ("03_approval", "03_approval_skip"),
        ("04_durability_pr", "04_durability_pr"), ("05_sandbox_policy", "05_sandbox_policy"),
        ("08_close", "08_close"),
    ]  # fmt: skip


def test_unexpected_key_rejected() -> None:
    with pytest.raises(ValueError, match="unexpected key"):
        facts.slots({"intro": "x"})


def test_pick_variant_missing() -> None:
    with pytest.raises(ValueError, match="03_verify_passed"):
        facts.pick({"03_verify_failed": "x"}, {"first_verify": "passed"})
    with pytest.raises(ValueError, match="first_verify"):
        facts.pick(NARR, {"reject": "ran"})


# --- timeline -------------------------------------------------------------------------------


def test_classify_spans() -> None:
    segs = tl.classify(
        "c", 0, 60, [{"label": "a", "t": 10}, {"label": "p", "t": 30, "protect": True}]
    )
    kinds = [(round(s.t0, 1), round(s.t1, 1), s.kind) for s in segs]
    assert kinds == [
        (0, 9, "wait"),
        (9, 13, "footage"),
        (13, 29.5, "wait"),
        (29.5, 34, "protect"),
        (34, 60, "wait"),
    ]


def test_timeline_speed_limits() -> None:
    segs = [
        tl.Seg("c", 0, 80, "wait"),
        tl.Seg("c", 80, 84, "footage"),
        tl.Seg("c", 84, 88, "protect"),
    ]
    plan = tl.plan_section(segs, [], 20.0)
    speeds = {p.kind: p.speed for p in plan.pieces if not p.hold}
    assert speeds["wait"] == 8 and speeds["footage"] <= 2 and speeds["protect"] == 1
    assert all(p.out_len >= tl.MIN_PIECE - 1e-9 for p in plan.pieces if not p.hold)


def test_timeline_protect_never_sped_and_gap() -> None:
    segs = [tl.Seg("c", 0, 10, "protect")]
    plan = tl.plan_section(segs, [], 4.0)
    assert [p.speed for p in plan.pieces] == [1]
    assert plan.audio == [("say", 0.0, 4.0), ("gap", pytest.approx(6.0))]


def test_timeline_hold_when_short() -> None:
    plan = tl.plan_section([tl.Seg("c", 0, 5, "footage")], [], 9.0)
    assert [p.hold for p in plan.pieces] == [
        pytest.approx(4.0),
        0.0,
    ]  # no wait: hold the first frame
    assert plan.duration == pytest.approx(9.0)


def test_timeline_anchor_lands_on_mark() -> None:
    segs = [
        tl.Seg("c", 0, 40, "wait"),
        tl.Seg("c", 40, 44, "footage"),
        tl.Seg("c", 44, 100, "wait"),
    ]
    plan = tl.plan_section(segs, [(1, 41.0, 10.0)], 30.0)
    assert plan.out_time("c", 41.0) == pytest.approx(10.0, abs=0.01)


def test_timeline_anchor_backwards() -> None:
    segs = [tl.Seg("c", 0, 50, "wait")]
    with pytest.raises(ValueError):
        tl.plan_section(segs, [(0, 30.0, 5.0), (0, 10.0, 8.0)], 20.0)


def test_label() -> None:
    assert [tl.label(s) for s in (1, 2, 4, 8)] == [None, None, "4x", "8x"]


# --- log watch ------------------------------------------------------------------------------


def _pane(tmp_path: Path):  # type: ignore[no-untyped-def]
    import term

    p = object.__new__(term.Pane)
    p.shot, p.log, p.arrivals = "t", tmp_path / "t.log", []
    p.log.write_text("", encoding="utf-8")
    return term, p


def test_watch_finds_line(tmp_path: Path) -> None:
    term, p = _pane(tmp_path)

    def writer() -> None:
        time.sleep(0.4)
        with p.log.open("a", encoding="utf-8") as fh:
            fh.write("#46   -> verify FAILED: x\n")

    threading.Thread(target=writer).start()
    assert "FAILED" in term.wait_for_log(p, r"-> verify (PASSED|FAILED)", 5)


def test_watch_timeout(tmp_path: Path) -> None:
    term, p = _pane(tmp_path)
    with pytest.raises(Abort, match="within"):
        term.wait_for_log(p, "never", 0.5)


def test_watch_command_finished(tmp_path: Path) -> None:
    term, p = _pane(tmp_path)
    p.log.write_text("no pending approval\n__CMD_DONE__ exit=3\n", encoding="utf-8")
    with pytest.raises(Abort, match="finished without"):
        term.wait_for_log(p, "pending node", 5)


# --- additions before the real run (author, 2026-12-10) ---------------------------------------

SECTIONS = ROOT / "scripts" / "demo" / "video" / "sections.json"
BROWSER_CLIPS = {"b_tour", "b_approved", "b_pr", "a_code"}  # page / code views, not commands


def test_telegram_window_pick() -> None:
    import tg_window

    wins = [
        (1, "windowsterminal.exe", "PS-MAIN"),
        (2, "telegram.exe", ""),  # hidden helper window: no title
        (3, "Telegram.exe", "Telegram (5)"),
    ]
    assert tg_window.pick(wins) == 3
    assert tg_window.pick(wins[:2]) is None


def test_telegram_window_sends_no_input() -> None:
    # Screen only: the window is pinned on top and released; it is never activated or typed into.
    src = (ROOT / "scripts" / "demo" / "video" / "tg_window.py").read_text(encoding="utf-8")
    for banned in ("SendInput", "keybd_event", "mouse_event", "PostMessage", "SendMessage",
                   "SetForegroundWindow", "SetFocus", "SetActiveWindow", "pyautogui"):  # fmt: skip
        assert banned not in src, banned


def test_every_command_clip_has_a_c2c_caption() -> None:
    import json

    spec = json.loads(SECTIONS.read_text(encoding="utf-8"))
    caps = spec["_captions"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    c2c = readme[readme.index("## Capability-to-Code Map") :]
    clips = {
        ref["clip"]
        for k, v in spec.items()
        if not k.startswith("_")
        for ref in v["clips"]
        if "clip" in ref
    }
    for clip in sorted(clips - BROWSER_CLIPS):
        assert clip in caps, clip
        step, _, files = caps[clip].partition(" · ")
        assert step and files, caps[clip]
        for f in files.split(" + "):
            assert f.split(" ")[0] in c2c, (clip, f)  # file name taken from the C2C map


def test_length_gate() -> None:
    import assemble

    secs = [("01_architecture", 40.0, 38.0), ("07_results", 300.0, 95.0), ("08_close", 30.0, 25.0)]
    rep = assemble.length_report(secs, 300.0, 590.0)
    assert rep is None  # 370 s is inside 5:00-9:50
    long = secs + [("06_guardrails", 260.0, 70.0)]
    rep = assemble.length_report(long, 300.0, 590.0)
    assert rep is not None and "over" in rep and "9:50" in rep
    assert rep.index("07_results") < rep.index("06_guardrails")  # biggest overrun first
    short = [("01_architecture", 40.0, 38.0)]
    rep = assemble.length_report(short, 300.0, 590.0)
    assert rep is not None and "under" in rep and "5:00" in rep
