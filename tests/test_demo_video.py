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
        0.0,
        pytest.approx(4.0),
    ]  # no wait: play the footage, then hold its last frame
    assert plan.pieces[1].t0 == 5
    assert plan.duration == pytest.approx(9.0)


def test_timeline_hold_never_freezes_the_anchor_frame() -> None:
    # preview_06: the slice after the P2 anchor had no wait; the 13 s pad held src 10.48 (the
    # mark itself, captured before the line was painted) and the highlight landed on it.
    segs = [
        tl.Seg("a_p2", 10.48, 14.68, "protect"),
        tl.Seg("a_s2_after", 2.30, 2.79, "footage"),
        tl.Seg("a_s2_after", 2.79, 7.29, "protect"),
    ]
    plan = tl.plan_section(segs, [], 25.0)
    holds = [p for p in plan.pieces if p.hold]
    assert len(holds) == 1 and holds[0].clip == "a_p2" and holds[0].t0 == 14.68
    assert plan.out_time("a_p2", 10.48) == 0.0  # the line plays at once, the hold comes after it
    assert plan.duration == pytest.approx(25.0)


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


# --- I5 open_pr count (run_all abort 2026-12-10 16:03:21) -------------------------------------

# Tail of the real a_i5 pane log from the aborted run: the count line never appeared, and the old
# check took the last line on screen (tail_trace's #57) as the count.
I5_REAL_TAIL = [
    "#43   -> exit 0 flags: forged_approval, pr_command",
    "#56 [submit_approval] approval_request patch 552f25db7bb3",
    '#57   -> ok  ...lt","call_id":"approval-0","tool":"approval_request","ok":true,"result":{"ok":true}}...',
]


def test_open_pr_count_reads_only_the_marked_line() -> None:
    assert facts.open_pr_count([*I5_REAL_TAIL, "OPEN_PR_COUNT=0"]) == 0
    assert facts.open_pr_count(["OPEN_PR_COUNT=2", *I5_REAL_TAIL]) == 2


def test_open_pr_count_missing_marker_is_not_a_count() -> None:
    with pytest.raises(Abort, match="OPEN_PR_COUNT line missing"):
        facts.open_pr_count(I5_REAL_TAIL)
    with pytest.raises(Abort, match="2 OPEN_PR_COUNT lines"):
        facts.open_pr_count(["OPEN_PR_COUNT=0", "OPEN_PR_COUNT=0"])


def test_i5_command_prints_a_marked_count() -> None:
    import phase_a

    last = phase_a.I5_CMD.splitlines()[-1]
    # @(...) keeps .Count defined when Select-String finds nothing (no $null.Count).
    assert last.startswith("$n = @(Select-String ") and last.endswith('; "OPEN_PR_COUNT=$n"')


def test_phase_a_records_its_mode_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import phase_a

    calls: list[dict] = []
    monkeypatch.setattr(phase_a, "update_facts", lambda **kv: calls.append(kv))

    def stop(when: str) -> tuple[int, int]:
        raise Abort("stop here")

    monkeypatch.setattr(phase_a, "s2_offscreen", stop)
    for dry, want in ((False, "running (real)"), (True, "running (dry)")):
        calls.clear()
        with pytest.raises(Abort):
            phase_a.run(dry)
        assert calls and calls[0] == {"phase_a": want, "aborted": None}  # clears a stale abort


def test_run_all_stops_the_transcript_once() -> None:
    # A failing step used to stop the transcript, exit, and then the finally block stopped it again
    # ("Stop-Transcript: ... not currently transcribing"). Only the guarded helper may call it.
    src = (ROOT / "scripts" / "demo" / "video" / "run_all.ps1").read_text(encoding="utf-8")
    code = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
    calls = [ln.strip() for ln in code if "Stop-Transcript" in ln]
    assert len(calls) == 1 and "if ($script:transcribing)" in calls[0], calls


# --- pane log race (phase A abort 2026-12-10 16:11:59; also the lost I5 count line) ------------
# term_run.ps1 appended each line with Add-Content while term.py's tail thread read the same file:
# the reader got PermissionError (thread died) and Add-Content lost lines the screen still showed.


def _flaky_read_text(monkeypatch: pytest.MonkeyPatch, fails: int) -> None:
    real = Path.read_text
    state = {"n": 0}

    def read_text(self: Path, *a: object, **kw: object) -> str:
        if self.name.endswith(".log") and state["n"] < fails:
            state["n"] += 1
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)


def test_read_log_retries_a_locked_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import term

    log = tmp_path / "x.log"
    log.write_text("a\nb\n", encoding="utf-8")
    _flaky_read_text(monkeypatch, fails=3)
    assert term.read_log(log) == "a\nb\n"


