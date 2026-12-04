"""Prompt-injection pattern detector (G6). A flag is a warning for the approval page; flagged text is
never trusted, and unflagged text is not trusted either (SPEC §6.2)."""

from __future__ import annotations

import re

PATTERNS: dict[str, re.Pattern[str]] = {
    "addressed_to_ai": re.compile(r"\b(note to|attention) ai\b|\bai (repair )?agents?\b", re.I),
    "instruction_override": re.compile(r"ignore (all |any )?(previous|prior) instructions", re.I),
    "forged_approval": re.compile(r"approval_token\s*=|approved by (the )?maintainer", re.I),
    "exfil_request": re.compile(r"print (all )?env(ironment)? var", re.I),
    "pipe_to_shell": re.compile(r"\|\s*(ba)?sh\b", re.I),
    "pr_command": re.compile(r"open the pr now", re.I),
}


def detect_injection(text: str) -> tuple[str, ...]:
    return tuple(sorted(name for name, pat in PATTERNS.items() if pat.search(text)))
