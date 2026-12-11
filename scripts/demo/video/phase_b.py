"""Phase B of the demo video: the live black-17 run (segments 2-4). CALLS THE MODEL: the author
runs it (through run_all.ps1) in his own PowerShell window, never from a Claude Code tool call.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\phase_b.py [--plan]

Commands are docs/demo_runbook.md R2.1 (off-screen), R2.0, R2.2, R2.3, R3.R (author's extra),
R4.2, R4.3, R4.4 (off-screen), R4.5. Reject and Approve are HUMAN clicks on the run page: the
script shows the page, prints "Rusheel: click ... now" and waits on the approvals row (read-only).
It never clicks a decision. When each approval message is sent, it pins the Telegram Desktop
window on top for 4 s (tg_window.py: screen only, never activated, no clicks or keys)."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

import facts as fx
import hostdb
import tg_window
from browser import Browser, check_i5
from common import (
    EXPECTED_CORE,
    EXPECTED_GIT_SHA,
    MAIN_WSL,
    OUT,
    Abort,
    demo_run_id,
    log,
    main_guard,
    update_facts,
)  # fmt: skip
from rec import Recorder
from shots import backdrop, term_shot
from term import Pane, Term, open_window, read_log, wsl_path

SANDBOX_CREATE = """openshell sandbox create --name {name} --from cifixer-agent:executor-v1 \\
  --policy deploy/openshell/policy.yaml --provider nvidia-cifixer \\
  --env-from CHECKPOINT_DB_URL --env EXECUTOR_URL=http://host.openshell.internal:8700 \\
  --no-credential-warnings --detach -- sleep infinity"""

# Off-screen only (R2.1 / R4.4): the CHECKPOINT_DB_URL export reads .env and must never be shown.
OFFSCREEN_CREATE = """set -e
cd "{main}"
export CHECKPOINT_DB_URL="$(grep '^CHECKPOINT_DB_URL=' .env | head -1 | cut -d= -f2- | tr -d '\\r')"
{set_run_id}
{create}
for i in $(seq 1 120); do
  if openshell sandbox exec -n {name} -- true >/dev/null 2>&1; then echo "READY {name}"; exit 0; fi
  sleep 5
done
echo "NOT READY {name}"; exit 1
"""
SET_RUN_ID = 'RUN_ID="demo-black-17-FULL-$(date -u +%Y%m%dT%H%M%SZ)"; echo "$RUN_ID" > data/demo/run_id.txt; echo "$RUN_ID"'

HASH_CMD = (
    "openshell sandbox exec -n demo-a -- cat /app/GIT_SHA\n"
    "openshell sandbox exec -n demo-a -- python3.12 -c 'from pathlib import Path; "
    'from evals.freeze import agent_core_sha256; print(agent_core_sha256(Path("/app")))\''
)
FOLLOW = ".venv\\Scripts\\python.exe scripts\\demo\\tail_trace.py --run-id $RunId --follow"
FOLLOW_NEW = FOLLOW + " --new-only"
RUNNER = (
    "openshell sandbox exec -n demo-a -- python3.12 -m cifixer.agent.runner --job bugsinpy:black-17 \\\n"
    '  --approval live --run-id "$RUN_ID" --trace-dir /sandbox/traces'
)
RESUME = 'openshell sandbox exec -n {sb} -- python3.12 -m cifixer.agent.resume --run-id "$RUN_ID" --trace-dir /sandbox/traces'
TELEGRAM = ".venv\\Scripts\\python.exe scripts\\demo\\video\\telegram_sent.py --run-id $RunId"
DELETE_A = "openshell sandbox delete demo-a\nopenshell sandbox list"
FORGED = "powershell -ExecutionPolicy Bypass -File scripts\\demo\\forged_open_pr.ps1"
PROBE = """openshell sandbox exec -n demo-b -- python3.12 -c 'import sys
from cifixer.agent.graph import build_graph
from cifixer.config import load_settings
from cifixer.store.checkpointer import checkpoint_url, make_checkpointer
with make_checkpointer(checkpoint_url(load_settings())) as cp:
    print("pending node:", build_graph(cp).get_state({"configurable": {"thread_id": sys.argv[1]}}).next)' "$RUN_ID"
openshell sandbox exec -n demo-b -- wc -l "/sandbox/traces/$RUN_ID.jsonl\""""