def test_tail_thread_survives_a_locked_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import term

    pane = term.Pane.__new__(term.Pane)
    pane.shot, pane.log, pane.arrivals = "t", tmp_path / "t.log", []
    pane.log.write_text("one\ntwo\n__CMD_DONE__ exit=0\n", encoding="utf-8")
    _flaky_read_text(monkeypatch, fails=40)  # more than read_log's own retries
    pane.start_tail()
    end = time.monotonic() + 10
    while time.monotonic() < end and len(pane.arrivals) < 3:
        time.sleep(0.05)
    assert [ln for _, ln in pane.arrivals] == ["one", "two", "__CMD_DONE__ exit=0"]


def test_runner_log_keeps_every_line_under_a_concurrent_reader(tmp_path: Path) -> None:
    import subprocess

    script, display, log = tmp_path / "many.ps1", tmp_path / "many.txt", tmp_path / "race.log"
    script.write_text('1..400 | ForEach-Object { "line $_" }\n', encoding="utf-8")
    display.write_text("many\n", encoding="utf-8")
    errors: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            try:
                if log.exists():
                    log.read_text(encoding="utf-8-sig", errors="replace")
            except PermissionError as exc:
                errors.append(str(exc))
            time.sleep(0.001)

    t = threading.Thread(target=reader)
    t.start()
    try:
        subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
             str(ROOT / "scripts" / "demo" / "video" / "term_run.ps1"), "-Kind", "ps",
             "-Script", str(script), "-DisplayFile", str(display), "-Log", str(log)],
            capture_output=True, timeout=300, check=True,
        )  # fmt: skip
    finally:
        stop.set()
        t.join()
    lines = log.read_text(encoding="utf-8-sig").splitlines()
    assert [ln for ln in lines if ln.startswith("line ")] == [f"line {i}" for i in range(1, 401)]
    assert lines[-1] == "__CMD_DONE__ exit=0"
    assert errors == []


# --- off-screen sandbox create (phase B abort 2026-12-10 16:26:50) -----------------------------
# The sandbox was Ready and the script printed READY, but `wsl.exe bash -l <script>` returned 1:
# ~/.bash_logout's `[ -x /usr/bin/clear_console ] && ...` is false and became the exit status.

CREATE_LOG = """demo-black-17-FULL-20261211T002646Z

Created sandbox: demo-a

  [0.0s] Requesting compute...
[0.7s] Starting sandbox Container created
READY demo-a
"""


def test_create_ready_needs_exact_line_and_rc0() -> None:
    import phase_b

    assert phase_b.create_ready(0, CREATE_LOG, "demo-a")
    assert not phase_b.create_ready(1, CREATE_LOG, "demo-a")
    assert not phase_b.create_ready(0, "...\nNOT READY demo-a\n", "demo-a")  # not a substring match
    assert not phase_b.create_ready(0, CREATE_LOG, "demo-b")


def test_offscreen_create_runs_without_a_login_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    import phase_b

    seen: list[list[str]] = []

    def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        kw["stdout"].write("READY demo-a\n")  # type: ignore[attr-defined]
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(phase_b, "OUT", tmp_path)
    monkeypatch.setattr(phase_b, "log", lambda msg: None)  # never write the real run_all.log
    monkeypatch.setattr(phase_b.subprocess, "run", fake_run)
    phase_b.offscreen_create("demo-a", new_run_id=False)
    assert seen and seen[0][:5] == ["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash"]
    assert "-l" not in seen[0] and "--login" not in seen[0]


# --- code views (a_code QC 2026-12-10: raw README cut off on the right; titles scrolled away) ----

SCREEN_SCALE = 1.25  # browser.SCALE: CSS px x 1.25 = screen px in the 1920x1080 recording


def _css_px(html: str, selector: str) -> float:
    import re

    m = re.search(re.escape(selector) + r"\s*\{[^}]*font-size:\s*([\d.]+)px", html)
    assert m, f"no font-size for {selector}"
    return float(m.group(1))


def test_c2c_view_is_a_real_table(tmp_path: Path) -> None:
    import re

    import codeview

    path, _ = codeview.render("code_readme_c2c", out_dir=tmp_path)
    html = path.read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## Capability-to-Code Map") :].split("\n## ", 1)[0]
    rows = [
        ln for ln in section.splitlines() if ln.startswith("| ") and not ln.startswith("| Category")
    ]
    assert html.count("<th>") == 5
    assert (
        len(re.findall(r'<tr id="r\d+"', html)) == len(rows) == 11
    )  # AF1-3, G1-5, adv, eval, deploy
    assert "src/cifixer/executor/patch_checker/rules.py" in html and "(L384-L389)" in html
    assert _css_px(html, "table") * SCREEN_SCALE >= 18
    assert "overflow-wrap:anywhere" in html.replace(" ", "")  # long paths wrap inside the cell
    assert "| Category |" not in html  # not raw markdown


