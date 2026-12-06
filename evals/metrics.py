"""M5 statistics (SPEC §10.2 pre-registration). Standard library only."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any

Z95 = 1.959964


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials; (0, 0) when n is 0."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def mcnemar_exact(b: int, c: int) -> float:
    """Exact two-sided McNemar: min(1, 2·P[X ≤ min(b, c)]), X ~ Bin(b + c, 0.5); 1 when b + c = 0."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2**n
    return min(1.0, 2 * tail)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (no interpolation); None for no values."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(q / 100 * len(s)) - 1)]


def primary_outcomes(
    records: Iterable[dict[str, Any]], jobs: Sequence[str]
) -> dict[str, dict[str, bool]]:
    """condition -> job -> fixed in at least 2 of its scored runs."""
    fixed: dict[str, dict[str, int]] = {}
    for r in records:
        if r["job_id"] in jobs:
            fixed.setdefault(r["condition"], {}).setdefault(r["job_id"], 0)
            fixed[r["condition"]][r["job_id"]] += bool(r["fixed"])
    return {c: {j: per.get(j, 0) >= 2 for j in jobs} for c, per in fixed.items()}


def analysis_prefix(schedule: dict[str, Any], scored: set[tuple[str, str, int]]) -> list[int]:
    """The largest prefix of blocks in which every (job, condition, run_idx) has a scored attempt."""
    out: list[int] = []
    for b in schedule["blocks"]:
        if not all(tuple(raw) in scored for raw in b["order"]):
            break
        out.append(b["block"])
    return out