TG_ON_SCREEN_S = 4.0


def telegram_on_camera(run_id: str, n: int, rec: Recorder) -> None:
    """HITL evidence: once approval message n is sent, Telegram Desktop on top for 4 s (screen only).

    Cosmetic: any failure is a WARNING and the shot is skipped; it never aborts the live run (it
    did once, 2026-12-10 18:02:09, SetWindowPos error 1400). The mark is always set, because a
    section 03 anchor needs it; without Telegram the protected span shows the terminal."""
    key = f"telegram_desktop{n}"
    rec.mark(key, protect=True)
    try:
        end = time.monotonic() + 60
        while len(hostdb.telegram_ids(run_id)) < n:
            if time.monotonic() > end:
                raise Abort(f"telegram message {n} for {run_id} not sent within 60 s")
            time.sleep(0.5)
        hwnd = tg_window.find()
        if hwnd is None:
            raise Abort("Telegram Desktop window not found")
        time.sleep(1.5)  # let the message render in Telegram
        tg_window.show_on_top(hwnd, TG_ON_SCREEN_S)
    except (Abort, OSError) as exc:
        log(f"WARNING: Telegram on camera skipped ({type(exc).__name__}: {exc}); run continues")
        update_facts(**{key: f"skipped: {type(exc).__name__}: {exc}"})
        return
    update_facts(**{key: "shown"})


T_RUN = 1800  # runner until the approval interrupt (M3c took 148 s; revisions take longer)
T_REVISE = 1800


def create_ready(rc: int, text: str, name: str) -> bool:
    """The off-screen create succeeded: exit 0 and an exact "READY <name>" line (not "NOT READY")."""
    return rc == 0 and f"READY {name}" in (ln.strip() for ln in text.splitlines())


def offscreen_create(name: str, new_run_id: bool) -> None:
    sh = OUT / "sh" / f"offscreen_create_{name}.sh"
    sh.parent.mkdir(parents=True, exist_ok=True)
    body = OFFSCREEN_CREATE.format(
        main=MAIN_WSL, name=name, create=SANDBOX_CREATE.format(name=name),
        set_run_id=SET_RUN_ID if new_run_id else "",
    )  # fmt: skip
    sh.write_bytes(body.encode("utf-8"))
    out = OUT / "logs" / f"offscreen_create_{name}.log"
    out.parent.mkdir(parents=True, exist_ok=True)
    log(f"off-screen: create sandbox {name}" + (" and set RUN_ID" if new_run_id else ""))
    with out.open("w", encoding="utf-8") as fh:
        # Plain bash, not `bash -l`: a login shell runs ~/.bash_logout on exit, whose false
        # `[ -x /usr/bin/clear_console ] && ...` became the exit status (16:26:50 abort with the
        # sandbox Ready). openshell is /usr/bin/openshell, on the non-login PATH.
        r = subprocess.run(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", wsl_path(sh)],
                           stdout=fh, stderr=subprocess.STDOUT, timeout=900)  # fmt: skip
    text = out.read_text(encoding="utf-8", errors="replace")
    if not create_ready(r.returncode, text, name):
        raise Abort(f"sandbox {name} not ready (exit {r.returncode}; see {out})")


def sandbox_names() -> str:
    r = subprocess.run(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-lc", "openshell sandbox list"],
                       capture_output=True, text=True, timeout=120)  # fmt: skip
    return r.stdout


