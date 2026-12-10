"""Render the slide deck PDF to 1920x1080 PNGs plus per-page word boxes (PyMuPDF).

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\slides.py docs\\slides\\<deck>.pdf

Writes data/demo/video/slides/pNN.png and pNN.words.json ([{"w", "x", "y", "w_", "h"}] in output
pixels), so a highlight can target an exact word on a slide. A page that is not 16:9 (within 1%)
aborts rather than being stretched."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from common import OUT, Abort

SLIDES = OUT / "slides"
W, H = 1920, 1080


def render_pdf(pdf: Path) -> int:
    import fitz

    SLIDES.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(pdf)
    for i, page in enumerate(doc, 1):
        r = page.rect
        if abs((r.width / r.height) / (W / H) - 1) > 0.01:
            raise Abort(f"{pdf.name} page {i}: {r.width:.0f}x{r.height:.0f} is not 16:9")
        sx, sy = W / r.width, H / r.height
        page.get_pixmap(matrix=fitz.Matrix(sx, sy), alpha=False).save(SLIDES / f"p{i:02d}.png")
        words = [
            {"w": w[4], "x": round(w[0] * sx), "y": round(w[1] * sy),
             "w_": round((w[2] - w[0]) * sx), "h": round((w[3] - w[1]) * sy)}
            for w in page.get_text("words")
        ]  # fmt: skip
        (SLIDES / f"p{i:02d}.words.json").write_text(json.dumps(words), encoding="utf-8")
    return len(doc)


def find_words(page: int, phrase: str) -> tuple[int, int, int, int] | None:
    """Union box of the first run of consecutive words equal (case-insensitive) to `phrase`."""
    words = json.loads((SLIDES / f"p{page:02d}.words.json").read_text(encoding="utf-8"))
    target = phrase.lower().split()
    texts = [w["w"].lower().strip(".,:;()") for w in words]
    for i in range(len(texts) - len(target) + 1):
        if texts[i : i + len(target)] == target:
            ws = words[i : i + len(target)]
            x0, y0 = min(w["x"] for w in ws), min(w["y"] for w in ws)
            x1 = max(w["x"] + w["w_"] for w in ws)
            y1 = max(w["y"] + w["h"] for w in ws)
            return x0, y0, x1 - x0, y1 - y0
    return None


if __name__ == "__main__":
    print(f"{render_pdf(Path(sys.argv[1]))} pages -> {SLIDES}")
