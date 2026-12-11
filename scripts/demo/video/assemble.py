"""Assemble the demo video from the recorded clips, the narration audio and sections.json.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\assemble.py [--out DIR] [--sections P]

Per narration slot picked by tts.py (picked.json): the slot's clips (sections.json, keyed by the
chosen narration key) are split into wait / footage / protected spans by their marks, fitted to
the narration between anchors (timeline.plan_section: waits <= 8x, footage <= 2x, protected 1x,
each sped piece >= 1.2 s, "4x"/"8x" corner labels), with orange (#F59E0B) boxes and optional
zoom on highlights. Boxes: Playwright (browser shots), PyMuPDF (slides), Windows OCR (terminal
shots); a phrase OCR cannot find is skipped and logged. 0.6 s silence before and 0.9 s after each
section. Writes <out>/sections/<key>.mp4, <out>/final.mp4 (H.264 + AAC), <out>/contact/<key>.png,
and exits 1 without writing final.mp4 if the sections add up to over 9:50 or under 5:00
(length_report names the sections to shorten). Command clips get a caption with the runbook step
and the file it exercises (sections.json "_captions", file names from the README C2C map)."""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import timeline as tl
from common import CLIPS, OUT, Abort, ffmpeg_bin, log

HERE = Path(__file__).resolve().parent
ORANGE = "0xF59E0B"
FONT = "C\\:/Windows/Fonts/segoeuib.ttf"
PRE, POST = 0.6, 0.9
FPS = 30
# A/V sync (measured on preview_06, 2026-12-10): a mark is the moment its line reached the pane
# log; the screen paints it about 0.1 s later, and edge-tts word times sit within +-0.1 s of the
# real speech onset (median +0.016 s, no fixed bias). Each anchored mark is therefore placed
# ANCHOR_LEAD before its phrase, so the phrase starts 0.05-0.25 s after the event is on screen;
# highlight boxes appear HIGHLIGHT_DELAY after the mark, before the phrase.
ANCHOR_LEAD = 0.25
# A cut (human decision) starts this long before its mark: the banner is painted a few frames
# after the mark is stamped (12 banner frames survived in final.mp4, 2026-12-10).
CUT_LEAD = 0.5
PROTECT_SPANS: list[dict[str, Any]] = []  # from sections.json "_protect" (set in main)
STILLS: list[dict[str, Any]] = []  # from sections.json "_stills" (set in main)
HIGHLIGHT_DELAY = 0.15
CAP_WAITS = "Waits sped up; nothing staged"
CAP_VOICE = "Narration: AI voice (edge-tts) reading the author's script"
W, H, FPS = 1920, 1080, 30
Box = tuple[int, int, int, int]


def run_ff(args: list[str], cwd: Path) -> None:
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-v", "error", "-y", *args], cwd=cwd,
                       capture_output=True, text=True)  # fmt: skip
    if r.returncode != 0:
        raise Abort(f"ffmpeg failed: {' '.join(args)[:300]}\n{r.stderr[-1500:]}")


def probe_duration(path: Path) -> float:
    r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)  # fmt: skip
    return float(r.stdout.strip())


# --- inputs --------------------------------------------------------------------------------


def load_marks(clip: str) -> dict[str, Any]:
    p = CLIPS / f"{clip}.marks.json"
    if not p.exists():
        raise Abort(f"clip {clip}: no {p.name} (not recorded?)")
    return json.loads(p.read_text(encoding="utf-8"))


def mark_time(marks: dict[str, Any], label: str) -> float:
    if label == "start":
        return 0.0
    if label == "end_of_clip":
        return float(marks["duration"])
    hits = [m["t"] for m in marks["marks"] if m["label"] == label]
    if not hits:
        raise Abort(f"clip {marks['clip']}: no mark {label!r}")
    return float(hits[0])


