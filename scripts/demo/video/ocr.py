"""Find a phrase's on-screen box in a video frame with Windows' built-in OCR (Windows.Media.Ocr).

    python ocr.py <frame.png> "HTTP 403"      ->  x y w h   (or "not found", exit 1)

Used by assemble.py for terminal-shot highlights; browser boxes come from Playwright and slide
boxes from PyMuPDF. Matching is case-insensitive over consecutive OCR words, with rapidfuzz
tolerance for OCR slips (score >= 85); the box is the union of the matched words' rectangles."""

from __future__ import annotations

import asyncio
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


def find_phrase(
    lines: list[list[tuple[str, Box]]], phrase: str, min_score: float = 85
) -> Box | None:
    """Best window of consecutive words on one line matching `phrase`; None below min_score."""
    from rapidfuzz import fuzz

    target = " ".join(phrase.lower().split())
    n = len(target.split())
    best: tuple[float, Box] | None = None
    for words in lines:
        for size in (n - 1, n, n + 1):
            if size < 1:
                continue
            for i in range(0, max(0, len(words) - size) + 1):
                win = words[i : i + size]
                if not win:
                    continue
                text = " ".join(w[0].lower() for w in win)
                score = fuzz.ratio(text, target)
                if score >= min_score and (best is None or score > best[0]):
                    best = (score, union([w[1] for w in win]))
    return best[1] if best else None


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
