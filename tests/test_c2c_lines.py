"""scripts/c2c_lines.py (SPEC §11, CLAUDE.md §1.9): Capability-to-Code Map line ranges come from the
AST, never typed by hand."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO

_spec = importlib.util.spec_from_file_location("c2c_lines", REPO / "scripts/c2c_lines.py")
assert _spec and _spec.loader
c2c = importlib.util.module_from_spec(_spec)
sys.modules["c2c_lines"] = c2c
_spec.loader.exec_module(c2c)

SRC = '''import x


@decorator
def top(a):
    return a


class Box:
    """doc"""

    @property
    def size(self):
        return 1

    def other(self):
        pass
'''


def test_symbol_range_function_with_decorator(tmp_path: Path) -> None:
    p = tmp_path / "m.py"
    p.write_text(SRC, encoding="utf-8")
    assert c2c.symbol_range(p, "top") == (4, 6)


def test_symbol_range_class_and_method(tmp_path: Path) -> None:
    p = tmp_path / "m.py"
    p.write_text(SRC, encoding="utf-8")
    assert c2c.symbol_range(p, "Box") == (9, 17)
    assert c2c.symbol_range(p, "Box.size") == (12, 14)
    assert c2c.symbol_range(p, "Box.other") == (16, 17)


def test_missing_symbol_raises(tmp_path: Path) -> None:
    p = tmp_path / "m.py"
    p.write_text(SRC, encoding="utf-8")
    with pytest.raises(c2c.SymbolNotFound, match="Box.nope"):
        c2c.symbol_range(p, "Box.nope")


def test_non_python_file_is_whole_file(tmp_path: Path) -> None:
    p = tmp_path / "policy.yaml"
    p.write_text("a: 1\nb: 2\nc: 3\n", encoding="utf-8")
    assert c2c.file_range(p) == (1, 3)


def test_every_built_entry_resolves() -> None:
    rows = c2c.resolve(REPO)
    missing = [
        (r.category, ref) for r in rows for ref, rng in r.refs if rng is None and not ref.pending
    ]
    assert missing == []
    assert len(rows) == len(c2c.MAP) >= 11


def test_render_uses_template_columns() -> None:
    md = c2c.render(c2c.resolve(REPO))
    header = md.splitlines()[0]
    assert header == ("| Category | Claimed Feature / Guardrail / Eval | Source File(s) & Line Numbers "
                      "| Key Class / Function | Notes / Scope |")  # fmt: skip
    assert "src/cifixer/executor/shell.py (L" in md and "ShellSession.exec()" in md
    assert "not built yet" in md or all(not ref.pending for r in c2c.MAP for ref in r.refs)


def test_ranges_use_real_line_numbers() -> None:
    rows = {r.category: r for r in c2c.resolve(REPO)}
    ref, (a, b) = next(
        (ref, rng) for ref, rng in rows["Guardrail 2"].refs if ref.symbol == "evaluate_command"
    )
    lines = (REPO / ref.path).read_text(encoding="utf-8").splitlines()
    assert lines[a - 1].startswith("def evaluate_command(") and a < b <= len(lines)


CONST_SRC = """import re
LIMITS: dict[str, object] = {
    "network_mode": "none",
}
PATTERNS = {
    "a": re.compile("a"),
}


def _private(x):
    return x
"""


def test_symbol_range_module_constant(tmp_path: Path) -> None:
    """Annotated and plain module-level assignments resolve (G3_LIMITS, PATTERNS)."""
    p = tmp_path / "m.py"
    p.write_text(CONST_SRC, encoding="utf-8")
    assert c2c.symbol_range(p, "LIMITS") == (2, 4)
    assert c2c.symbol_range(p, "PATTERNS") == (5, 7)


def test_private_function_and_constant_rendering() -> None:
    assert c2c._symbol("_private") == "_private()"
    assert c2c._symbol("ShellSession._exec") == "ShellSession._exec()"
    assert c2c._symbol("G3_LIMITS") == "G3_LIMITS"
    assert c2c._symbol("TelegramBot") == "TelegramBot"