def find_anchor(words: list[dict[str, Any]], phrase: str, min_ratio: float = 0.85) -> float:
    """Start time of the best fuzzy match of `phrase` in the TTS word list (difflib ratio)."""

    def norm(s: str) -> str:
        return "".join(ch for ch in s.lower() if ch.isalnum() or ch == " ").strip()

    target = norm(phrase)
    n = len(target.split())
    best = (0.0, -1)
    toks = [norm(str(w["w"])) for w in words]
    for i in range(len(toks)):
        for size in (n - 1, n, n + 1):
            if size < 1 or i + size > len(toks):
                continue
            r = difflib.SequenceMatcher(None, " ".join(toks[i : i + size]), target).ratio()
            if r > best[0]:
                best = (r, i)
    if best[0] < min_ratio:
        raise Abort(
            f"anchor phrase {phrase!r} not found in the narration (best ratio {best[0]:.2f})"
        )
    return float(words[best[1]]["t"])


def anchor_time(words: list[dict[str, Any]], phrase: str) -> float:
    """Narration time at which an anchored mark is placed: ANCHOR_LEAD before the phrase."""
    return max(0.0, find_anchor(words, phrase) - ANCHOR_LEAD)


def piece_frames(out_lens: list[float], fps: int = FPS) -> list[int]:
    """Whole-frame lengths for consecutive pieces, rounding the cumulative end time (not each
    piece on its own), so the rendered video never drifts from the plan by more than half a frame
    (independent rounding drifted 0.166 s over the 27 pieces of section 06)."""
    frames: list[int] = []
    acc, done = 0.0, 0
    for length in out_lens:
        acc += length
        n = max(1, round(acc * fps) - done)
        frames.append(n)
        done += n
    return frames


def anchor_mark_time(clip: str, label: str) -> float:
    """A mark's time for anchors and highlights: when its event is actually visible (a line that
    arrived behind the browser counts from back_to_terminal; timeline.visible_time)."""
    m = load_marks(clip)
    return tl.visible_time(m["marks"], mark_time(m, label))


def anchor_source_time(a: dict[str, Any]) -> float:
    """Source time an anchor lands on: its mark (when visible) plus an optional "offset" in seconds,
    for an event that comes a known time after its mark (the Telegram window: +14.3 s)."""
    clip, label = a["mark"].split(":", 1)
    return anchor_mark_time(clip, label) + float(a.get("offset", 0.0))


def build_segments(spec: dict[str, Any]) -> list[tl.Seg]:
    segs: list[tl.Seg] = []
    for ref in spec["clips"]:
        if "slide" in ref:
            segs.append(
                tl.Seg(
                    f"slide:{int(ref['slide']):02d}", 0.0, float(ref.get("seconds", 6)), "footage"
                )
            )
            continue
        m = load_marks(ref["clip"])
        a = mark_time(m, ref.get("from", "start"))
        b = mark_time(m, ref.get("to", "end_of_clip"))
        a, b = (
            max(0.0, a - float(ref.get("pre", 0.0))),
            min(float(m["duration"]), b + float(ref.get("post", 0.0))),
        )
        if b <= a:
            raise Abort(f"clip {ref['clip']}: empty range {ref}")
        cuts = [(c0 - CUT_LEAD, c1) for c0, c1 in tl.cut_ranges(m["marks"])]
        # "_protect" spans (sections.json): measured source spans with no mark of their own that
        # must play at 1x, e.g. the Telegram window; classify protects (t - 0.5, t + hold).
        extra = [{"label": "_protect", "t": p["t0"] + 0.5, "protect": True, "hold": p["t1"] - p["t0"] - 0.5}
                 for p in PROTECT_SPANS if p["clip"] == ref["clip"]]  # fmt: skip
        for x, y in tl.split_range(a, b, cuts):  # cut spans never play
            segs += tl.classify(ref["clip"], x, y, m["marks"] + extra)
    return segs


def seg_index(segs: list[tl.Seg], clip: str, t: float) -> int:
    for i, s in enumerate(segs):
        if s.clip == clip and s.t0 - 1e-6 <= t <= s.t1 + 1e-6:
            return i
    raise Abort(f"mark {clip}@{t:.1f}s is outside this section's clip ranges")


# --- boxes ---------------------------------------------------------------------------------


def auto_boxes(out: Path) -> dict[str, dict[str, list[int]]]:
    p = OUT / "highlights.auto.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


OCR_PROBES = (0.15, 0.3, 0.5, 0.8, 1.2, 1.6)  # seconds after the mark
STABLE_GAP = 0.6  # a box counts as settled if it is unchanged this long after


