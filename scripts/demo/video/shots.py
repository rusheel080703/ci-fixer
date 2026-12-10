"""Small helpers shared by the phase drivers: one recorded terminal shot, a dark backdrop."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from common import log
from rec import Recorder
from term import Pane, Term, open_window

if TYPE_CHECKING:
    from browser import Browser

BACKDROP = "data:text/html,<title>demo-backdrop</title><body style='background:%230c0c0c'></body>"


def backdrop(b: Browser) -> None:
    """A black full-screen page behind every terminal shot, so a recording never starts on the
    run_all console or the desktop."""
    b.goto(BACKDROP)


def term_shot(
    clip: str, panes: list[Pane], body: Callable[[Recorder, Term], None], *,
    tail_s: float = 3.0, mouse: bool = False, close: bool = True,
) -> Term:  # fmt: skip
    """Record `clip`: open the window, mark cmd_start, run body(rec, term) (its waits add marks),
    keep tail_s seconds of the final screen, stop, close the window."""
    term: Term | None = None
    try:
        with Recorder(clip, mouse=mouse) as rec:
            time.sleep(0.8)
            opened = time.monotonic()
            term = open_window(clip, panes)
            rec.mark("cmd_start", at=opened)
            body(rec, term)
            time.sleep(tail_s)
            rec.mark("end")
    finally:  # also on Abort: a window left open would collide with the next run
        if term is not None and close:
            term.close()
            time.sleep(1.0)
    log(f"shot {clip} done")
    return term