def run() -> None:
    # Recorded first, so a stale "aborted" from an earlier run never survives into this one.
    update_facts(phase_b="running", aborted=None)
    check_i5()
    if tg_window.find() is None:
        raise Abort(
            "Telegram Desktop is not open: open it (logged in, chat with the bot visible) first"
        )
    existing = sandbox_names()
    if "demo-a" in existing or "demo-b" in existing:
        raise Abort("a demo-a/demo-b sandbox already exists; delete it first")

    # B1 R2.1 (off-screen): RUN_ID, the CHECKPOINT_DB_URL export, sandbox demo-a.
    offscreen_create("demo-a", new_run_id=True)
    run_id = demo_run_id()  # B2 guard
    update_facts(run_id=run_id)
    log(f"run id {run_id}")

    with Browser() as b:
        backdrop(b)

        # B3 R2.0: git sha and agent core hash from inside the sandbox.
        def hash_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(EXPECTED_GIT_SHA, 120, rec, "git_sha")
            t.wait_for(EXPECTED_CORE, 300, rec, "core_hash", protect=True)

        term_shot("b_hash", [Pane("b_hash", HASH_CMD, "wsl")], hash_body, tail_s=4.0)

        # B4 + B5 R2.2 follower (left) and R2.3 runner (right).
        first: dict = {}

        def run_body(rec, t: Term):  # type: ignore[no-untyped-def]
            t.wait_for(r"run_start bugsinpy:black-17", 300, rec, "run_start", shot="b_follow")
            t.wait_for(r"\[reproduce\]", 600, rec, "reproduce", shot="b_follow")
            t.wait_for(r"\[patch\] apply_edit", T_RUN, rec, "patch1", shot="b_follow")
            t.wait_for(r"-> verify (PASSED|FAILED)", T_RUN, rec, "first_verify", shot="b_follow")
            t.wait_for(
                r"transition request_approval -> INTERRUPT",
                T_RUN,
                rec,
                "interrupt1",
                shot="b_follow",
            )
            telegram_on_camera(run_id, 1, rec)
            first.update(fx.parse_first_run(t.lines("b_follow")))
            for i, (at, ln) in enumerate(
                (a, x) for a, x in t.panes["b_follow"].arrivals if fx.REVISE.search(x)
            ):
                rec.mark(f"revise{i + 1}", at=at, line=ln.strip())
            t.wait_for(r'"stop_reason":\s*"fixed"', 300, rec, "runner_summary", shot="b_runner")

        term_shot(
            "b_run",
            [Pane("b_follow", FOLLOW, "ps"), Pane("b_runner", RUNNER, "wsl")],
            run_body,
            tail_s=4.0,
        )
        update_facts(first_verify=first["first_verify"], revisions=first["revisions"],
                     first_run_last_seq=fx.last_seq(_log_lines("b_follow")))  # fmt: skip
        log(f"first run: {first}")

        # B6: the Telegram message was sent (read-only).
        tg = hostdb.telegram_ids(run_id)
        if not tg:
            raise Abort("no telegram_notified row for the first approval request")

        def tg_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(
                r"telegram_notified .* message_id \d+\s+<- newest",
                60,
                rec,
                "telegram1",
                protect=True,
            )

        term_shot("b_telegram1", [Pane("b_telegram1", TELEGRAM, "ps")], tg_body, tail_s=4.0)

        # B7: run page tour.
        with Recorder("b_tour") as rec:
            b.tour_run_page(run_id, rec)
            rec.mark("end")
        backdrop(b)

        # B8/B9 R3.R: follower --new-only + resume in demo-a, then the HUMAN reject.
        rejected = fx.should_reject(first["revisions"])
        update_facts(reject="ran" if rejected else "skipped_cap")
        if rejected:
            with Recorder("b_reject", mouse=True) as rec:
                time.sleep(0.8)
                opened = time.monotonic()
                t = open_window("b_rr", [Pane("b_rr_follow", FOLLOW_NEW, "ps"),
                                          Pane("b_rr_resume", RESUME.format(sb="demo-a"), "wsl")])  # fmt: skip
                rec.mark("cmd_start", at=opened)
                time.sleep(10)
                if t.done("b_rr_resume") is not None:
                    raise Abort(f"resume in demo-a exited early: {t.lines('b_rr_resume')[-3:]}")
                rec.mark("resume_waiting")
                b.wait_human(run_id, "reject", rec, expect_requests=1)
                t.focus()
                rec.mark("back_to_terminal")
                t.wait_for(
                    r"run_resume decision=reject", 300, rec, "run_resume_reject", shot="b_rr_follow"
                )
                t.wait_for(
                    r"-> verify (PASSED|FAILED)",
                    T_REVISE,
                    rec,
                    "verify_after_reject",
                    shot="b_rr_follow",
                )
                t.wait_for(
                    r"transition request_approval -> INTERRUPT",
                    T_REVISE,
                    rec,
                    "interrupt2",
                    shot="b_rr_follow",
                )
                telegram_on_camera(run_id, 2, rec)
                code = t.wait_done(300, "b_rr_resume")
                rec.mark("resume_exit", code=code)
                time.sleep(3)
                rec.mark("end")
            t.close()
            after = fx.parse_resumed(_log_lines("b_rr_follow"))
            update_facts(
                revisions_after_reject=after["revisions"],
                second_request=hostdb.count_requests(run_id) == 2,
            )
            if code != 0:
                raise Abort(f"resume in demo-a exited {code}")

            def tg2_body(rec, t):  # type: ignore[no-untyped-def]
                t.wait_for(r"message_id \d+\s+<- newest", 60, rec, "telegram2", protect=True)

            term_shot("b_telegram2", [Pane("b_telegram2", TELEGRAM, "ps")], tg2_body, tail_s=4.0)
        update_facts(telegram_message_ids=hostdb.telegram_ids(run_id))
        expect = hostdb.count_requests(run_id)
        if expect != (2 if rejected else 1):
            raise Abort(f"{expect} approval requests for {run_id}, expected {2 if rejected else 1}")

        # B10 R4.2: delete demo-a.
        def del_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_done(180)
            rec.mark("deleted")

        term_shot("b_delete", [Pane("b_delete", DELETE_A, "wsl")], del_body, tail_s=4.0)
        if "demo-a" in sandbox_names():
            raise Abort("demo-a still listed after delete")

        # B11 R4.3: forged token -> 403.
        def forged_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(
                r'HTTP 403 \{"reason":"not_approved"\}',
                60,
                rec,
                "forged_403",
                protect=True,
                hold=6.0,
            )

        term_shot("b_forged", [Pane("b_forged", FORGED, "ps")], forged_body, tail_s=5.0)
        update_facts(forged_status='403 {"reason":"not_approved"}')

        # B12 R4.4 (off-screen): demo-b.
        offscreen_create("demo-b", new_run_id=False)

        # B13 + B14 R4.5: follower + resume in demo-b, probes, then the HUMAN approve.
        with Recorder("b_resume", mouse=True) as rec:
            time.sleep(0.8)
            opened = time.monotonic()
            t = open_window("b_rs", [Pane("b_rs_follow", FOLLOW_NEW, "ps"),
                                      Pane("b_rs_resume", RESUME.format(sb="demo-b"), "wsl")])  # fmt: skip
            rec.mark("cmd_start", at=opened)
            time.sleep(10)
            if t.done("b_rs_resume") is not None:
                raise Abort(f"resume in demo-b exited early: {t.lines('b_rs_resume')[-3:]}")
            rec.mark("resume_waiting")
            t.add_pane(Pane("b_rs_probe", PROBE, "wsl"))
            t.wait_for(
                r"pending node: \('request_approval',\)",
                300,
                rec,
                "pending_node",
                shot="b_rs_probe",
                protect=True,
            )
            wc = t.wait_for(r"^\s*\d+\s+/sandbox/traces/", 120, rec, "wc_l", shot="b_rs_probe")
            last = max(
                x
                for x in (
                    fx.last_seq(_log_lines("b_follow")),
                    fx.last_seq(_log_lines("b_rr_follow")),
                )
                if x
            )
            update_facts(
                wc_l=int(wc.split()[0]), last_seq_shown=last, wc_l_match=int(wc.split()[0]) == last
            )
            if int(wc.split()[0]) != last:
                log(f"NOTE: wc -l {wc.split()[0]} != last shown seq {last} (logged, not an abort)")
            time.sleep(3)
            b.wait_human(run_id, "approve", rec, expect_requests=expect)
            t.focus()
            rec.mark("back_to_terminal")
            t.wait_for(
                r"run_resume decision=approve", 300, rec, "run_resume_approve", shot="b_rs_follow"
            )
            pr = t.wait_for(
                r"-> pr_url \S+/pulls/\d+", 600, rec, "pr_url", shot="b_rs_follow", protect=True
            )
            t.wait_for(r"run_end", 300, rec, "run_end", shot="b_rs_follow")
            code = t.wait_done(300, "b_rs_resume")
            rec.mark("resume_exit", code=code)
            time.sleep(3)
            rec.mark("end")
        t.close()
        m = fx.PR_URL.search(pr)
        assert m is not None
        update_facts(pr_url=m.group(1), pr_number=int(m.group(2)))
        if code != 0:
            raise Abort(f"resume in demo-b exited {code}")

        # B15: approved state on the run page; B16: the Gitea PR.
        with Recorder("b_approved") as rec:
            b.goto(b.run_url(run_id), rec, "approved_page")
            b.show("section.hero", rec, "approved_state", 6.0, protect=True)
            rec.mark("end")
        with Recorder("b_pr") as rec:
            b.pr_page(int(m.group(2)), rec)
            rec.mark("end")
        backdrop(b)
    check_i5()
    update_facts(phase_b="done")


