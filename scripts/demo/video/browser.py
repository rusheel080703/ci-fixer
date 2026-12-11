"""Edge (Playwright, kiosk, 1.25 scale) shots for the demo video, and the human-decision waits.

The script never clicks Approve or Reject and never touches Telegram. For each decision it shows
the run page, prints "Rusheel: click ... now" in the run_all window, puts the reject note on the
clipboard, and waits by polling the approvals row read-only (hostdb). Guards run before the prompt
and after the decision: the run id from data/demo/run_id.txt must be a demo-black-17 id, the row
must be pending with the expected number of approval requests, and the two I5 approvals must
still be pending."""

from __future__ import annotations

import json
import subprocess
import time
import winsound
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import hostdb
from common import I5_RUNS, OUT, REJECT_NOTE, Abort, check_run_id, log

if TYPE_CHECKING:
    from rec import Recorder

APPROVAL = "http://127.0.0.1:8701"
GITEA = "http://127.0.0.1:3000"
SCALE = 1.25
AUTO_BOXES = OUT / "highlights.auto.json"

TOUR = (  # (mark, selector to scroll to, accordion summary to open first or None, hold s)
    ("headline", "section.hero h1", None, 4.0),
    ("scoreboard", "#live-stats", None, 4.0),
    ("retry_arc", "#live-pipeline", None, 5.0),
    (
        "sec02",
        "details.acc:has(.acc-title:text-is('What the agent did'))",
        "What the agent did",
        6.0,
    ),
    ("sec03", "details.acc:has(.acc-title:text-is('Safety checks'))", "Safety checks", 6.0),
    ("sec01", "details.acc:has(.acc-title:text-is('What changed'))", "What changed", 6.0),
)


def guard_decision(
    run_id: str, page_url: str, row: hostdb.Approval | None, i5: dict[str, str | None],
    requests: int, expect_requests: int,
) -> None:  # fmt: skip
    """Raise Abort unless it is safe to ask the human for this run's decision."""
    check_run_id(run_id)
    if not page_url.endswith(f"/runs/{quote(run_id, safe='')}"):
        raise Abort(f"page {page_url!r} is not the run page of {run_id}")
    if row is None or row.status != "pending":
        raise Abort(f"approval row for {run_id} is {row.status if row else 'missing'}, not pending")
    bad = {r: s for r, s in i5.items() if s != "pending"}
    if set(i5) != set(I5_RUNS) or bad:
        raise Abort(f"I5 approvals changed: {bad or i5}")
    if requests != expect_requests:
        raise Abort(f"{run_id}: {requests} approval_requested rows, expected {expect_requests}")


def check_i5() -> None:
    st = hostdb.i5_statuses(I5_RUNS)
    if any(s != "pending" for s in st.values()):
        raise Abort(f"I5 approvals changed: {st}")


def _save_box(clip: str, label: str, box: dict[str, float] | None) -> None:
    if box is None:
        return
    data: dict[str, Any] = (
        json.loads(AUTO_BOXES.read_text(encoding="utf-8")) if AUTO_BOXES.exists() else {}
    )
    data.setdefault(clip, {})[label] = [
        round(box[k] * SCALE) for k in ("x", "y", "width", "height")
    ]
    AUTO_BOXES.write_text(json.dumps(data, indent=2), encoding="utf-8")


def set_clipboard(text: str) -> None:
    subprocess.run(["clip.exe"], input=text.encode("utf-16-le"), check=True)


# The cue for the two human clicks (author, 2026-12-10: no beep was heard). A looping Windows
# alarm through the normal audio output, from the moment the banner shows until the decision lands.
ALARM_WAV = Path(r"C:\Windows\Media\Alarm01.wav")


def alarm_start() -> None:
    winsound.PlaySound(
        str(ALARM_WAV), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP
    )


def alarm_stop() -> None:
    winsound.PlaySound(None, winsound.SND_PURGE)


BANNER_TEXT = {"reject": "YOUR TURN: Reject with a note", "approve": "YOUR TURN: Approve"}


def banner_js(decision: str) -> str:
    """A bright fixed banner at the top of the run page; shown only while waiting for the click
    (the clip is cut from banner on to the reloaded run page, so it never reaches the video)."""
    text = BANNER_TEXT[decision]
    return (
        "(() => { const b = document.createElement('div'); b.id = 'cifixer-your-turn';"
        f" b.textContent = {text!r};"
        " b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;"
        "background:#F59E0B;color:#111;font:700 34px Segoe UI,sans-serif;text-align:center;"
        "padding:18px 0;box-shadow:0 4px 18px rgba(0,0,0,.5);pointer-events:none';"
        " document.body.appendChild(b); })()"
    )


