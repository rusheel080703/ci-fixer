"""M3c Task 6: the round driver writes each series to its own directories."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("m3b_round", REPO / "scripts/m3b_round.py")
assert _spec and _spec.loader
rnd = importlib.util.module_from_spec(_spec)
sys.modules["m3b_round"] = rnd
_spec.loader.exec_module(rnd)


def test_round_paths_per_series() -> None:
    out_dir, raw, log = rnd.round_paths("m3c", 1)
    assert out_dir == REPO / "evals" / "traces" / "m3c" / "r1"
    assert raw == REPO / "data" / "m3c" / "r1_raw"
    assert log == REPO / "data" / "m3c" / "r1.log"


def test_parse_args_default_series_is_m3b() -> None:
    assert rnd.parse_args(["2"]) == ("m3b", 2, [])
    assert rnd.parse_args(["--series", "m3c", "1", "bugsinpy:tqdm-2"]) == (
        "m3c",
        1,
        ["bugsinpy:tqdm-2"],
    )