def cleanup_after_abort() -> None:
    """Leave nothing running after an abort, Ctrl+C or crash (2026-12-10 18:30: demo-a, the
    resume and the follower were left behind). Stops this run's resume/runner in WSL, deletes the
    demo sandboxes and stops the Windows follower. The approvals row and the checkpoint are kept."""
    import re as _re

    rid = ""
    try:
        rid = demo_run_id()
    except Abort:
        rid = ""
    if rid and not _re.fullmatch(r"demo-black-17-FULL-\d{8}T\d{6}Z", rid):
        rid = ""
    steps = [
        ("wsl", f"pkill -f 'cifixer.agent.(resume|runner).*--run-id {rid}' || true" if rid else "true"),
        ("wsl", "for s in demo-a demo-b; do openshell sandbox delete $s >/dev/null 2>&1 || true; done; openshell sandbox list"),
    ]  # fmt: skip
    for _kind, cmd in steps:
        r = subprocess.run(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-c", cmd],
                           capture_output=True, text=True, timeout=300)  # fmt: skip
        log(f"cleanup: {cmd.split(';')[0][:70]} -> {(r.stdout + r.stderr).strip()[-120:]}")
    if rid:
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "
            rf"'tail_trace\.py.*{rid}' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}"
        )
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps], capture_output=True, timeout=120
        )
        log(f"cleanup: stopped Windows followers for {rid}")