def alert(msg: str) -> None:
    log(f">>> {msg}")


class Browser:
    def __enter__(self) -> Browser:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        # A persistent context lets Edge create its own first window, which is what --kiosk
        # applies to (a page opened by new_context() gets a normal window with tabs).
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(OUT / "edge-profile"), channel="msedge", headless=False, no_viewport=True,
            ignore_default_args=["--enable-automation"],  # no "controlled by automated software" bar
            args=["--kiosk", f"--force-device-scale-factor={SCALE}", "--window-position=0,0",
                  "--no-first-run", "--disable-features=Translate", "--hide-crash-restore-bubble"],
        )  # fmt: skip
        self.page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self

    def __exit__(self, *exc: object) -> None:
        self._ctx.close()
        self._pw.stop()

    def front(self) -> None:
        self.page.bring_to_front()
        from term import focus_window

        try:
            focus_window(self.page.title() or "Edge")
        except Abort:
            log("browser: window not found by title; relying on bring_to_front")
        time.sleep(0.5)

    def goto(self, url: str, rec: Recorder | None = None, label: str = "") -> None:
        self.page.goto(url, wait_until="networkidle")
        self.front()
        if rec is not None and label:
            rec.mark(label, url=url)

    def box(self, selector: str) -> dict[str, float] | None:
        return self.page.locator(selector).first.bounding_box()

    def show(
        self, selector: str, rec: Recorder, label: str, hold: float, protect: bool = False
    ) -> None:
        loc = self.page.locator(selector).first
        loc.scroll_into_view_if_needed()
        time.sleep(0.4)
        rec.mark(label, protect=protect)
        _save_box(rec.name, label, loc.bounding_box())
        time.sleep(hold)

    # --- run page -------------------------------------------------------------------------

    def run_url(self, run_id: str) -> str:
        return f"{APPROVAL}/runs/{quote(run_id, safe='')}"

    def tour_run_page(self, run_id: str, rec: Recorder) -> None:
        """Scripted tour; the page ignores clicks meanwhile (an early human click during the tour
        on 2026-12-10 hit the reject controls), and sections are opened by script, not clicks."""
        self.goto(self.run_url(run_id), rec, "run_page")
        self.page.evaluate("document.body.style.pointerEvents = 'none'")
        try:
            for label, sel, summary, hold in TOUR:
                if summary is not None:
                    opened = self.page.evaluate(
                        """t => { const s = [...document.querySelectorAll('details.acc > summary')]
                                     .find(x => x.querySelector('.acc-title')?.textContent.trim() === t);
                                 if (!s) return false; s.parentElement.open = true; return true; }""",
                        summary,
                    )
                    if not opened:
                        raise Abort(f"run page: no section {summary!r}")
                    time.sleep(0.6)
                self.show(sel, rec, label, hold)
            self.page.evaluate("window.scrollTo(0, 0)")
        finally:
            self.page.evaluate("document.body.style.pointerEvents = ''")

    def wait_human(
        self, run_id: str, decision: str, rec: Recorder, expect_requests: int,
        timeout_s: float = 1800,
    ) -> hostdb.Approval:  # fmt: skip
        """Show the run page, ask the human for `decision` (reject|approve), wait for the row."""
        check_run_id(run_id)
        self.goto(self.run_url(run_id))
        guard_decision(
            run_id, self.page.url, hostdb.approval(run_id), hostdb.i5_statuses(I5_RUNS),
            hostdb.count_requests(run_id), expect_requests,
        )  # fmt: skip
        sel = "section.hero" if decision == "approve" else "details.reject"
        _save_box(rec.name, f"{decision}_controls", self.box(sel))
        rec.mark(f"{decision}_prompt")  # the controls, clean, before any cue (narration anchor)
        time.sleep(1.5)
        # From here to the reloaded run page is cut from the video: banner, clicks, typing, and the
        # form's response page (the form answered with raw JSON once, 2026-12-10).
        rec.mark(f"{decision}_cut_start", cut="start")
        self.page.evaluate(banner_js(decision))
        if decision == "reject":
            set_clipboard(REJECT_NOTE)
            alert(
                f'Rusheel: click Reject now ("Reject with a note", paste the note from the clipboard: "{REJECT_NOTE}", then "Send to the agent")'
            )
        else:
            alert('Rusheel: click Approve now ("Approve and open PR" on the run page)')
        alarm_start()
        try:
            end = time.monotonic() + timeout_s
            while time.monotonic() < end:
                row = hostdb.approval(run_id)
                if row is not None and row.status != "pending":
                    rec.mark(f"{decision}_landed", status=row.status, via=row.decided_via)
                    break
                time.sleep(0.5)
            else:
                raise Abort(f"no {decision} decision for {run_id} within {timeout_s:.0f}s")
        finally:
            alarm_stop()
        self.goto(self.run_url(run_id))  # never leave the form's response page on screen
        rec.mark(f"{decision}_cut_end", cut="end")
        check_i5()
        if row.status != decision:  # approvals.status holds the decision: approve | reject
            raise Abort(f"{run_id}: expected {decision}, got {row.status} via {row.decided_via}")
        if decision == "reject":
            got = hostdb.note(run_id)
            if (got or "").strip() != REJECT_NOTE:
                log(f"WARNING: reject note differs from the planned note: {got!r}")
        log(f"decision {row.status} via {row.decided_via}")
        time.sleep(3.0)  # the page shows the decided state on its 3 s poll
        return row

    # --- Gitea ----------------------------------------------------------------------------

    def pr_page(self, pr_number: int, rec: Recorder) -> None:
        url = f"{GITEA}/cifixer/black-17/pulls/{pr_number}"
        self.goto(url, rec, "pr_page")
        if "404" in (self.page.title() or "") or self.page.locator("text=Page Not Found").count():
            raise Abort(f"{url}: 404 (repo not readable without a login)")
        _save_box(rec.name, "pr_title", self.box(".issue-title, h1"))
        rec.mark("pr_page_hold", protect=True)
        time.sleep(6.0)
        self.goto(f"{url}/files", rec, "pr_diff")
        _save_box(rec.name, "pr_diff_box", self.box(".diff-file-box, #diff-file-boxes"))
        rec.mark("pr_diff_hold", protect=True)
        time.sleep(8.0)

    # --- code views -----------------------------------------------------------------------

    def code_view(self, html: Path, rec: Recorder, label: str, hold: float = 7.0) -> None:
        """An excerpt page (codeview.render): title pinned, top of the range first; a range taller
        than the screen is then scrolled smoothly to its end, so every line is shown full size."""
        self.goto(html.resolve().as_uri())
        hl = self.page.locator(".hll")
        if hl.count() == 0:
            raise Abort(f"{html.name}: no highlighted lines")
        self.page.evaluate("window.scrollTo(0, 0)")
        time.sleep(0.5)
        rec.mark(label)
        _save_box(rec.name, f"{label}_first_line", hl.first.bounding_box())
        overflow = self.page.evaluate("document.documentElement.scrollHeight - window.innerHeight")
        if overflow <= 0:
            time.sleep(hold)
            return
        time.sleep(hold * 0.45)
        steps = 60
        for i in range(1, steps + 1):  # about 3 s, linear
            self.page.evaluate("y => window.scrollTo(0, y)", overflow * i / steps)
            time.sleep(3.0 / steps)
        rec.mark(f"{label}_bottom")
        time.sleep(hold * 0.45)

    def c2c_view(self, html: Path, rec: Recorder, label: str, per_row: float = 2.0) -> None:
        """The README Capability-to-Code Map table: rows highlighted one by one, each scrolled
        into view below the pinned title and header."""
        self.goto(html.resolve().as_uri())
        rows = self.page.locator("tbody tr")
        n = rows.count()
        if n == 0:
            raise Abort(f"{html.name}: no table rows")
        self.page.evaluate("window.scrollTo(0, 0)")
        time.sleep(0.5)
        rec.mark(label)
        _save_box(rec.name, f"{label}_first_line", rows.first.bounding_box())
        time.sleep(1.5)
        for i in range(n):
            self.page.evaluate(
                """i => {
                    document.querySelectorAll('tbody tr.on').forEach(r => r.classList.remove('on'));
                    const r = document.getElementById('r' + i);
                    r.classList.add('on');
                    const head = document.querySelector('thead').getBoundingClientRect().bottom;
                    const b = r.getBoundingClientRect();
                    if (b.bottom > window.innerHeight - 12 || b.top < head + 4)
                        window.scrollBy(0, b.top - head - 12);
                }""",
                i,
            )
            rec.mark(f"{label}_row{i + 1}")
            time.sleep(per_row)