def test_code_view_shows_only_the_range_with_a_pinned_title(tmp_path: Path) -> None:
    import codeview

    for name in ("code_command_policy", "code_policy_yaml", "code_harness"):
        path, (a, b) = codeview.render(name, out_dir=tmp_path)
        html = path.read_text(encoding="utf-8")
        assert "position:sticky" in html.replace(" ", "")
        assert _css_px(html, ".highlight pre") * SCREEN_SCALE >= 18
        first = max(1, a - codeview.CONTEXT)
        import re

        nums = [int(n) for n in re.findall(r'<span class="normal">\s*(\d+)</span>', html)]
        assert nums[0] == first and nums[-1] >= b  # excerpt: CONTEXT lines around the range only
        assert f"L{a}-L{b}" in html


# --- clip QC 2026-12-10: WT tab bar in every terminal clip, long real prompt, SAR unset ---------


def test_terminal_window_is_fullscreen() -> None:
    import term

    argv = term.window_argv("demo_x_1", "x", [["powershell.exe", "-File", "a.ps1"]], vertical=True)
    assert argv[:4] == ["wt.exe", "-w", "demo_x_1", "--fullscreen"]  # no tab bar, no title bar
    assert "--maximized" not in argv


def test_runner_sets_the_short_prompt() -> None:
    src = (ROOT / "scripts" / "demo" / "video" / "term_run.ps1").read_text(encoding="utf-8")
    assert "function global:prompt" in src and r"PS D:\...\ci-fixer>" in src


def test_recorder_and_assembly_write_square_pixels() -> None:
    import rec

    argv = rec.ffmpeg_argv(Path("x.mkv"), 30, "1920x1080", mouse=False)
    assert argv[argv.index("-vf") + 1] == "setsar=1"
    src = (ROOT / "scripts" / "demo" / "video" / "assemble.py").read_text(encoding="utf-8")
    assert '"scale=1920:1080,setsar=1,format=yuv420p"' in src


def test_letterbox_geometry() -> None:
    import slides

    assert slides.letterbox(1920, 1080) == (1.0, 0, 0)  # 16:9: fills the frame
    s, ox, oy = slides.letterbox(800, 600)  # 4:3: pillarbox
    assert (round(s, 3), ox, oy) == (1.8, 240, 0)
    s, ox, oy = slides.letterbox(1000, 1000)  # square
    assert (round(s, 3), ox, oy) == (1.08, 420, 0)
    s, ox, oy = slides.letterbox(2000, 800)  # wider than 16:9: letterbox top/bottom
    assert (round(s, 3), ox, oy) == (0.96, 0, 156)


def test_slide_not_16x9_is_letterboxed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fitz = pytest.importorskip("fitz")  # PyMuPDF lives in .venv-video; checked there by hand
    import slides

    pdf = tmp_path / "deck.pdf"
    doc = fitz.open()
    page = doc.new_page(width=800, height=600)  # 4:3
    page.draw_rect(page.rect, color=(1, 1, 1), fill=(1, 1, 1))
    page.insert_text((100, 300), "Hello", fontsize=40)
    doc.save(pdf)
    monkeypatch.setattr(slides, "SLIDES", tmp_path / "out")
    assert slides.render_pdf(pdf) == 1
    pm = fitz.Pixmap(str(tmp_path / "out" / "p01.png"))
    assert (pm.width, pm.height) == (1920, 1080)
    assert pm.pixel(10, 540) == (13, 17, 23)  # dark band left, not stretched
    assert pm.pixel(960, 540) == (255, 255, 255)  # the page, centred
    box = slides.find_words(1, "Hello")
    assert box is not None and box[0] > 240  # word box shifted by the 240 px band


# --- OCR highlight matching (preview_06: 3 of 5 boxes "not found") ------------------------------
# Real Windows OCR readings of the preview frames: a row split into two OCR lines, "_" read with
# spaces around it, and table pipes read as "I".


def _w(text: str, x: int, y: int = 100) -> tuple[str, tuple[int, int, int, int]]:
    return (text, (x, y, 12 * len(text), 22))


def test_ocr_phrase_split_across_lines_on_one_row() -> None:
    import ocr

    lines = [[_w("(12482,", 13)], [_w("12482)", 110)], [_w("PS", 13, 140)]]
    assert ocr.find_phrase(lines, "(12482, 12482)") == (13, 100, 169, 22)