def _same(a: Box, b: Box, tol: int = 4) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def stable_box(probes: list[tuple[float, Box | None]]) -> tuple[float, Box] | None:
    """(delay, box) at the first probe whose box is still in the same place STABLE_GAP later;
    terminal output that is still scrolling moves the text under a box drawn too early
    (preview_06: one row off on I5). If it never settles, the last place it was seen."""
    seen = [(d, b) for d, b in probes if b is not None]
    for d, b in seen:
        later = [b2 for d2, b2 in seen if d2 >= d + STABLE_GAP - 1e-9]
        if later and _same(b, later[0]):
            return d, b
    return seen[-1] if seen else None


def resolve_box(
    h: dict[str, Any], clip: str, label: str, t: float, work: Path
) -> tuple[float, Box] | None:
    """(delay after the mark at which the box appears, box)."""
    if "box" in h and h["box"]:
        return HIGHLIGHT_DELAY, tuple(h["box"])  # type: ignore[return-value]
    if clip.startswith("slide:"):
        import slides

        b = slides.find_words(int(clip.split(":")[1]), h["phrase"])
        return (HIGHLIGHT_DELAY, b) if b else None
    auto = auto_boxes(work).get(clip, {})
    if h.get("auto"):
        b = auto.get(h["auto"])
        return (HIGHLIGHT_DELAY, tuple(b)) if b else None  # type: ignore[return-value]
    # Terminal: OCR frames after the line appeared; use the first place the text settles.
    import ocr

    frames = work / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    probes: list[tuple[float, Box | None]] = []
    for d in OCR_PROBES:
        png = frames / f"{clip}_{label}_{int(d * 1000):04d}.png"
        run_ff(["-ss", f"{t + d:.3f}", "-i", str(CLIPS / f"{clip}.mkv"), "-frames:v", "1", str(png)],
               work)  # fmt: skip
        probes.append((d, ocr.find_phrase(ocr.ocr_lines(png), h["phrase"])))
    return stable_box(probes)


def zoom_rect(b: Box) -> Box:
    x, y, w, h = b
    cw = max(w * 1.5, h * 1.5 * 16 / 9, 760)
    cw = min(cw, W)
    ch = cw * 9 / 16
    cx, cy = x + w / 2, y + h / 2
    x0 = min(max(0, cx - cw / 2), W - cw)
    y0 = min(max(0, cy - ch / 2), H - ch)
    return int(x0), int(y0), int(cw) // 2 * 2, int(ch) // 2 * 2


# --- rendering -----------------------------------------------------------------------------


def text_file(work: Path, name: str, text: str) -> str:
    (work / name).write_text(text, encoding="utf-8")
    return name


def _mmss(sec: float) -> str:
    whole = int(round(sec))
    return f"{whole // 60}:{whole % 60:02d}"


def length_report(sections: list[tuple[str, float, float]], lo: float, hi: float) -> str | None:
    """sections: (key, section seconds, narration seconds). None if lo <= total <= hi, else a report
    naming the sections to shorten (most footage beyond the narration first)."""
    total = sum(t for _, t, _ in sections)
    if lo <= total <= hi:
        return None
    rows = sorted(sections, key=lambda s: s[1] - s[2], reverse=True)
    table = "\n".join(
        f"  {k}: {_mmss(t)} (narration {_mmss(n)}, footage beyond it {t - n:.0f} s)"
        for k, t, n in rows
    )
    if total > hi:
        return (f"LENGTH GATE: sections add up to {_mmss(total)}, {total - hi:.0f} s over the "
                f"{_mmss(hi)} limit. Shorten, in this order (largest overrun first):\n{table}")  # fmt: skip
    return (f"LENGTH GATE: sections add up to {_mmss(total)}, {lo - total:.0f} s under the "
            f"{_mmss(lo)} minimum. Sections:\n{table}")  # fmt: skip


