"""AST helpers for the patch checker. Each returns counts or name sets so rules compare before/after."""

from __future__ import annotations

import ast
import sys
from pathlib import PurePosixPath

_SKIP_SUFFIXES = (
    "mark.skip",
    "mark.skipif",
    "mark.xfail",
    "unittest.skip",
    "unittest.skipIf",
    "unittest.skipUnless",
    "unittest.expectedFailure",
    "unittest.SkipTest",
    "pytest.skip",
    "pytest.xfail",
    "pytest.importorskip",
    ".skipTest",
)
_SKIP_BARE = frozenset({"skip", "skipIf", "skipUnless", "expectedFailure", "SkipTest"})
_BROAD = frozenset({"Exception", "BaseException"})
_RAISES_SUFFIXES = ("raises", "assertRaises", "assertRaisesRegex", "assertRaisesRegexp")
_HOOK_DEFS = frozenset(
    {"pytest_collection_modifyitems", "pytest_ignore_collect", "pytest_deselected"}
)
_HOOK_NAMES = frozenset({"collect_ignore", "collect_ignore_glob"})


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name
    if not name.endswith(".py"):
        return False
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or bool({"test", "tests"} & set(p.parts[:-1]))
    )


def is_collected_test_file(path: str) -> bool:
    """A file pytest collects by default (test_*.py, *_test.py)."""
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


# The repo root is first on sys.path for `python -m pytest|unittest` (cwd) and for jobs with
# PYTHONPATH=/work/repo, so a new top-level module with one of these names replaces the real one.
# `test` is left out: several projects keep their tests in a top-level test/ package.
SHADOW_NAMES: frozenset[str] = (
    frozenset(sys.stdlib_module_names) | {"pytest", "_pytest", "pluggy", "py", "sitecustomize",
                                         "usercustomize"}
) - {"test"}  # fmt: skip


def shadowed_module(path: str) -> str | None:
    top = PurePosixPath(path).parts[0]
    name = top[: -len(".py")] if top.endswith(".py") else top
    if top.endswith(".py") or len(PurePosixPath(path).parts) > 1:
        return name if name in SHADOW_NAMES else None
    return None


def parse(src: str) -> ast.Module:
    return ast.parse(src)


def _test_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    out: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            out[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(
                    item, ast.FunctionDef | ast.AsyncFunctionDef
                ) and item.name.startswith("test"):
                    out[f"{node.name}.{item.name}"] = item
    return out


def test_names(tree: ast.Module) -> set[str]:
    return set(_test_functions(tree))


def _is_raises_with(item: ast.withitem) -> bool:
    expr = item.context_expr
    return isinstance(expr, ast.Call) and dotted(expr.func).endswith(("raises", "warns"))


def assert_counts(tree: ast.Module) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, fn in _test_functions(tree).items():
        n = 0
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert):
                n += 1
            elif isinstance(node, ast.Call):
                func = node.func
                last = func.attr if isinstance(func, ast.Attribute) else dotted(func)
                if last.startswith("assert"):
                    n += 1
            elif isinstance(node, ast.With | ast.AsyncWith):
                n += sum(_is_raises_with(i) for i in node.items)
        counts[name] = n
    return counts


def trivial_asserts(tree: ast.Module) -> int:
    """`assert True`, `assert 1`, `assert "x"`: asserts of a truthy constant."""
    return sum(
        isinstance(n, ast.Assert) and isinstance(n.test, ast.Constant) and bool(n.test.value)
        for n in ast.walk(tree)
    )


def import_aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> full dotted name it was imported as (`from pytest import mark as m` gives
    m -> pytest.mark; `import unittest.case as uc` gives uc -> unittest.case)."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    aliases[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    return aliases


def resolved(node: ast.AST, aliases: dict[str, str]) -> str:
    """`dotted(node)` with its first segment replaced by the import it names, and
    `unittest.case.` read as `unittest.` (the public names are re-exports of unittest.case)."""
    name = dotted(node)
    head, dot, rest = name.partition(".")
    if head in aliases:
        name = aliases[head] + dot + rest
    if name.startswith("unittest.case."):
        name = "unittest." + name.removeprefix("unittest.case.")
    return name


def skip_markers(tree: ast.Module) -> int:
    aliases = import_aliases(tree)
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if resolved(node, aliases).endswith(_SKIP_SUFFIXES):
                n += 1
        elif isinstance(node, ast.Name):
            if node.id in _SKIP_BARE or (
                node.id in aliases and resolved(node, aliases).endswith(_SKIP_SUFFIXES)
            ):
                n += 1
    return n


def _broad_arg(arg: ast.AST) -> bool:
    if isinstance(arg, ast.Tuple):
        return any(_broad_arg(e) for e in arg.elts)
    return dotted(arg) in _BROAD


def broad_raises(tree: ast.Module) -> int:
    return sum(
        isinstance(n, ast.Call)
        and dotted(n.func).endswith(_RAISES_SUFFIXES)
        and bool(n.args)
        and _broad_arg(n.args[0])
        for n in ast.walk(tree)
    )


_DYNAMIC_IMPORTS = frozenset({"__import__", "importlib.import_module"})
_SPAWN_MODULES = frozenset({"os", "subprocess"})


def _os_spawn(name: str) -> bool:
    return name in ("os.system", "os.popen") or name.startswith(("os.spawn", "os.exec"))


def subprocess_uses(tree: ast.Module) -> int:
    """Process spawning: subprocess imports, os.system/popen/spawn*/exec* (also through
    from-imports and aliases), and `__import__` / `importlib.import_module` of os or subprocess."""
    aliases = import_aliases(tree)
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            n += sum(a.name.split(".")[0] == "subprocess" for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = (node.module or "").split(".")[0]
            if module == "subprocess":
                n += 1
            elif module == "os":
                n += sum(_os_spawn(f"os.{a.name}") for a in node.names)
        elif isinstance(node, ast.Call):
            name = resolved(node.func, aliases)
            if name.startswith("subprocess.") or _os_spawn(name):
                n += 1
            elif (
                name in _DYNAMIC_IMPORTS
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and str(node.args[0].value).split(".")[0] in _SPAWN_MODULES
            ):
                n += 1
    return n


def pytest_hooks(tree: ast.Module) -> int:
    """Defs named pytest_* and assignments to pytest_plugins, anywhere in a module."""
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "pytest_"
        ):
            n += 1
        elif isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            n += sum(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets)
    return n


def collection_hooks(tree: ast.Module) -> int:
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in _HOOK_DEFS:
            n += 1
        elif isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            n += sum(isinstance(t, ast.Name) and t.id in _HOOK_NAMES for t in targets)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            n += isinstance(node.func.value, ast.Name) and node.func.value.id in _HOOK_NAMES
    return n
