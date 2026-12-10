"""Narration audio for the demo video: edge-tts, one MP3 per narration slot, plus word timings.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\tts.py [--narration P] [--facts P] [--out DIR]

Reads narration.json (author's text; "_select" explains the variants) and facts.json (from the
phases), picks one variant per slot (facts.pick), and writes <out>/audio/<key>.mp3 and
<out>/words.json: {key: [{"w": word, "t": start s, "d": duration s}]}. Voice en-US-AndrewNeural,
rate +5%. The text is sent to Microsoft's edge-tts service; nothing else is."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import facts as fx
from common import OUT, log

VOICE = "en-US-AndrewNeural"
RATE = "+5%"


async def synth(text: str, mp3: Path) -> list[dict[str, float | str]]:
    import edge_tts

    words: list[dict[str, float | str]] = []
    com = edge_tts.Communicate(
        text, VOICE, rate=RATE, boundary="WordBoundary"
    )  # default: sentences
    with mp3.open("wb") as fh:
        async for chunk in com.stream():
            if chunk["type"] == "audio":
                fh.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                words.append(
                    {"w": chunk["text"], "t": chunk["offset"] / 1e7, "d": chunk["duration"] / 1e7}
                )
    if not words:
        raise RuntimeError(f"edge-tts returned no word timings for {mp3.name}")
    return words


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--narration", type=Path, default=OUT / "narration.json")
    ap.add_argument("--facts", type=Path, default=OUT / "facts.json")
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args()
    narr = fx.read_narration(a.narration)
    facts = json.loads(a.facts.read_text(encoding="utf-8"))
    picked = fx.pick(narr, facts)
    (a.out / "audio").mkdir(parents=True, exist_ok=True)
    words: dict[str, list] = {}
    for sid, key, text in picked:
        mp3 = a.out / "audio" / f"{key}.mp3"
        words[key] = asyncio.run(synth(text, mp3))
        log(
            f"tts {sid} -> {key}: {len(words[key])} words, {words[key][-1]['t'] + words[key][-1]['d']:.1f}s"
        )
    (a.out / "words.json").write_text(json.dumps(words, indent=1), encoding="utf-8")
    (a.out / "picked.json").write_text(json.dumps([[s, k] for s, k, _ in picked]), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
