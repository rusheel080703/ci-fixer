"""The four M5 conditions (SPEC §10.1) and the schedule key. B1 is dropped (CLAUDE.md §2)."""

from __future__ import annotations

from dataclasses import dataclass

CONDITIONS: tuple[str, ...] = ("B0", "FULL", "A1", "A2")
RUNS = 3
BLOCK_SIZE = 10


@dataclass(frozen=True, order=True)
class RunKey:
    job_id: str
    condition: str
    run_idx: int
