"""Pure timeline maths for assemble.py: split clips into wait / footage / protected spans, fit
them to the narration between anchors, and map source times to output times.

Rules (author's spec): footage at most 2x, waits at most 8x, protected spans (the 403, DENIED,
the P2 refusal, the PR page) at 1x; every sped-up piece keeps at least 1.2 s on screen. Speeds are
quantized to {1, 2, 4, 8} so the corner label always states the real factor ("4x", "8x"; 2x
footage carries no label). When the footage is shorter than its narration the last frame is held;
when it is longer even at the maximum speeds, silence is inserted into the narration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["wait", "footage", "protect"]
WAIT_SPEEDS = (1, 2, 4, 8)
FOOTAGE_SPEEDS = (1, 2)
MIN_PIECE = 1.2
FOOTAGE_BEFORE, FOOTAGE_AFTER = 1.0, 3.0
PROTECT_HOLD = 4.0


@dataclass(frozen=True)
class Seg:
    clip: str
    t0: float
    t1: float
    kind: Kind

    @property
    def length(self) -> float:
        return self.t1 - self.t0


@dataclass(frozen=True)
class Piece:
    """One output piece: clip[t0:t1] at `speed`, or a held frame at t0 for `hold` seconds."""

    clip: str
    t0: float
    t1: float
    speed: int
    kind: Kind
    hold: float = 0.0

    @property
    def out_len(self) -> float:
        if self.hold:
            return self.hold
        return piece_len(self.t1 - self.t0, self.speed)


def piece_len(length: float, speed: int) -> float:
    if speed == 1:
        return length
    return max(length / speed, min(length, MIN_PIECE))


def label(speed: int) -> str | None:
    return f"{speed}x" if speed >= 4 else None


def cut_ranges(marks: list[dict]) -> list[tuple[float, float]]:
    """(start, end) source spans to drop from the video: marks with "cut": "start" paired with
    the next "cut": "end" (the human-decision wait: banner, clicks, the form's response page)."""
    out: list[tuple[float, float]] = []
    start: float | None = None
    for m in sorted(marks, key=lambda m: float(m["t"])):
        if m.get("cut") == "start" and start is None:
            start = float(m["t"])
        elif m.get("cut") == "end" and start is not None:
            out.append((start, float(m["t"])))
            start = None
    return out


# term.focus_window brings the window forward, sleeps 0.6 s, then the mark is stamped; measured on
# final.mp4 (2026-12-10): the terminal is on screen 0.8 s before back_to_terminal.
FOCUS_SETTLE = 0.8


def visible_time(marks: list[dict], t: float) -> float:
    """When source time t can actually be seen. From a cut start until the following
    `back_to_terminal` mark the browser covers the terminal, so a terminal line that arrived then
    (e.g. run_resume_reject, 2026-12-10) first shows at back_to_terminal; without that mark, at the
    cut's end. Other times are unchanged."""
    backs = sorted(float(m["t"]) for m in marks if m["label"] == "back_to_terminal")
    for c0, c1 in cut_ranges(marks):
        back = next((b for b in backs if b >= c1), None)
        # back_to_terminal is stamped after term.focus_window's settle; the terminal shows then.
        end = max(c1, back - FOCUS_SETTLE) if back is not None else c1
        if c0 <= t < end:
            return end
    return t


def split_range(a: float, b: float, cuts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """[a, b] minus the cut spans."""
    parts, x = [], a
    for c0, c1 in sorted(cuts):
        if c1 <= x or c0 >= b:
            continue
        if c0 > x:
            parts.append((x, c0))
        x = max(x, c1)
    if x < b:
        parts.append((x, b))
    return [(p0, p1) for p0, p1 in parts if p1 - p0 > 1e-6]


def classify(clip: str, start: float, end: float, marks: list[dict]) -> list[Seg]:
    """Split [start, end] of a clip into spans: protected marks hold PROTECT_HOLD (or the mark's
    `hold`) at 1x; other marks get a footage window; the rest is wait."""
    spans: list[tuple[float, float, Kind]] = []
    for m in marks:
        t = float(m["t"])
        if not start <= t <= end:
            continue
        if m.get("protect"):
            spans.append((t - 0.5, t + float(m.get("hold", PROTECT_HOLD)), "protect"))
        else:
            spans.append((t - FOOTAGE_BEFORE, t + FOOTAGE_AFTER, "footage"))
    # Paint onto a timeline: protect beats footage beats wait.
    rank = {"wait": 0, "footage": 1, "protect": 2}
    cuts = sorted({start, end, *(max(start, min(end, x)) for s in spans for x in s[:2])})
    segs: list[Seg] = []
    for a, b in zip(cuts, cuts[1:], strict=False):
        if b - a < 1e-6:
            continue
        mid = (a + b) / 2
        kind: Kind = "wait"
        for s0, s1, k in spans:
            if s0 <= mid < s1 and rank[k] > rank[kind]:
                kind = k
        if segs and segs[-1].kind == kind and abs(segs[-1].t1 - a) < 1e-6:
            segs[-1] = Seg(clip, segs[-1].t0, b, kind)
        else:
            segs.append(Seg(clip, a, b, kind))
    return segs


def _fit(segs: list[Seg], target: float, ends_at_anchor: bool = False) -> tuple[list[Piece], float]:
    """Pieces for segs fitting `target` seconds; returns (pieces, overflow seconds).
    ends_at_anchor: the slice's last source time is an anchored mark, so the padding hold must
    not come after the last piece (the mark would show `pad` seconds before its phrase)."""
    best: tuple[list[Piece], float] | None = None
    for sf in FOOTAGE_SPEEDS:
        for sw in WAIT_SPEEDS:
            pieces = [
                Piece(s.clip, s.t0, s.t1, {"wait": sw, "footage": sf, "protect": 1}[s.kind], s.kind)
                for s in segs
            ]
            total = sum(p.out_len for p in pieces)
            if total <= target + 1e-6:
                pad = target - total
                if pad > 1e-3 and pieces:
                    # Hold inside the last wait (so footage plays straight into the anchor).
                    # With no wait, hold the end of the first protected piece (its key line is
                    # fully on screen), else the last frame; never the first frame, which is the
                    # anchor's own frame, captured before the line was painted (preview_06).
                    waits = [k for k, p in enumerate(pieces) if p.kind == "wait"]
                    protects = [k for k, p in enumerate(pieces) if p.kind == "protect"]
                    if waits:
                        k = waits[-1] + 1
                    elif protects:
                        k = protects[0] + 1
                    else:
                        k = len(pieces)
                    if ends_at_anchor and k >= len(pieces):
                        # Before the anchor's own footage window (the last piece), holding the
                        # frame where it starts, so the mark still lands on its phrase
                        # (preview_06: i5_open_pr_zero showed 7 s early).
                        k = len(pieces) - 1
                    if k == 0:
                        ref = pieces[0]
                        at = ref.t0
                    else:
                        ref = pieces[k - 1]
                        at = ref.t1
                    pieces.insert(k, Piece(ref.clip, at, at, 1, "wait", hold=pad))
                return pieces, 0.0
            best = (pieces, total - target)
    assert best is not None
    return best


@dataclass
class Plan:
    pieces: list[Piece] = field(default_factory=list)
    # audio: ("say", n0, n1) narration slice, or ("gap", dur) silence
    audio: list[tuple] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return sum(p.out_len for p in self.pieces)

    def out_time(self, clip: str, t: float) -> float | None:
        """Output time at which source (clip, t) is shown; None if it was not used."""
        acc = 0.0
        for p in self.pieces:
            if not p.hold and p.clip == clip and p.t0 <= t <= p.t1:
                frac = (t - p.t0) / max(p.t1 - p.t0, 1e-9)
                return acc + frac * p.out_len
            acc += p.out_len
        return None


def plan_section(
    segs: list[Seg], anchors: list[tuple[int, float, float]], narration: float
) -> Plan:
    """anchors: (segment index, source time inside that segment's clip, narration time).
    Anchor order must agree in source and narration time."""
    # Source position of each anchor as (seg index, t); add start and end.
    points: list[tuple[int, float, float]] = [(0, segs[0].t0, 0.0)] if segs else []
    for i, t, n in sorted(anchors, key=lambda a: a[2]):
        if points and (i, t) < (points[-1][0], points[-1][1]):
            raise ValueError(f"anchor at narration {n:.1f}s goes back in the footage")
        points.append((i, t, n))
    if segs:
        points.append((len(segs) - 1, segs[-1].t1, narration))
    plan = Plan()
    last = len(points) - 2
    for j, ((i0, t0, n0), (i1, t1, n1)) in enumerate(zip(points, points[1:], strict=False)):
        part = _slice(segs, i0, t0, i1, t1)
        pieces, overflow = _fit(part, n1 - n0, ends_at_anchor=j < last)
        plan.pieces += pieces
        if n1 > n0:
            plan.audio.append(("say", n0, n1))
        if overflow > 1e-3:
            plan.audio.append(("gap", overflow))
    return plan


def _slice(segs: list[Seg], i0: int, t0: float, i1: float, t1: float) -> list[Seg]:
    out: list[Seg] = []
    for i, s in enumerate(segs):
        if i < i0 or i > i1:
            continue
        a = max(s.t0, t0) if i == i0 else s.t0
        b = min(s.t1, t1) if i == i1 else s.t1
        if b - a > 1e-6:
            out.append(Seg(s.clip, a, b, s.kind))
    return out
