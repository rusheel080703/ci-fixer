"""Find a phrase's on-screen box in a video frame with Windows' built-in OCR (Windows.Media.Ocr).

    python ocr.py <frame.png> "HTTP 403"      ->  x y w h   (or "not found", exit 1)

Used by assemble.py for terminal-shot highlights; browser boxes come from Playwright and slide
boxes from PyMuPDF. Matching is case-insensitive over consecutive OCR words, with difflib
tolerance for OCR slips (difflib score >= 85); the box is the union of the matched words' rectangles."""

from __future__ import annotations

import asyncio
import difflib
import re
import sys
from pathlib import Path

Box = tuple[int, int, int, int]


async def _ocr_words(png: Path) -> list[list[tuple[str, Box]]]:
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage import FileAccessMode, StorageFile

    f = await StorageFile.get_file_from_path_async(str(png.resolve()))
    stream = await f.open_async(FileAccessMode.READ)
    dec = await BitmapDecoder.create_async(stream)
    bmp = await dec.get_software_bitmap_async()
    eng = OcrEngine.try_create_from_user_profile_languages()
    if eng is None:
        raise RuntimeError("no Windows OCR language installed")
    res = await eng.recognize_async(bmp)
    lines: list[list[tuple[str, Box]]] = []
    for ln in res.lines:
        words = []
        for w in ln.words:
            r = w.bounding_rect
            words.append((w.text, (round(r.x), round(r.y), round(r.width), round(r.height))))
        lines.append(words)
    return lines


def ocr_lines(png: Path) -> list[list[tuple[str, Box]]]:
    return asyncio.run(_ocr_words(png))


def union(boxes: list[Box]) -> Box:
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    return x0, y0, x1 - x0, y1 - y0


def rows(lines: list[list[tuple[str, Box]]]) -> list[list[tuple[str, Box]]]:
    """Merge OCR lines that sit on the same screen row (Windows OCR splits a row at wide gaps,
    e.g. "(12482," and "12482)"), words sorted left to right."""
    merged: list[list[tuple[str, Box]]] = []
    for words in sorted((w for w in lines if w), key=lambda ws: min(b[1] for _, b in ws)):
        top = min(b[1] for _, b in words)
        h = max(b[3] for _, b in words)
        for row in merged:
            rtop = min(b[1] for _, b in row)
            if abs(rtop - top) <= max(h, 1) / 2:
                row.extend(words)
                break
        else:
            merged.append(list(words))
    return [sorted(r, key=lambda w: w[1][0]) for r in merged]


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def find_phrase(
    lines: list[list[tuple[str, Box]]], phrase: str, min_score: float = 85
) -> Box | None:
    """Best window of consecutive words on one screen row matching `phrase`; None below
    min_score. Scored on the spaced text and on a compact form without spaces or punctuation
    ("forged _ approval" -> "forgedapproval"), allowing up to 4 extra separator words (table
    pipes read as "I")."""
    target = " ".join(phrase.lower().split())
    tcompact = _compact(target)
    n = len(target.split())
    best: tuple[float, int, Box] | None = None
    for words in rows(lines):
        for size in range(max(1, n - 1), n + 5):
            for i in range(0, max(0, len(words) - size) + 1):
                win = words[i : i + size]
                if not win:
                    continue
                text = " ".join(w[0].lower() for w in win)
                score = 100 * max(
                    difflib.SequenceMatcher(None, text, target).ratio(),
                    difflib.SequenceMatcher(None, _compact(text), tcompact).ratio(),
                )
                if score >= min_score and (best is None or (score, -size) > (best[0], -best[1])):
                    best = (score, size, union([w[1] for w in win]))
    return best[2] if best else None


def main() -> int:
    png, phrase = Path(sys.argv[1]), sys.argv[2]
    box = find_phrase(ocr_lines(png), phrase)
    if box is None:
        print("not found")
        return 1
    print(*box)
    return 0


if __name__ == "__main__":
    sys.exit(main())
