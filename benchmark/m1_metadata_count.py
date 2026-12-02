"""M1 step 1: count usable BugSwarm jobs from REST API metadata only (SPEC §9).

No Docker images are pulled. The server-side query fetches Python artifacts; every
other filter runs locally so the funnel records the count after each step.

Usage:
    python -m benchmark.m1_metadata_count [--out benchmark/m1_funnel.json]

Config (.env): BUGSWARM_API_BASE (e.g. http://www.api.bugswarm.org/v1),
BUGSWARM_API_TOKEN (optional; without it the API rate-limits reads).
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from cifixer.config import REPO_ROOT, load_settings

MAX_FIX_FILES = 5
MAX_FIX_LINES = 200
# Docs say 20 req/min unauthenticated; the client README says 6. Use the lower figure.
UNAUTH_RPM = 6
AUTH_RPM = 30
TOUCHES_VALUES = {"Yes", "Partial"}

Artifact = dict[str, Any]


# ---- filters (pure functions over one artifact; field names per BugSwarm docs) ----


def is_active(a: Artifact) -> bool:
    return a.get("status") == "active"


def is_reproduced(a: Artifact) -> bool:
    return a.get("reproduced") is True


def is_reproducible(a: Artifact) -> bool:
    return (a.get("reproducibility_status") or {}).get("status") == "Reproducible"


def is_stable(a: Artifact) -> bool:
    attempts, successes = a.get("reproduce_attempts"), a.get("reproduce_successes")
    return isinstance(attempts, int) and attempts > 0 and successes == attempts


def fix_files_ok(a: Artifact) -> bool:
    n = (a.get("metrics") or {}).get("num_of_changed_files")
    return isinstance(n, int) and 0 < n <= MAX_FIX_FILES


def fix_lines_ok(a: Artifact) -> bool:
    n = (a.get("metrics") or {}).get("changes")
    return isinstance(n, int) and 0 < n <= MAX_FIX_LINES


def touches_source_or_tests(a: Artifact) -> bool:
    c = a.get("classification") or {}
    return c.get("code") in TOUCHES_VALUES or c.get("test") in TOUCHES_VALUES


FILTERS: list[tuple[str, Callable[[Artifact], bool]]] = [
    ("status_active", is_active),
    ("reproduced", is_reproduced),
    ("reproducibility_status_reproducible", is_reproducible),
    ("stable_all_attempts", is_stable),
    (f"fix_files_le_{MAX_FIX_FILES}", fix_files_ok),
    (f"fix_lines_le_{MAX_FIX_LINES}", fix_lines_ok),
    ("fix_touches_source_or_tests", touches_source_or_tests),
]


def run_funnel(artifacts: list[Artifact]) -> tuple[list[dict[str, Any]], list[Artifact]]:
    steps: list[dict[str, Any]] = [{"step": "lang_python", "count": len(artifacts)}]
    remaining = artifacts
    for name, keep in FILTERS:
        remaining = [a for a in remaining if keep(a)]
        steps.append({"step": name, "count": len(remaining)})
    return steps, remaining


# ---- API access ----


class BugSwarmClient:
    def __init__(self, base_url: str, token: str, timeout_s: float = 60.0) -> None:
        if not base_url:
            raise SystemExit("BUGSWARM_API_BASE is not set in .env")
        self.base_url = base_url.rstrip("/") + "/"
        auth = httpx.BasicAuth(token, "") if token else None
        self.min_interval_s = 60.0 / (AUTH_RPM if token else UNAUTH_RPM)
        self._last = 0.0
        self.requests_made = 0
        self.http = httpx.Client(auth=auth, timeout=timeout_s, follow_redirects=False)

    def _get(self, url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        for attempt in range(5):
            wait = self.min_interval_s - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests_made += 1
            resp = self.http.get(url, params=params)
            if resp.status_code == 429:
                time.sleep(min(60.0, 10.0 * 2**attempt))
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"rate limited 5 times in a row on {url}")

    # Adapted from https://github.com/BugSwarm/bugswarm/blob/master/bugswarm/common/rest_api/database_api.py — Eve `where` filter and HAL `_links.next` pagination
    def iter_artifacts(self, where: dict[str, Any]) -> Iterator[Artifact]:
        url = urljoin(self.base_url, "artifacts")
        params: dict[str, str] | None = {"where": json.dumps(where), "max_results": "250"}
        while True:
            page = self._get(url, params)
            items = page.get("_items") or []
            yield from items
            nxt = (page.get("_links") or {}).get("next", {}).get("href")
            if not items or not nxt:
                return
            url, params = urljoin(self.base_url, nxt), None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "benchmark" / "m1_funnel.json")
    args = parser.parse_args()

    settings = load_settings()
    client = BugSwarmClient(settings.bugswarm_api_base, settings.bugswarm_api_token)
    where = {"lang": "Python"}
    artifacts = list(client.iter_artifacts(where))
    steps, survivors = run_funnel(artifacts)

    result = {
        "created": date.today().isoformat(),
        "api_base": settings.bugswarm_api_base,
        "authenticated": bool(settings.bugswarm_api_token),
        "server_filter": where,
        "requests_made": client.requests_made,
        "limits": {"max_fix_files": MAX_FIX_FILES, "max_fix_lines": MAX_FIX_LINES},
        "funnel": steps,
        "survivors_by_ci_service": dict(Counter(a.get("ci_service") for a in survivors)),
        "survivors_cached": sum(1 for a in survivors if a.get("cached") is True),
        "survivors": sorted(
            (
                {
                    "image_tag": a.get("image_tag"),
                    "repo": a.get("repo"),
                    "ci_service": a.get("ci_service"),
                    "stability": a.get("stability"),
                    "metrics": a.get("metrics"),
                    "classification": a.get("classification"),
                }
                for a in survivors
            ),
            key=lambda s: str(s["image_tag"]),
        ),
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for s in steps:
        print(f"{s['step']:<40} {s['count']:>6}")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