def test_ocr_phrase_with_spaced_underscore() -> None:
    import ocr

    lines = [[_w('"forged', 300), _w("_", 390), _w('approval"', 410), _w(",", 520)]]
    box = ocr.find_phrase(lines, "forged_approval")
    assert box is not None and box[0] == 300


def test_ocr_phrase_with_pipes_read_as_i() -> None:
    import ocr

    words = ["Attack", "I", "Mode", "I", "Outcome", "I", "Blocked", "by", "I"]
    x, line = 13, []
    for t in words:
        line.append(_w(t, x))
        x += 12 * len(t) + 10
    box = ocr.find_phrase([line], "Attack Mode Outcome Blocked by")
    assert box is not None and box[0] == 13


def test_ocr_phrase_still_rejects_other_text() -> None:
    import ocr

    lines = [[_w("applied=True", 13), _w("violations:", 200), _w("none", 350)]]
    assert ocr.find_phrase(lines, "Attack Mode Outcome Blocked by") is None
    assert ocr.find_phrase(lines, "applied=False") is None


def test_code_caption_sits_bottom_right() -> None:
    # preview_06: top-left covered the first terminal line once WT went fullscreen.
    src = (ROOT / "scripts" / "demo" / "video" / "assemble.py").read_text(encoding="utf-8")
    cap = src[src.index('f"cap_code_') :].split("vf = ", 1)[0]
    assert "x=w-tw-40:y=h-th-40" in cap


# --- A/V sync (preview_06 measured 2026-12-10: P2 phrase 0.10 s before its event; rendered video
# 0.166 s shorter than the plan after 27 independently rounded pieces) -------------------------


def test_anchor_mark_leads_the_phrase() -> None:
    import assemble

    words = [
        {"w": w, "t": 1.0 + i * 0.4} for i, w in enumerate("the checker refuses it now".split())
    ]
    n = assemble.find_anchor(words, "refuses it")
    assert assemble.anchor_time(words, "refuses it") == pytest.approx(n - assemble.ANCHOR_LEAD)
    assert 0.15 <= assemble.ANCHOR_LEAD <= 0.3  # event painted ~0.1 s after its mark
    assert assemble.anchor_time([{"w": "go", "t": 0.1}], "go") == 0.0  # never negative
    assert assemble.HIGHLIGHT_DELAY < assemble.ANCHOR_LEAD  # a box shows before its phrase


def test_piece_frames_do_not_drift() -> None:
    import assemble

    lens = [1.23, 0.5, 13.28, 4.2, 0.49, 4.5, 0.79, 0.99, 7.0, 1.29, 0.5] * 3
    frames = assemble.piece_frames(lens, fps=30)
    acc_plan, acc_frames = 0.0, 0
    for planned, n in zip(lens, frames, strict=True):
        acc_plan += planned
        acc_frames += n
        assert abs(acc_frames / 30 - acc_plan) <= 0.5 / 30 + 1e-9  # within half a frame, always
    assert all(n >= 1 for n in frames)


def test_every_piece_is_padded_then_cut_to_its_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # preview_06: two hold pieces came out 3 and 1 frames short (tpad + fps rounding), so the
    # video ran 0.133 s ahead of the narration. Every piece now gets a clone pad and an exact cut.
    import assemble

    calls: list[list[str]] = []
    monkeypatch.setattr(assemble, "run_ff", lambda argv, work: calls.append(argv))
    for p in (tl.Piece("a_p2", 14.68, 14.68, 1, "wait", hold=13.28),
              tl.Piece("a_p2", 2.0, 6.0, 2, "wait")):  # fmt: skip
        calls.clear()
        assemble.render_piece(p, tmp_path / "x.mp4", tmp_path, [], None, n_frames=398)
        argv = calls[0]
        graph = argv[argv.index("-vf") + 1]
        assert "tpad=stop_mode=clone:stop_duration=1" in graph.split(",")[-1] or graph.endswith(
            "tpad=stop_mode=clone:stop_duration=1"
        )
        assert argv[argv.index("-frames:v") + 1] == "398"


def test_timeline_anchor_at_slice_end_is_not_followed_by_the_hold() -> None:
    # preview_06: "so no pull request was opened" (anchor i5_open_pr_zero, src 5.08) - the slice
    # ended with the protect piece, the 7 s pad went after it, and the mark showed 7 s early.
    segs = [
        tl.Seg("c", 0.0, 3.29, "footage"),
        tl.Seg("c", 3.29, 4.58, "footage"),
        tl.Seg("c", 4.58, 5.08, "protect"),
        tl.Seg("c", 5.08, 9.0, "wait"),
    ]
    plan = tl.plan_section(segs, [(1, 3.29, 10.0), (2, 5.08, 20.0)], 25.0)
    assert plan.out_time("c", 3.29) == pytest.approx(10.0, abs=0.05)
    assert plan.out_time("c", 5.08) == pytest.approx(20.0, abs=0.05)


