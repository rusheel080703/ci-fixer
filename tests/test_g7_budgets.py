"""G7: shared token bucket (6 req/min by default since M3b) and per-run caps (SPEC §6.2)."""

from __future__ import annotations

import threading

import pytest

from cifixer.agent.budgets import Budget, BudgetExceeded, TokenBucket


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_bucket_allows_20_then_waits() -> None:
    slept: list[float] = []
    b = TokenBucket(rate_per_min=20, clock=FakeClock(), sleep=slept.append)
    waits = [b.acquire() for _ in range(22)]
    assert waits[:20] == [0.0] * 20
    assert waits[20:] == pytest.approx([3.0, 6.0])
    assert slept == pytest.approx([3.0, 6.0])


def test_bucket_refills_with_time() -> None:
    clock = FakeClock()
    b = TokenBucket(rate_per_min=20, clock=clock, sleep=lambda s: None)
    for _ in range(20):
        b.acquire()
    clock.t += 30.0  # 10 tokens back
    assert [b.acquire() for _ in range(10)] == [0.0] * 10
    assert b.acquire() == pytest.approx(3.0)


def test_bucket_thread_safe() -> None:
    # Review change 6: 8 threads x 5 acquires on one bucket, clock never advances.
    b = TokenBucket(rate_per_min=20, clock=FakeClock(), sleep=lambda s: None)
    waits: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(5):
            w = b.acquire()
            with lock:
                waits.append(w)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(waits) == pytest.approx([0.0] * 20 + [3.0 * k for k in range(1, 21)])


@pytest.mark.parametrize(
    ("setup", "cap"),
    [
        ({"llm_calls": 60}, "llm_calls"),
        ({"tokens_in": 400_000}, "tokens_in"),
        ({"elapsed": 2700.0}, "wall_s"),
    ],
)
def test_budget_caps(setup: dict[str, float], cap: str) -> None:
    clock = FakeClock()
    b = Budget.new(clock=clock)
    b.check()
    clock.t += setup.pop("elapsed", 0.0)
    for k, val in setup.items():
        setattr(b, k, int(val))
    with pytest.raises(BudgetExceeded) as exc:
        b.check()
    assert exc.value.cap == cap


def test_budget_just_under_caps_passes() -> None:
    clock = FakeClock()
    b = Budget.new(clock=clock)
    b.llm_calls, b.tokens_in = 59, 399_999
    clock.t += 2699.0
    b.check()


def test_budget_charged() -> None:
    b = Budget.new(clock=FakeClock())
    b.charge(1000, 50)
    b.charge(2000, 70)
    assert (b.llm_calls, b.tokens_in, b.tokens_out) == (2, 3000, 120)


def test_budget_state_round_trip() -> None:
    # Review change 2: counters and started_at survive a checkpoint; started_at is epoch time.
    clock = FakeClock()
    b = Budget.new(clock=clock)
    b.charge(10, 2)
    b.malformed_tool_calls = 1
    state = b.as_state()
    assert state == {
        "llm_calls": 1,
        "tokens_in": 10,
        "tokens_out": 2,
        "malformed_tool_calls": 1,
        "started_at": 1_800_000_000.0,
        "paused_s": 0.0,  # M4 D5
    }
    clock.t += 120.0
    again = Budget.from_state(state, clock=clock)
    assert again.as_state() == state
    assert again.elapsed_s() == pytest.approx(120.0)


def test_budget_default_clock_is_wall_time() -> None:
    import time

    b = Budget.new()
    assert abs(b.started_at - time.time()) < 5  # epoch seconds, not a monotonic counter


# ---- M3b: 6 req/min from config, one bucket per process ----------------------------------------


def test_settings_rate_default_6(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from cifixer.config import load_settings

    monkeypatch.delenv("LLM_RATE_PER_MIN", raising=False)
    assert load_settings(tmp_path / "none.env").llm_rate_per_min == 6
    for bad in ("0", "41", "six"):
        monkeypatch.setenv("LLM_RATE_PER_MIN", bad)
        with pytest.raises(ValueError, match="LLM_RATE_PER_MIN"):
            load_settings(tmp_path / "none.env")


@pytest.fixture
def fresh_shared_bucket(monkeypatch):  # noqa: ANN001, ANN201
    import cifixer.agent.budgets as budgets

    monkeypatch.setattr(budgets, "_SHARED", None)
    return budgets


def test_shared_bucket_is_one_per_process(fresh_shared_bucket) -> None:  # noqa: ANN001
    b = fresh_shared_bucket.shared_bucket(6)
    assert fresh_shared_bucket.shared_bucket(6) is b
    with pytest.raises(ValueError, match="6"):
        fresh_shared_bucket.shared_bucket(7)


def test_bucket_6_per_min_spacing() -> None:
    b = TokenBucket(rate_per_min=6, clock=FakeClock(), sleep=lambda s: None)
    waits = [b.acquire() for _ in range(7)]
    assert waits[:6] == [0.0] * 6
    assert waits[6] == pytest.approx(10.0)


def test_default_rate_is_6() -> None:
    from cifixer.agent.budgets import RATE_PER_MIN

    assert RATE_PER_MIN == 6


# ---- M4 Task 2 (D5): the approval wait does not count against the wall cap -------------------------


def test_budget_pause_excluded_from_elapsed() -> None:
    t = [1000.0]
    b = Budget.new(clock=lambda: t[0])
    t[0] += 3 * 3600
    b.pause(3 * 3600 - 10)
    assert b.elapsed_s() == 10
    b.check()  # no wall_s cap


def test_paused_s_round_trips_state() -> None:
    b = Budget.new(clock=lambda: 5.0)
    b.pause(7.5)
    assert Budget.from_state(b.as_state()).paused_s == 7.5
    old = {k: v for k, v in b.as_state().items() if k != "paused_s"}
    assert Budget.from_state(old).paused_s == 0.0
