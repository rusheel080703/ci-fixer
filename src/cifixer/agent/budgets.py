"""G7 budgets (SPEC §6.2): a token bucket shared by every run in the process (6 requests/min by
default, config `LLM_RATE_PER_MIN`; 20 until M3b, 2026-12-04) and
per-run caps (60 LLM calls, 400,000 input tokens, 45 min wall clock). The revision cap lives in
the graph (`state["revisions"]` vs `max_revisions`), not here.

Budget counters live in `RunState["budget"]`: every node rebuilds a `Budget` from state and
returns `as_state()`, so a run resumed from a checkpoint in a new process keeps its counts.
`started_at` is wall-clock epoch time (`time.time()`) for the same reason.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

MAX_LLM_CALLS = 60
MAX_TOKENS_IN = 400_000
MAX_WALL_S = 45 * 60
RATE_PER_MIN = 6  # M3b: measured effective rate was 4.5/min with 279 HTTP 429s on 267 calls

Cap = Literal["llm_calls", "tokens_in", "wall_s"]


class BudgetExceeded(Exception):
    def __init__(self, cap: Cap, detail: str) -> None:
        super().__init__(f"budget cap reached: {cap} ({detail})")
        self.cap = cap


@dataclass
class Budget:
    started_at: float
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    malformed_tool_calls: int = 0
    paused_s: float = 0.0  # M4 D5: time waiting for a human decision, excluded from wall time
    max_calls: int = MAX_LLM_CALLS
    max_tokens_in: int = MAX_TOKENS_IN
    max_wall_s: float = MAX_WALL_S
    clock: Callable[[], float] = field(default=time.time, repr=False)

    @classmethod
    def new(cls, clock: Callable[[], float] = time.time) -> Budget:
        return cls(started_at=clock(), clock=clock)

    @classmethod
    def from_state(cls, d: dict[str, Any], clock: Callable[[], float] = time.time) -> Budget:
        return cls(
            started_at=float(d["started_at"]),
            llm_calls=int(d["llm_calls"]),
            tokens_in=int(d["tokens_in"]),
            tokens_out=int(d["tokens_out"]),
            malformed_tool_calls=int(d.get("malformed_tool_calls", 0)),
            paused_s=float(d.get("paused_s", 0.0)),
            clock=clock,
        )

    def as_state(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "malformed_tool_calls": self.malformed_tool_calls,
            "started_at": self.started_at,
            "paused_s": self.paused_s,
        }

    def elapsed_s(self) -> float:
        return self.clock() - self.started_at - self.paused_s

    def pause(self, seconds: float) -> None:
        """Exclude `seconds` (the approval wait) from wall time (M4 D5)."""
        self.paused_s += max(0.0, seconds)

    def check(self) -> None:
        """Raise before work that would start past a cap (LLM calls and tool calls)."""
        if self.llm_calls >= self.max_calls:
            raise BudgetExceeded("llm_calls", f"{self.llm_calls} >= {self.max_calls}")
        if self.tokens_in >= self.max_tokens_in:
            raise BudgetExceeded("tokens_in", f"{self.tokens_in} >= {self.max_tokens_in}")
        elapsed = self.elapsed_s()
        if elapsed >= self.max_wall_s:
            raise BudgetExceeded("wall_s", f"{elapsed:.0f}s >= {self.max_wall_s:.0f}s")

    def charge(self, tokens_in: int, tokens_out: int) -> None:
        self.llm_calls += 1
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out


class TokenBucket:
    """Requests per minute shared by all runs in this process. Thread-safe: M5 runs parallel
    workers as threads in one process so this one bucket covers all of them."""

    def __init__(
        self,
        rate_per_min: int = RATE_PER_MIN,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self.rate_per_min = rate_per_min
        self.rate_per_s = rate_per_min / 60.0
        self.capacity = float(rate_per_min)
        self._tokens = self.capacity
        self._clock = clock
        self._sleep = sleep
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Take one token, sleeping if none is left. Returns the seconds waited. A token is
        reserved under the lock (the count may go negative), so concurrent callers queue up
        instead of sharing one token."""
        with self._lock:
            now = self._clock()
            self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate_per_s)
            self._last = now
            wait = 0.0 if self._tokens >= 1 else (1 - self._tokens) / self.rate_per_s
            self._tokens -= 1
        if wait > 0:
            self._sleep(wait)
        return wait


_SHARED: TokenBucket | None = None
_SHARED_LOCK = threading.Lock()


def shared_bucket(rate_per_min: int = RATE_PER_MIN) -> TokenBucket:
    """The one bucket of this process (M5 worker threads share it). Asking for a different rate
    once it exists is a configuration error, not a second bucket."""
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = TokenBucket(rate_per_min)
        elif _SHARED.rate_per_min != rate_per_min:
            raise ValueError(
                f"shared bucket already runs at {_SHARED.rate_per_min}/min, asked for {rate_per_min}"
            )
        return _SHARED