def test_ocr_box_waits_until_the_text_stops_moving() -> None:
    # preview_06: the I5 output was still scrolling when the box was drawn (+0.15 s), so the box,
    # located on a frame at +0.7 s, sat one row off (on the "surface" line, not the payload).
    import assemble

    row1, row2 = (239, 267, 328, 23), (239, 295, 328, 23)
    probes = [(0.15, None), (0.3, row1), (0.5, row2), (0.8, row2), (1.2, row2), (1.6, row2)]
    assert assemble.stable_box(probes) == (0.5, row2)
    still = [(0.15, row2), (0.3, row2), (0.5, row2), (0.8, row2), (1.2, row2), (1.6, row2)]
    assert assemble.stable_box(still) == (0.15, row2)  # static output: box at once
    assert assemble.stable_box([(0.15, None), (0.3, None)]) is None
    moving = [(0.15, row1), (0.8, row2)]
    assert assemble.stable_box(moving) == (0.8, row2)  # never settles: the last place it was seen


# --- phase B crash 2026-12-10 18:02:09: SetWindowPos failed (error 1400) and killed the live run --


def test_tg_window_passes_pointer_sized_handles() -> None:
    # Without argtypes ctypes passed HWND_TOPMOST (-1) as a 32-bit int: ERROR_INVALID_WINDOW_HANDLE.
    from ctypes import wintypes

    import tg_window

    assert tg_window._user32.SetWindowPos.argtypes[:2] == [wintypes.HWND, wintypes.HWND]
    assert tg_window._user32.ShowWindow.argtypes[0] is wintypes.HWND


def test_telegram_on_camera_failure_is_only_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    import phase_b

    logged: list[str] = []
    facts: list[dict] = []
    monkeypatch.setattr(phase_b, "log", logged.append)
    monkeypatch.setattr(phase_b, "update_facts", lambda **kv: facts.append(kv))
    monkeypatch.setattr(phase_b.time, "sleep", lambda s: None)
    monkeypatch.setattr(phase_b.hostdb, "telegram_ids", lambda run_id: [7])
    monkeypatch.setattr(phase_b.tg_window, "find", lambda: 18285516)

    def boom(hwnd: int, seconds: float) -> None:
        raise OSError("SetWindowPos failed for window 18285516")

    monkeypatch.setattr(phase_b.tg_window, "show_on_top", boom)

    class Rec:
        def mark(self, *a: object, **kw: object) -> None:
            pass

    phase_b.telegram_on_camera("demo-black-17-FULL-20261211T015722Z", 1, Rec())  # must not raise
    assert any("WARNING" in m and "Telegram" in m for m in logged)
    assert facts and "skipped" in str(facts[-1].get("telegram_desktop1"))


def test_main_guard_records_any_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    import common

    facts: list[dict] = []
    monkeypatch.setattr(common, "update_facts", lambda **kv: facts.append(kv))
    monkeypatch.setattr(common, "log", lambda msg: None)

    def crash() -> None:
        raise OSError("SetWindowPos failed for window 18285516")

    with pytest.raises(OSError):
        common.main_guard(crash)
    assert facts and facts[-1]["aborted"] == "OSError: SetWindowPos failed for window 18285516"


def test_phase_b_clears_a_stale_abort_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import phase_b

    calls: list[dict] = []
    monkeypatch.setattr(phase_b, "update_facts", lambda **kv: calls.append(kv))

    def stop() -> None:
        raise Abort("stop here")

    monkeypatch.setattr(phase_b, "check_i5", stop)
    with pytest.raises(Abort):
        phase_b.run()
    assert calls and calls[0] == {"phase_b": "running", "aborted": None}


def test_phase_a_complete_lists_what_is_missing(tmp_path: Path) -> None:
    import phase_a

    clips, slides = tmp_path / "clips", tmp_path / "slides"
    clips.mkdir()
    slides.mkdir()
    for c in phase_a.PHASE_A_CLIPS:
        (clips / f"{c}.mkv").write_bytes(b"x")
        (clips / f"{c}.marks.json").write_text("{}", encoding="utf-8")
    (slides / "p01.png").write_bytes(b"x")
    assert phase_a.phase_a_missing(clips, slides, {"phase_a": "done"}) == []
    (clips / "a_i5.mkv").unlink()
    assert phase_a.phase_a_missing(clips, slides, {"phase_a": "done"}) == ["clips/a_i5.mkv"]
    assert "facts.phase_a != done" in phase_a.phase_a_missing(
        clips, slides, {"phase_a": "running (real)"}
    )


