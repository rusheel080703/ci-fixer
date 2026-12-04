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