def render_piece(
    p: tl.Piece,
    path: Path,
    work: Path,
    hls: list[tuple[Box, float, float, bool]],
    caption: str | None = None,
    n_frames: int | None = None,
    masks: list[dict[str, Any]] | None = None,
) -> None:
    """hls: (box, local start, local end, zoom) in this piece's own output time. n_frames: the
    exact frame count (piece_frames); the piece is cut to it, so pieces never drift."""
    n_frames = n_frames if n_frames is not None else max(1, round(p.out_len * FPS))
    dur = n_frames / FPS
    if p.clip.startswith("slide:"):
        inp = [
            "-loop",
            "1",
            "-t",
            f"{dur:.3f}",
            "-i",
            str(OUT / "slides" / f"p{p.clip.split(':')[1]}.png"),
        ]
        base = "fps=30,scale=1920:1080,setsar=1"
    elif p.hold:
        inp = ["-ss", f"{p.t0:.3f}", "-i", str(CLIPS / f"{p.clip}.mkv")]
        base = f"trim=end_frame=1,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={dur:.3f},fps=30"
    else:
        eff = (p.t1 - p.t0) / dur
        inp = ["-ss", f"{p.t0:.3f}", "-t", f"{p.t1 - p.t0:.3f}", "-i", str(CLIPS / f"{p.clip}.mkv")]
        base = f"setpts=(PTS-STARTPTS)/{eff:.6f},fps=30"
    chain = [base, "scale=1920:1080,setsar=1,format=yuv420p"]
    # Masks (sections.json "_masks"): a solid box over something that must never be shown, e.g. the
    # WhatsApp call pop-up with a phone number in b_run (QA 2026-12-10). Drawn on the frame itself,
    # under highlights and captions.
    for m in masks or []:
        if m["clip"] != p.clip:
            continue
        if p.hold:
            if not m["t0"] <= p.t0 <= m["t1"]:
                continue
            a, b = 0.0, dur
        else:
            if not (m["t0"] < p.t1 and m["t1"] > p.t0):
                continue
            eff = (p.t1 - p.t0) / dur
            a = (max(m["t0"], p.t0) - p.t0) / eff
            b = (min(m["t1"], p.t1) - p.t0) / eff
        x, y, w, h = m["box"]
        chain.append(
            f"drawbox=x={x}:y={y}:w={w}:h={h}:color=0x0c0c0c:t=fill:enable='between(t,{a:.3f},{b:.3f})'"
        )
    # Stills (sections.json "_stills"): a slide drawn over a clip span that has nothing to show, e.g.
    # the near-black start of a_results (review 2026-12-10). Overlaid last, over captions and
    # boxes, on the same frames: timing and length do not change.
    still: tuple[str, float, float] | None = None
    for st in STILLS:
        if st["clip"] != p.clip or p.clip.startswith("slide:"):
            continue
        if p.hold:
            if st["t0"] <= p.t0 < st["t1"]:
                still = (f"p{int(st['slide']):02d}.png", 0.0, dur)
        elif st["t0"] < p.t1 and st["t1"] > p.t0:
            eff = (p.t1 - p.t0) / dur
            still = (f"p{int(st['slide']):02d}.png", (max(st["t0"], p.t0) - p.t0) / eff,
                     (min(st["t1"], p.t1) - p.t0) / eff)  # fmt: skip
    zooms = [h for h in hls if h[3]]
    for box, a, b, _ in hls:
        x, y, w, h = box
        chain.append(
            f"drawbox=x={x - 8}:y={y - 6}:w={w + 16}:h={h + 12}:color={ORANGE}:t=5:enable='between(t,{a:.2f},{b:.2f})'"
        )
    lab = None if p.hold else tl.label(p.speed)
    if lab:
        chain.append(
            f"drawtext=fontfile='{FONT}':text='{lab}':x=w-tw-40:y=36:fontsize=44:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=14"
        )
        cap = text_file(work, "cap_waits.txt", CAP_WAITS)
        chain.append(
            f"drawtext=fontfile='{FONT}':textfile={cap}:x=40:y=h-th-40:fontsize=30:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=12"
        )
    if (
        caption
    ):  # runbook step + file, bottom right (speed label top right, voice/wait notes bottom left)
        cf = text_file(work, f"cap_code_{p.clip}.txt", caption)
        chain.append(
            f"drawtext=fontfile='{FONT}':textfile={cf}:x=w-tw-40:y=h-th-40:fontsize=28:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=12"
        )
    # Clone-pad the end so no piece comes out short (tpad/fps rounding lost 3 frames on a 13 s hold),
    # then -frames:v cuts it to exactly n_frames.
    chain.append("tpad=stop_mode=clone:stop_duration=1")
    vf = ",".join(chain)
    if zooms:
        box, a, b, _ = zooms[0]
        zx, zy, zw, zh = zoom_rect(box)
        vf = (f"{vf},split[m][z];[z]crop={zw}:{zh}:{zx}:{zy},scale=1920:1080[zz];"
              f"[m][zz]overlay=0:0:enable='between(t,{a:.2f},{b:.2f})'")  # fmt: skip
    if still:
        png, a, b = still
        inp += ["-loop", "1", "-i", str(OUT / "slides" / png)]
        vf = (f"[0:v]{vf}[base];[1:v]scale=1920:1080,setsar=1,format=yuv420p[st];"
              f"[base][st]overlay=0:0:shortest=0:enable='gte(t,{a:.3f})*lt(t,{b:.3f})'")  # fmt: skip
    run_ff([*inp, "-filter_complex" if zooms or still else "-vf", vf, "-frames:v", str(n_frames), "-an", "-r", str(FPS),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", str(path)], work)  # fmt: skip


def build_audio(plan: tl.Plan, mp3: Path, path: Path, work: Path) -> None:
    parts, ins = [], 0
    filt = []
    for item in plan.audio:
        if item[0] == "say":
            filt.append(f"[0:a]atrim={item[1]:.3f}:{item[2]:.3f},asetpts=PTS-STARTPTS[s{ins}]")
        else:
            filt.append(f"anullsrc=r=24000:cl=mono,atrim=0:{item[1]:.3f}[s{ins}]")
        parts.append(f"[s{ins}]")
        ins += 1
    filt.append(f"{''.join(parts)}concat=n={ins}:v=0:a=1,aresample=48000[a]")
    run_ff(
        [
            "-i",
            str(mp3),
            "-filter_complex",
            ";".join(filt),
            "-map",
            "[a]",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        work,
    )


def assemble_section(key: str, spec: dict[str, Any], words: list[dict[str, Any]], mp3: Path,
                     work: Path, first: bool, last: bool,
                     captions: dict[str, str] | None = None,
                     masks: list[dict[str, Any]] | None = None) -> Path:  # fmt: skip
    sw = work / "work" / key
    sw.mkdir(parents=True, exist_ok=True)
    segs = build_segments(spec)
    narr = probe_duration(mp3)
    anchors = []
    for a in spec.get("anchors", []):
        clip = a["mark"].split(":", 1)[0]
        t = anchor_source_time(a)
        anchors.append((seg_index(segs, clip, t), t, anchor_time(words, a["phrase"])))
    plan = tl.plan_section(segs, anchors, narr)
    # Highlights -> (piece-local windows)
    hl_out: list[tuple[Box, float, float, bool]] = []
    for h in spec.get("highlights", []):
        clip, label = h["mark"].split(":", 1)
        t = anchor_mark_time(clip, label) if not clip.startswith("slide:") else 0.0
        o = plan.out_time(clip, t)
        if o is None:
            log(f"highlight {h['mark']}: not in the cut; skipped")
            continue
        found = resolve_box(h, clip, label, t, work)
        if found is None:
            log(f"highlight {h['mark']} {h.get('phrase', h.get('auto'))!r}: box not found; skipped")
            continue
        delay, box = found
        o += float(h.get("delay", delay))  # after the mark: painted, and the text has settled
        hl_out.append((box, o, o + float(h.get("dur", 3.0)), bool(h.get("zoom"))))
    pieces: list[Path] = []
    acc = 0.0
    frames = piece_frames([p.out_len for p in plan.pieces])
    for i, p in enumerate(plan.pieces):
        length = frames[i] / FPS  # the rendered length, so windows track the real video
        local = [
            (b, max(0.0, a - acc), e - acc, z)
            for b, a, e, z in hl_out
            if a < acc + length and e > acc
        ]
        pp = sw / f"p{i:03d}.mp4"
        render_piece(p, pp, work, local, (captions or {}).get(p.clip), frames[i], masks)
        pieces.append(pp)
        acc += length
    lst = sw / "pieces.txt"
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in pieces), encoding="utf-8")
    raw = sw / "video_raw.mp4"
    run_ff(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(raw)], work)
    aud = sw / "audio.wav"
    build_audio(plan, mp3, aud, work)
    vdur = probe_duration(raw)
    total = PRE + vdur + POST
    vf = [f"tpad=start_mode=clone:start_duration={PRE}:stop_mode=clone:stop_duration={POST}"]
    cap = text_file(work, "cap_voice.txt", CAP_VOICE)
    voice = f"drawtext=fontfile='{FONT}':textfile={cap}:x=40:y=h-th-40:fontsize=30:fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=12"
    if first:
        vf.append(f"{voice}:enable='lt(t,6)'")
    if last:
        vf.append(f"{voice}:enable='gt(t,{total - 6:.2f})'")
    out = work / "sections" / f"{key}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    run_ff(["-i", str(raw), "-i", str(aud), "-filter_complex",
            f"[0:v]{','.join(vf)}[v];[1:a]adelay={int(PRE * 1000)}:all=1,apad=whole_dur={total:.3f}[a]",
            "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "medium",
            "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(out)], work)  # fmt: skip
    contact = work / "contact" / f"{key}.png"
    contact.parent.mkdir(parents=True, exist_ok=True)
    run_ff(
        [
            "-i",
            str(out),
            "-vf",
            f"fps={16 / total:.5f},scale=480:-1,tile=4x4",
            "-frames:v",
            "1",
            str(contact),
        ],
        work,
    )
    sped = sorted({p.speed for p in plan.pieces if not p.hold and p.speed > 1})
    gaps = sum(item[1] for item in plan.audio if item[0] == "gap")
    log(
        f"section {key}: {total:.1f}s (narration {narr:.1f}s, silence inserted {gaps:.1f}s, speeds {sped or [1]})"
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--sections", type=Path, default=HERE / "sections.json")
    ap.add_argument("--min", type=float, default=300.0)
    ap.add_argument("--max", type=float, default=590.0)  # 9:50
    a = ap.parse_args()
    a.out = a.out.resolve()  # ffmpeg runs with cwd=out; relative paths would resolve twice
    try:
        picked = json.loads((a.out / "picked.json").read_text(encoding="utf-8"))
        words = json.loads((a.out / "words.json").read_text(encoding="utf-8"))
        spec_all = json.loads(a.sections.read_text(encoding="utf-8"))
        PROTECT_SPANS[:] = spec_all.get("_protect", [])
        STILLS[:] = spec_all.get("_stills", [])
        outs = []
        for i, (_slot, key) in enumerate(picked):
            if key not in spec_all:
                raise Abort(f"sections.json has no entry for narration key {key!r}")
            outs.append(assemble_section(key, spec_all[key], words[key], a.out / "audio" / f"{key}.mp3",
                                         a.out, i == 0, i == len(picked) - 1,
                                         spec_all.get("_captions", {}),
                                         spec_all.get("_masks", [])))  # fmt: skip
        final = a.out / "final.mp4"
        final.unlink(missing_ok=True)  # never leave an older final.mp4 behind a failed gate
        lengths = [(key, probe_duration(o), probe_duration(a.out / "audio" / f"{key}.mp3"))
                   for (_slot, key), o in zip(picked, outs, strict=True)]  # fmt: skip
        report = length_report(lengths, a.min, a.max)
        if report is not None:
            log(report)
            log("final.mp4 not written. Shorten the narration or the clip ranges in sections.json, "
                "then re-run assemble.py (no recording, no model calls).")  # fmt: skip
            return 1
        lst = a.out / "work" / "sections.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in outs), encoding="utf-8")
        run_ff(["-f", "concat", "-safe", "0", "-i", str(lst), "-c:v", "libx264", "-preset", "medium",
                "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                str(final)], a.out)  # fmt: skip
    except Abort as exc:
        log(f"ABORT assemble: {exc}")
        return 2
    d = probe_duration(final)
    log(f"final {final} {int(d // 60)}:{d % 60:04.1f}")
    if not a.min <= d <= a.max:
        log(f"LENGTH CHECK FAILED: {d:.1f}s not within {a.min:.0f}-{a.max:.0f}s")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