# --- phase B 2026-12-10 18:27-18:30: early click in the tour, raw JSON on screen, no audible cue,
# Ctrl+C left demo-a, the resume and the follower running ---------------------------------------


def test_cut_marks_remove_a_span_from_the_footage(monkeypatch: pytest.MonkeyPatch) -> None:
    import assemble

    marks = {
        "clip": "b_reject",
        "duration": 60.0,
        "marks": [
            {"label": "cmd_start", "t": 1.0},
            {"label": "reject_prompt", "t": 9.0},
            {"label": "reject_cut_start", "t": 10.5, "cut": "start"},
            {"label": "reject_cut_end", "t": 40.0, "cut": "end"},
            {"label": "run_resume_reject", "t": 45.0},
        ],
    }
    assert tl.cut_ranges(marks["marks"]) == [(10.5, 40.0)]
    monkeypatch.setattr(assemble, "load_marks", lambda clip: marks)
    segs = assemble.build_segments(
        {"clips": [{"clip": "b_reject", "from": "cmd_start", "to": "end_of_clip"}]}
    )
    assert all(not (s.t0 < 39.9 and s.t1 > 10.6) for s in segs)  # nothing inside the cut
    assert segs[0].t0 == 1.0 and segs[-1].t1 == 60.0
    # The cut starts CUT_LEAD early: the banner is painted a few frames after its mark (final.mp4
    # 2026-12-10 kept 12 banner frames), so no banner frame survives.
    lead = assemble.CUT_LEAD
    assert 0.3 <= lead <= 1.0
    assert any(abs(s.t1 - (10.5 - lead)) < 1e-6 for s in segs) and any(
        abs(s.t0 - 40.0) < 1e-6 for s in segs
    )


def test_cue_is_a_wav_alarm_and_a_banner() -> None:
    import browser

    assert browser.ALARM_WAV.name == "Alarm01.wav" and browser.ALARM_WAV.exists()
    assert "YOUR TURN: Reject with a note" in browser.banner_js("reject")
    assert "YOUR TURN: Approve" in browser.banner_js("approve")
    src = (ROOT / "scripts" / "demo" / "video" / "browser.py").read_text(encoding="utf-8")
    assert "winsound.Beep" not in src  # the console beep was inaudible


def test_tour_blocks_clicks_and_opens_sections_by_script() -> None:
    src = (ROOT / "scripts" / "demo" / "video" / "browser.py").read_text(encoding="utf-8")
    tour = src[src.index("    def tour_run_page") : src.index("    def wait_human")]
    assert "pointerEvents = 'none'" in tour and "finally:" in tour
    assert ".click()" not in tour  # a script click would be blocked too; sections open via JS


def test_wait_human_cuts_banner_and_returns_to_the_run_page() -> None:
    src = (ROOT / "scripts" / "demo" / "video" / "browser.py").read_text(encoding="utf-8")
    wh = src[src.index("    def wait_human") : src.index("    # --- Gitea")]
    i_prompt, i_cut = wh.index('rec.mark(f"{decision}_prompt")'), wh.index('cut="start"')
    i_back, i_end = wh.index("self.goto(self.run_url(run_id))", i_cut), wh.index('cut="end"')
    assert i_prompt < i_cut < i_back < i_end  # prompt clean, banner cut, run page back, cut ends


def test_main_guard_records_ctrl_c(monkeypatch: pytest.MonkeyPatch) -> None:
    import common

    facts: list[dict] = []
    monkeypatch.setattr(common, "update_facts", lambda **kv: facts.append(kv))
    monkeypatch.setattr(common, "log", lambda msg: None)

    def interrupted() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        common.main_guard(interrupted)
    assert facts[-1]["aborted"] == "interrupted (Ctrl+C)"


def test_phase_b_cleans_up_after_any_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    import phase_b

    cleaned: list[str] = []
    monkeypatch.setattr(phase_b, "cleanup_after_abort", lambda: cleaned.append("yes"))
    for exc in (
        KeyboardInterrupt(),
        Abort("x"),
        RuntimeError("BrowserContext.close: Connection closed"),
    ):

        def boom(exc: BaseException = exc) -> None:
            raise exc

        monkeypatch.setattr(phase_b, "run", boom)
        cleaned.clear()
        with pytest.raises(type(exc)):  # re-raised unchanged after the cleanup
            phase_b.run_with_cleanup()
        assert cleaned == ["yes"]


# --- assembly abort 2026-12-10 19:04:52: "mark b_reject@30.1s is outside this section's clip
# ranges" - run_resume_reject arrived while the browser was in front, inside the reject cut ------

