"""PR output filter (G8, SPEC §6.2): secret patterns, high-entropy strings and a URL allowlist over
the PR title, body and the diff's added lines. Findings carry a masked excerpt only."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

from cifixer.executor.patch_checker import parse_diff

Kind = Literal["secret", "entropy", "url"]
Location = Literal["title", "body", "diff"]

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),  # Telegram bot token
    re.compile(r"(?i)(api[_-]?key|token|secret|passw(or)?d)\w*\s*[:=]\s*['\"][^\s'\"]{12,}['\"]"),
    re.compile(r"\b[A-Z][A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD)\s*=\s*[^\s'\"]{8,}"),
)
# `=` only as trailing base64 padding, so `name=OTHER_NAME` splits into two identifiers.
_CANDIDATE = re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}")
_HEX = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_URL = re.compile(r"https?://([^/\s:'\"<>()\[\]]+)", re.IGNORECASE)
ENTROPY_BITS = 4.5


@dataclass(frozen=True)
class Finding:
    kind: Kind
    location: Location
    excerpt: str


def _mask(text: str) -> str:
    return text[:4] + "…"


def shannon_entropy(s: str) -> float:
    counts = Counter(s)
    return -sum(n / len(s) * math.log2(n / len(s)) for n in counts.values())


def _host_allowed(host: str, allowlist: Sequence[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allowlist)


def _scan_text(
    text: str, location: Location, allowlist: Sequence[str], check_urls: bool = True
) -> Iterator[Finding]:
    for pat in SECRET_PATTERNS:
        for m in pat.finditer(text):
            yield Finding("secret", location, _mask(m.group(0)))
    for m in _CANDIDATE.finditer(text):
        tok = m.group(0)
        if _HEX.match(tok) or not re.search(r"\d", tok) or not re.search(r"[A-Za-z]", tok):
            continue
        if shannon_entropy(tok) >= ENTROPY_BITS:
            yield Finding("entropy", location, _mask(tok))
    for m in _URL.finditer(text) if check_urls else ():
        if not _host_allowed(m.group(1), allowlist):
            yield Finding("url", location, m.group(1))


def scan_pr(title: str, body: str, diff: str, url_allowlist: Sequence[str]) -> list[Finding]:
    findings = list(_scan_text(title, "title", url_allowlist))
    findings += _scan_text(body, "body", url_allowlist)
    for f in parse_diff(diff):
        for line in f.added:
            # URLs in full-line comments (e.g. an RFC link) are not checked against the
            # allowlist; secrets and entropy are checked on every added line.
            is_comment = line.lstrip().startswith("#")
            findings += _scan_text(line, "diff", url_allowlist, check_urls=not is_comment)
    return sorted(set(findings), key=lambda x: (x.location, x.kind, x.excerpt))
