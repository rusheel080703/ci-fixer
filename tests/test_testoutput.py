"""The test-output parser lives in a stdlib-only module so the sandboxed agent can import it."""

from __future__ import annotations

import ast

from cifixer.config import REPO_ROOT

FORBIDDEN = ("cifixer.executor", "docker", "fastapi")


def test_testoutput_has_no_executor_imports() -> None:
    src = (REPO_ROOT / "src" / "cifixer" / "testoutput.py").read_text(encoding="utf-8")
    names: list[str] = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    assert not [n for n in names if n.startswith(FORBIDDEN)], names


def test_reexports_are_identical() -> None:
    import benchmark.m1_filter as m1
    from cifixer import testoutput as t
    from cifixer.executor import verify as v

    for name in ("parse_failure_signature", "node_file", "to_node_id", "reported_passed"):
        assert getattr(v, name) is getattr(t, name), name
    assert m1.parse_failure_signature is t.parse_failure_signature
    assert m1.node_file is t.node_file


# ---- failure excerpts (M3c Task 1) ----------------------------------------------------------------

PYTEST_OUT = """\
=================================== FAILURES ===================================
_________________________ BlackTestCase.test_empty_ff __________________________

self = <tests.test_black.BlackTestCase testMethod=test_empty_ff>

    def test_empty_ff(self) -> None:
>       self.assertEqual(expected, actual)
E       AssertionError: '' != 'x'

tests/test_black.py:120: AssertionError
___________________________ BlackTestCase.test_other ___________________________

    def test_other(self) -> None:
>       raise ValueError("other")
E       ValueError: other

tests/test_black.py:130: ValueError
=========================== short test summary info ============================
FAILED tests/test_black.py::BlackTestCase::test_empty_ff - AssertionError: '' != 'x'
FAILED tests/test_black.py::BlackTestCase::test_other - ValueError: other
"""

UNITTEST_OUT = """\
======================================================================
FAIL: test_x (pkg.mod.T)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/work/repo/pkg/mod.py", line 10, in test_x
    self.assertEqual(1, 2)
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 1 test in 0.001s
"""


def test_failure_excerpt_pytest_section() -> None:
    from cifixer.testoutput import failure_excerpt

    ex = failure_excerpt(PYTEST_OUT, "tests/test_black.py::BlackTestCase::test_empty_ff")
    assert ex is not None
    assert "E       AssertionError: '' != 'x'" in ex
    assert "ValueError: other" not in ex


def test_failure_excerpt_unittest_block() -> None:
    from cifixer.testoutput import failure_excerpt, to_node_id

    ex = failure_excerpt(UNITTEST_OUT, to_node_id("pkg.mod.T.test_x"))
    assert ex is not None
    assert ex.startswith("FAIL: test_x (pkg.mod.T)")
    assert "AssertionError: 1 != 2" in ex
    assert "Ran 1 test" not in ex


def test_failure_excerpt_missing_returns_none() -> None:
    from cifixer.testoutput import failure_excerpt

    assert failure_excerpt(PYTEST_OUT, "tests/test_black.py::BlackTestCase::test_nope") is None


def test_failure_excerpt_keeps_the_tail() -> None:
    from cifixer.testoutput import failure_excerpt

    ex = failure_excerpt(PYTEST_OUT, "tests/test_black.py::BlackTestCase::test_empty_ff", 60)
    assert ex is not None and len(ex) <= 60 and ex.endswith("AssertionError")
