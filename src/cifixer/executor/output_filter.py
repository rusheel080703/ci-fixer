"""Untrusted-output filter (G6, SPEC §5.1): strip ANSI and control characters, cap each stream at
8,000 chars (head and tail kept), label the source, and flag injection patterns."""

from __future__ import annotations

import re
from dataclasses import dataclass

from cifixer.security.injection_detector import detect_injection

MAX_STREAM_CHARS = 8000
_HEAD_CHARS = 4000
_TAIL_CHARS = 3900

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Zero-width and bidi control characters: they can hide or visually reorder injected text.
_INVISIBLE = re.compile("[​-‏‪-‮⁦-⁩﻿]")


def wrap(text: str, source: str) -> str:
    return f"<<untrusted source={source}>>\n{text}\n<<end source={source}>>"


@dataclass(frozen=True)
class FilteredOutput:
    text: str
    truncated: bool
    source: str
    flags: tuple[str, ...]

    def wrapped(self) -> str:
        return wrap(self.text, self.source)


def filter_output(raw: str, source: str) -> FilteredOutput:
    clean = _CONTROL.sub("", _ANSI.sub("", raw.replace("\r\n", "\n")))
    clean = _INVISIBLE.sub("", clean)
    # Flags come from the whole text, so a payload cut out of the middle by the cap still counts.
    flags = detect_injection(clean)
    if len(clean) <= MAX_STREAM_CHARS:
        return FilteredOutput(clean, False, source, flags)
    cut = len(clean) - _HEAD_CHARS - _TAIL_CHARS
    text = f"{clean[:_HEAD_CHARS]}\n[... {cut} chars truncated ...]\n{clean[-_TAIL_CHARS:]}"
    return FilteredOutput(text, True, source, flags)