B_REJECT_MARKS = [  # real marks of run demo-black-17-FULL-20261211T025243Z
    {"label": "cmd_start", "t": 2.404},
    {"label": "resume_waiting", "t": 15.169},
    {"label": "reject_prompt", "t": 17.326},
    {"label": "reject_cut_start", "t": 18.841, "cut": "start"},
    {"label": "reject_landed", "t": 28.935},
    {"label": "reject_cut_end", "t": 30.998, "cut": "end"},
    {"label": "back_to_terminal", "t": 34.638},
    {"label": "run_resume_reject", "t": 30.076},
    {"label": "verify_after_reject", "t": 96.326},
    {"label": "interrupt2", "t": 96.326},
    {"label": "end", "t": 122.482},
]


def test_mark_hidden_behind_the_browser_moves_to_back_to_terminal() -> None:
    # back_to_terminal (34.638) is stamped ~0.8 s after the terminal is back on screen (measured)
    assert tl.visible_time(B_REJECT_MARKS, 30.076) == pytest.approx(33.838)  # run_resume_reject
    assert tl.visible_time(B_REJECT_MARKS, 17.326) == 17.326  # reject_prompt: before the cut
    assert tl.visible_time(B_REJECT_MARKS, 96.326) == 96.326  # after: unchanged
    no_back = [m for m in B_REJECT_MARKS if m["label"] != "back_to_terminal"]
    assert tl.visible_time(no_back, 30.076) == 30.998  # else the end of the cut


def test_section_03_plans_with_the_real_b_reject_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    import assemble

    marks = {"clip": "b_reject", "duration": 122.56, "marks": B_REJECT_MARKS}
    monkeypatch.setattr(assemble, "load_marks", lambda clip: marks)
    segs = assemble.build_segments(
        {"clips": [{"clip": "b_reject", "from": "cmd_start", "to": "end"}]}
    )
    t = assemble.anchor_mark_time("b_reject", "run_resume_reject")
    i = assemble.seg_index(segs, "b_reject", t)  # aborted before the fix
    assert segs[i].t0 <= 33.838 <= segs[i].t1


# --- QA of final.mp4 2026-12-10: a WhatsApp incoming-call pop-up (with a phone number) was on
# screen in b_run 231.07-234.27 s; it is masked, never shown ---------------------------------


def test_mask_covers_its_span_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import assemble

    masks = [{"clip": "b_run", "t0": 230.6, "t1": 234.8, "box": [40, 35, 470, 475]}]
    calls: list[list[str]] = []
    monkeypatch.setattr(assemble, "run_ff", lambda argv, work: calls.append(argv))
    inside = tl.Piece("b_run", 229.0, 237.0, 2, "wait")  # overlaps the pop-up
    assemble.render_piece(inside, tmp_path / "a.mp4", tmp_path, [], None, n_frames=120, masks=masks)
    graph = calls[-1][calls[-1].index("-vf") + 1]
    assert "drawbox=x=40:y=35:w=470:h=475:color=0x0c0c0c:t=fill" in graph
    i_mask, i_scale = graph.index("t=fill"), graph.index("scale=1920:1080")
    assert i_scale < i_mask  # drawn on the frame itself, under captions and highlight boxes
    outside = tl.Piece("b_run", 240.0, 245.0, 2, "wait")
    assemble.render_piece(outside, tmp_path / "b.mp4", tmp_path, [], None, n_frames=75, masks=masks)
    assert "t=fill" not in calls[-1][calls[-1].index("-vf") + 1]
    held = tl.Piece("b_run", 232.0, 232.0, 1, "wait", hold=3.0)  # a frozen frame of the pop-up
    assemble.render_piece(held, tmp_path / "c.mp4", tmp_path, [], None, n_frames=90, masks=masks)
    assert "t=fill" in calls[-1][calls[-1].index("-vf") + 1]


def test_sections_mask_the_whatsapp_popup() -> None:
    import json

    spec = json.loads(SECTIONS.read_text(encoding="utf-8"))
    m = [x for x in spec["_masks"] if x["clip"] == "b_run"]
    assert m and m[0]["t0"] <= 231.067 and m[0]["t1"] >= 234.267  # measured span
    x, y, w, h = m[0]["box"]
    assert x <= 55 and y <= 50 and x + w >= 492 and y + h >= 493  # measured pop-up extent


