"""Real Windows Terminal windows for the demo video, and watchers on their tee'd logs.

    t = open_term("b_run", 'openshell sandbox list', "wsl")
    t.wait_for(r"demo-a", 60, rec, "listed")

Each pane runs scripts/demo/video/term_run.ps1 in the `cifixer-demo` WT profile (18 pt), which
prints the runbook command, runs it for real and tees the output to data/demo/video/logs/<shot>.log.
Nothing here replays output. Hidden setup (the $RunId / RUN_ID line) never reaches the screen."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from common import LOGS, MAIN_WSL, OUT, ROOT, Abort, assert_no_secret, log

if TYPE_CHECKING:
    from rec import Recorder

Kind = Literal["ps", "wsl"]
HERE = Path(__file__).resolve().parent
TERM_RUN = HERE / "term_run.ps1"
SCRIPTS = OUT / "sh"
DONE = re.compile(r"^__CMD_DONE__ exit=(-?\d+)")
PS_HIDDEN = "$RunId = if (Test-Path data\\demo\\run_id.txt) { (Get-Content data\\demo\\run_id.txt -TotalCount 1).Trim() } else { '' }\n"


def wsl_path(p: Path) -> str:
    s = str(p.resolve())
    return f"/mnt/{s[0].lower()}{s[2:].replace(chr(92), '/')}"


def wt_settings_path() -> Path:
    return (
        Path(os.environ["LOCALAPPDATA"]) / "Packages" / "Microsoft.WindowsTerminal_8wekyb3d8bbwe"
        / "LocalState" / "settings.json"
    )  # fmt: skip


def install_profile() -> None:
    """Make sure WT's settings.json has the 18 pt `cifixer-demo` profile (wt_profile.json).

    WT reloads settings.json live but reads fragments only at startup, and the running executor
    window lives in WT, so the profile goes into settings.json (backup: settings.json.bak-cifixer-demo)."""
    sp = wt_settings_path()
    prof = json.loads((HERE / "wt_profile.json").read_text(encoding="utf-8"))["profiles"][0]
    data = json.loads(sp.read_text(encoding="utf-8"))
    lst = data["profiles"]["list"]
    if any(x.get("guid") == prof["guid"] for x in lst):
        return
    backup = sp.with_name("settings.json.bak-cifixer-demo")
    if not backup.exists():
        backup.write_bytes(sp.read_bytes())
    lst.append(prof)
    sp.write_text(json.dumps(data, indent=4), encoding="utf-8")
    time.sleep(2.0)  # WT picks the change up on its file watcher


def read_log(path: Path, tries: int = 25, wait_s: float = 0.02) -> str:
    """A pane log's text; "" if it does not exist yet. Retries while the file is locked (a writer
    holding it), since a Windows PermissionError here once killed the tail thread mid-shot."""
    for i in range(tries):
        try:
            return path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait_s)
    return ""


@dataclass
class Pane:
    shot: str
    cmd: str
    kind: Kind
    display: str | None = None
    log: Path = field(init=False)
    arrivals: list[tuple[float, str]] = field(init=False, default_factory=list)

    def start_tail(self) -> None:
        """Record when each log line arrives (time.monotonic()), so marks carry the moment the
        line appeared on screen rather than the moment a watcher looked."""

        def run() -> None:
            seen = 0
            while True:
                try:
                    text = read_log(self.log)
                except PermissionError:  # still locked after the retries: try the next poll
                    time.sleep(0.1)
                    continue
                lines = text.splitlines()
                complete = len(lines) if text.endswith(("\n", "\r")) else max(0, len(lines) - 1)
                now = time.monotonic()
                for ln in lines[seen:complete]:
                    self.arrivals.append((now, ln))
                seen = max(seen, complete)
                if any(DONE.match(ln) for _, ln in self.arrivals[-3:]):
                    return
                time.sleep(0.1)

        threading.Thread(target=run, daemon=True).start()

    def __post_init__(self) -> None:
        self.display = self.display if self.display is not None else self.cmd
        assert_no_secret(self.display, f"{self.shot} display")
        assert_no_secret(self.cmd, f"{self.shot} command")
        self.log = LOGS / f"{self.shot}.log"


def _write_scripts(p: Pane) -> list[str]:
    SCRIPTS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    p.log.write_text("", encoding="utf-8")
    disp = SCRIPTS / f"{p.shot}.display.txt"
    disp.write_text(p.display or "", encoding="utf-8")
    if p.kind == "wsl":
        sh = SCRIPTS / f"{p.shot}.sh"
        body = (
            f'cd "{MAIN_WSL}" || exit 1\n'
            'RUN_ID="$(head -1 data/demo/run_id.txt 2>/dev/null | tr -d "\\r")"\n'
            f"{{\n{p.cmd}\n}} 2>&1 | tee -a '{wsl_path(p.log)}'\n"
            f"echo \"__CMD_DONE__ exit=${{PIPESTATUS[0]}}\" >> '{wsl_path(p.log)}'\n"
        )
        sh.write_bytes(body.encode("utf-8"))  # LF endings for bash
        script, hidden = wsl_path(sh), ""
    else:
        ps1 = SCRIPTS / f"{p.shot}.ps1"
        ps1.write_text(p.cmd, encoding="utf-8-sig")
        hid = SCRIPTS / f"{p.shot}.hidden.ps1"
        hid.write_text(PS_HIDDEN, encoding="utf-8-sig")
        script, hidden = str(ps1), str(hid)
    args = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass",
        "-File", str(TERM_RUN), "-Kind", p.kind, "-Script", script,
        "-DisplayFile", str(disp), "-Log", str(p.log),
    ]  # fmt: skip
    if hidden:
        args += ["-Hidden", hidden]
    return args


class Term:
    def __init__(self, title: str, panes: list[Pane], wname: str) -> None:
        self.title = title
        self.wname = wname  # unique WT window name (wt -w <name>), used to add panes
        self.panes = {p.shot: p for p in panes}

    def log_text(self, shot: str | None = None) -> str:
        p = self.panes[shot] if shot else next(iter(self.panes.values()))
        return read_log(p.log)

    def lines(self, shot: str | None = None) -> list[str]:
        return [ln for ln in self.log_text(shot).splitlines() if not DONE.match(ln)]

    def done(self, shot: str | None = None) -> int | None:
        for ln in self.log_text(shot).splitlines():
            m = DONE.match(ln)
            if m:
                return int(m.group(1))
        return None

    def wait_for(
        self, pattern: str, timeout_s: float, rec: Recorder | None = None, label: str = "",
        shot: str | None = None, start_line: int = 0, **mark_extra: object,
    ) -> str:  # fmt: skip
        return wait_for_log(
            self.panes[shot] if shot else next(iter(self.panes.values())), pattern, timeout_s,
            rec, label, start_line, **mark_extra,
        )  # fmt: skip

    def wait_done(self, timeout_s: float, shot: str | None = None) -> int:
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            code = self.done(shot)
            if code is not None:
                return code
            time.sleep(0.3)
        raise Abort(f"{self.title}/{shot or 'pane'}: command did not finish in {timeout_s:.0f}s")

    def add_pane(self, pane: Pane) -> None:
        """Split a new pane into this (named) window, to the right of the focused pane."""
        argv = ["wt.exe", "-w", self.wname, "split-pane", "-V", "-p", "cifixer-demo",
                "--title", f"demo:{self.title}", "--suppressApplicationTitle", *_write_scripts(pane)]  # fmt: skip
        subprocess.Popen(argv, cwd=ROOT)
        pane.start_tail()
        self.panes[pane.shot] = pane
        log(f"term {self.title}: added pane {pane.shot}")
        time.sleep(1.5)

    def focus(self) -> None:
        focus_window(f"demo:{self.title}")

    def close(self) -> None:
        close_window(f"demo:{self.title}")


def wait_for_log(
    pane: Pane, pattern: str, timeout_s: float, rec: Recorder | None = None, label: str = "",
    start_line: int = 0, **mark_extra: object,
) -> str:  # fmt: skip
    """Wait until a log line (from start_line on) matches; mark it at its arrival time; return it.
    Raises Abort on timeout or if the command finished without the line."""
    rx = re.compile(pattern)
    end = time.monotonic() + timeout_s
    while True:
        if pane.arrivals:
            items = list(pane.arrivals)
        else:  # no tail thread (tests): read the file, arrival = now
            items = [(time.monotonic(), ln) for ln in read_log(pane.log).splitlines()]
        for at, ln in items[start_line:]:
            if not DONE.match(ln) and rx.search(ln):
                if rec is not None and label:
                    rec.mark(label, at=at, line=ln.strip()[:200], **mark_extra)
                return ln
        if any(DONE.match(ln) for _, ln in items):
            raise Abort(f"{pane.shot}: command finished without a line matching {pattern!r}")
        if time.monotonic() > end:
            raise Abort(f"{pane.shot}: no line matching {pattern!r} within {timeout_s:.0f}s")
        time.sleep(0.2)


def open_term(shot: str, cmd: str, kind: Kind, display: str | None = None) -> Term:
    return open_window(shot, [Pane(shot, cmd, kind, display)])


def window_argv(
    wname: str, title: str, pane_args: list[list[str]], *, vertical: bool = True
) -> list[str]:
    """wt.exe argv: a new fullscreen window (the clip QC found the tab bar and title bar in every
    terminal shot when maximized), one pane per entry of pane_args."""
    common = ["-p", "cifixer-demo", "--title", f"demo:{title}", "--suppressApplicationTitle"]
    argv = ["wt.exe", "-w", wname, "--fullscreen", "new-tab", *common, *pane_args[0]]
    for args in pane_args[1:]:
        argv += [";", "split-pane", "-V" if vertical else "-H", *common, *args]
    return argv


def open_window(title: str, panes: list[Pane], *, vertical: bool = True) -> Term:
    """One fullscreen WT window (no tab bar or title bar); the first pane fills it, later panes
    split it (left/right)."""
    if not panes:
        raise Abort("open_window: no panes")
    install_profile()
    if find_windows(f"demo:{title}"):
        raise Abort(
            f"a window titled demo:{title} is already open (left over from an earlier run); close it first"
        )
    wname = f"demo_{title}_{int(time.time() * 1000)}"  # unique: a reused name adds a tab instead
    argv = window_argv(wname, title, [_write_scripts(p) for p in panes], vertical=vertical)
    subprocess.Popen(argv, cwd=ROOT)
    for p in panes:
        p.start_tail()
    log(f"term open {title}: {[p.shot for p in panes]}")
    hwnd = _wait_window(f"demo:{title}", 20)
    time.sleep(1.5)  # WT sizes the new (fullscreen) window after it appears
    _foreground(hwnd)
    time.sleep(0.8)
    return Term(title, panes, wname)


# --- window handling (user32 via ctypes) ---------------------------------------------------

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def find_windows(title_part: str) -> list[int]:
    found: list[int] = []

    def cb(hwnd: int, _: int) -> bool:
        if _user32.IsWindowVisible(hwnd):
            n = _user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            if title_part in buf.value:
                found.append(hwnd)
        return True

    _user32.EnumWindows(_EnumProc(cb), 0)
    return found


def _wait_window(title_part: str, timeout_s: float) -> int:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        hits = find_windows(title_part)
        if hits:
            return hits[0]
        time.sleep(0.2)
    raise Abort(f"window {title_part!r} did not appear in {timeout_s:.0f}s")


def _foreground(hwnd: int) -> None:
    # A background process may not take the foreground; a synthetic Alt press lifts that lock.
    _user32.keybd_event(0x12, 0, 0, 0)
    _user32.keybd_event(0x12, 0, 2, 0)
    if _user32.IsIconic(hwnd):  # restore only a minimized window (fullscreen stays fullscreen)
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    _user32.SetForegroundWindow(hwnd)
    _user32.BringWindowToTop(hwnd)


def focus_window(title_part: str) -> None:
    hits = find_windows(title_part)
    if not hits:
        raise Abort(f"no window titled {title_part!r} to focus")
    _foreground(hits[0])
    time.sleep(0.6)


def close_window(title_part: str) -> None:
    for hwnd in find_windows(title_part):
        _user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