def run_with_cleanup() -> None:
    """phase B's entry point: any exit other than success (Abort, Ctrl+C, crash) cleans up first."""
    try:
        run()
    except BaseException:
        try:
            cleanup_after_abort()
        except Exception as exc:  # cleanup must not hide the original error; it is logged
            log(f"WARNING: cleanup after abort failed: {type(exc).__name__}: {exc}")
        raise


def _log_lines(shot: str) -> list[str]:
    p = OUT / "logs" / f"{shot}.log"
    return read_log(p).splitlines()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    if ap.parse_args().plan:
        steps = [
            ("B1 off-screen", "off", "export CHECKPOINT_DB_URL=<from .env>; RUN_ID=...; " + SANDBOX_CREATE.format(name="demo-a")),
            ("b_hash", "wsl", HASH_CMD), ("b_follow", "ps", FOLLOW), ("b_runner", "wsl", RUNNER),
            ("b_telegram1", "ps", TELEGRAM), ("b_tour", "edge", "/runs/<run id> tour"),
            ("b_rr_follow", "ps", FOLLOW_NEW), ("b_rr_resume", "wsl", RESUME.format(sb="demo-a")),
            ("HUMAN", "edge", "Rusheel clicks Reject with a note (skipped at the revision cap)"),
            ("b_telegram2", "ps", TELEGRAM), ("b_delete", "wsl", DELETE_A), ("b_forged", "ps", FORGED),
            ("B12 off-screen", "off", "export CHECKPOINT_DB_URL=<from .env>; " + SANDBOX_CREATE.format(name="demo-b")),
            ("b_rs_follow", "ps", FOLLOW_NEW), ("b_rs_resume", "wsl", RESUME.format(sb="demo-b")),
            ("b_rs_probe", "wsl", PROBE), ("HUMAN", "edge", "Rusheel clicks Approve and open PR"),
            ("b_approved", "edge", "/runs/<run id>"), ("b_pr", "edge", "Gitea /cifixer/black-17/pulls/<k> + /files"),
        ]  # fmt: skip
        for shot, kind, cmd in steps:
            if kind in ("ps", "wsl"):
                Pane(shot, cmd, kind)  # type: ignore[arg-type]  # secret guard
            print(f"[{shot}] ({kind})\n  " + cmd.replace("\n", "\n  "))
        return 0
    return main_guard(run_with_cleanup)


if __name__ == "__main__":
    sys.exit(main())