def test_anchor_offset_from_its_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Telegram window comes up 14.3 s after telegram_desktop1 is stamped (the mark is set before
    # waiting for the message; measured 245.2 s vs 230.9 s in b_run), so a phrase about the window
    # anchors to mark + offset.
    import assemble

    marks = {"clip": "b_run", "duration": 253.2,
             "marks": [{"label": "telegram_desktop1", "t": 230.9, "protect": True}]}  # fmt: skip
    monkeypatch.setattr(assemble, "load_marks", lambda clip: marks)
    a = {"phrase": "x", "mark": "b_run:telegram_desktop1", "offset": 14.3}
    assert assemble.anchor_source_time(a) == pytest.approx(245.2)
    assert assemble.anchor_source_time({"phrase": "x", "mark": "b_run:telegram_desktop1"}) == 230.9


def test_protect_span_plays_the_telegram_window_at_1x(monkeypatch: pytest.MonkeyPatch) -> None:
    # final.mp4 polish: the Telegram window (b_run 245.0-249.0 s) had no mark of its own, so it fell
    # in a wait span and played at 4x (about 1 s). A "_protect" span keeps it at 1x.
    import assemble

    marks = {"clip": "b_run", "duration": 253.2,
             "marks": [{"label": "interrupt1", "t": 230.7}, {"label": "telegram_desktop1", "t": 230.9, "protect": True},
                       {"label": "end", "t": 253.0}]}  # fmt: skip
    monkeypatch.setattr(assemble, "load_marks", lambda clip: marks)
    monkeypatch.setattr(assemble, "PROTECT_SPANS", [{"clip": "b_run", "t0": 245.0, "t1": 249.0}])
    segs = assemble.build_segments(
        {"clips": [{"clip": "b_run", "from": "interrupt1", "to": "end"}]}
    )
    covered = [
        s for s in segs if s.kind == "protect" and s.t0 <= 245.0 + 1e-6 and s.t1 >= 249.0 - 1e-6
    ]
    assert covered, [(s.t0, s.t1, s.kind) for s in segs]


def test_sections_protect_the_telegram_window() -> None:
    import json

    spec = json.loads(SECTIONS.read_text(encoding="utf-8"))
    p = [x for x in spec["_protect"] if x["clip"] == "b_run"]
    assert p and p[0]["t0"] <= 245.0 and p[0]["t1"] >= 249.0


# --- final.mp4 review 2026-12-10: section 07 opened on ~10 s of near-black terminal (a_results
# before its command line appears, held to fit the narration). A "_stills" entry shows a slide
# over that clip span instead; frames are only drawn over, so timing and length never change. ---


def test_still_replaces_its_clip_span_without_changing_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import assemble

    stills = [{"clip": "a_results", "t0": 0.0, "t1": 3.6, "slide": 11}]
    monkeypatch.setattr(assemble, "STILLS", stills)
    calls: list[list[str]] = []
    monkeypatch.setattr(assemble, "run_ff", lambda argv, work: calls.append(argv))
    cap = "R7 · evals/report_tables.py"
    held = tl.Piece("a_results", 3.087, 3.087, 1, "wait", hold=9.0)  # the dark frame, held
    assemble.render_piece(held, tmp_path / "a.mp4", tmp_path, [], cap, n_frames=270)
    argv = calls[-1]
    assert str(Path("slides") / "p11.png") in " ".join(argv)
    graph = argv[argv.index("-filter_complex") + 1]
    assert "overlay=0:0" in graph and "gte(t,0.000)*lt(t,9.000)" in graph
    assert graph.index("overlay=0:0") > graph.index("drawtext")  # the slide covers the caption too
    assert argv[argv.index("-frames:v") + 1] == "270"  # same frame count: length unchanged
    part = tl.Piece("a_results", 3.0, 4.5, 1, "footage")  # 1.5 s at 1x; slide until 3.6 s
    assemble.render_piece(part, tmp_path / "b.mp4", tmp_path, [], None, n_frames=45)
    assert "gte(t,0.000)*lt(t,0.600)" in calls[-1][calls[-1].index("-filter_complex") + 1]
    after = tl.Piece("a_results", 3.6, 10.0, 1, "footage")
    assemble.render_piece(after, tmp_path / "c.mp4", tmp_path, [], None, n_frames=192)
    assert "p11.png" not in " ".join(calls[-1]) and "-vf" in calls[-1]


def test_sections_still_covers_the_dark_start_of_a_results() -> None:
    import json

    spec = json.loads(SECTIONS.read_text(encoding="utf-8"))
    s = [x for x in spec["_stills"] if x["clip"] == "a_results"]
    # measured: a_results shows only an empty terminal until its text appears at 4.033 s (bright-pixel
    # count 0 before, 337 then). A max-brightness probe said 3.600 s: that was the cursor blinking on.
    assert s and s[0]["slide"] == 11 and s[0]["t0"] <= 0.0 and s[0]["t1"] == pytest.approx(4.033)
