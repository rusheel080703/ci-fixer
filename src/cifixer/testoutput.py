"""Test-output parsing shared by the M1 filter, the executor (verify, P9) and the agent.

Stdlib only, so the sandboxed agent can import it without Docker. Moved here from
`executor/verify.py` in M3 (unchanged); `executor/verify.py` and `benchmark/m1_filter.py`
re-export it, so the job set, the executor and the agent parse test output the same way.

`parse_failure_signature` turns pytest or unittest output into {(node_id, exception_type)};
`reported_passed` reads verbose runner output for the P9 pass definition (SPEC §5.2).
"""

from __future__ import annotations

import re

Signature = frozenset[tuple[str, str]]

_EXC = r"(?:\w+\.)*[A-Z]\w*"
_SUMMARY_LINE = re.compile(rf"^(?:FAILED|ERROR) (.+?)(?: - ({_EXC})(?::.*)?)?$")
_SECTION_HEADER = re.compile(r"^_+ (.+?) _+$")
_LOCATION = re.compile(r"^(\S+?\.py):(\d+):(?: (.*))?$")
_E_LINE = re.compile(rf"^E\s+({_EXC})(?::|$)")
_UNITTEST_HEADER = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)")
_TRACEBACK_EXC = re.compile(rf"^({_EXC})(?::|$)")
_SECTION_PREFIXES = ("ERROR at setup of ", "ERROR at teardown of ")


def to_node_id(raw: str) -> str:
    """unittest dotted ids -> pytest node ids; pytest ids pass through.

    The class is the first segment starting with an uppercase letter; the module is everything
    before it, the test everything after.
    """
    if "::" in raw or raw.endswith(".py"):
        return raw
    parts = raw.split(".")
    idx = next((i for i, p in enumerate(parts) if p[:1].isupper()), len(parts) - 1)
    return "/".join(parts[:idx]) + ".py::" + "::".join(parts[idx:])


def node_file(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def _section_node_id(name: str, file: str) -> str:
    base, bracket, params = name.partition("[")
    return f"{file}::{base.replace('.', '::')}{bracket}{params}"


def _pytest_sections(lines: list[str]) -> dict[str, tuple[str, str]]:
    """Failure/error sections -> {node_id: (node_id, exception)}."""
    found: dict[str, tuple[str, str]] = {}
    i = 0
    while i < len(lines):
        m = _SECTION_HEADER.match(lines[i])
        if not m or set(m.group(1)) <= {"_", " "}:
            i += 1
            continue
        name = m.group(1)
        body: list[str] = []
        i += 1
        while i < len(lines) and not lines[i].startswith("="):
            h = _SECTION_HEADER.match(lines[i])
            if h and not set(h.group(1)) <= {"_", " "}:
                break
            body.append(lines[i])
            i += 1
        locations = [lm for lm in (_LOCATION.match(b) for b in body) if lm]
        exc = next(
            (lm.group(3) for lm in reversed(locations) if re.fullmatch(_EXC, lm.group(3) or "")),
            None,
        )
        if exc is None:
            exc = next((em.group(1) for em in (_E_LINE.match(b) for b in body) if em), "Unknown")
        for prefix in _SECTION_PREFIXES:
            name = name.removeprefix(prefix)
        if name.startswith("ERROR collecting "):
            node = name.removeprefix("ERROR collecting ")
        elif locations:
            node = _section_node_id(name, locations[0].group(1))
        else:
            continue
        found[node] = (node, exc)
    return found


def _pytest_summary(lines: list[str]) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    in_summary = False
    for line in lines:
        if "short test summary info" in line:
            in_summary = True
            continue
        if in_summary:
            if line.startswith("="):
                break
            m = _SUMMARY_LINE.match(line)
            if m:
                node, exc = m.group(1), m.group(2)
                if exc is None and " - " in node:
                    # Truncated message ("- AttributeErr..."): not an exception name, drop it.
                    node = node.rsplit(" - ", 1)[0]
                out.append((node, exc))
    return out


def _unittest_blocks(lines: list[str]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for i, line in enumerate(lines):
        m = _UNITTEST_HEADER.match(line)
        if not m:
            continue
        test, dotted = m.group(1), m.group(2)
        if dotted.rsplit(".", 1)[-1] == test:  # Python 3.11+ repeats the test name
            dotted = dotted.rsplit(".", 1)[0]
        exc = "Unknown"
        for body in lines[i + 1 :]:
            if body.startswith(("=" * 10, "-" * 10)) and exc != "Unknown":
                break
            em = _TRACEBACK_EXC.match(body)
            if em:
                exc = em.group(1)
        found.add((to_node_id(f"{dotted}.{test}"), exc))
    return found


def parse_failure_signature(output: str) -> Signature:
    lines = output.replace("\r\n", "\n").split("\n")
    sections = _pytest_sections(lines)
    summary = _pytest_summary(lines)
    if summary:
        result = set()
        for node, exc in summary:
            if exc is None:
                exc = sections.get(node, (node, "Unknown"))[1]
            result.add((node, exc))
        return frozenset(result)
    if sections:
        return frozenset(sections.values())
    return frozenset(_unittest_blocks(lines))


EXCERPT_CHARS = 1500


def _pytest_section_text(lines: list[str], test_id: str) -> str | None:
    for i, line in enumerate(lines):
        m = _SECTION_HEADER.match(line)
        if not m or set(m.group(1)) <= {"_", " "}:
            continue
        end = i + 1
        while end < len(lines) and not lines[end].startswith("="):
            h = _SECTION_HEADER.match(lines[end])
            if h and not set(h.group(1)) <= {"_", " "}:
                break
            end += 1
        body = lines[i + 1 : end]
        loc = next((lm for lm in (_LOCATION.match(b) for b in body) if lm), None)
        name = m.group(1)
        for prefix in _SECTION_PREFIXES:
            name = name.removeprefix(prefix)
        if loc and _section_node_id(name, loc.group(1)) == test_id:
            return "\n".join(lines[i:end]).strip()
    return None


def _unittest_block_text(lines: list[str], test_id: str) -> str | None:
    for i, line in enumerate(lines):
        m = _UNITTEST_HEADER.match(line)
        if not m:
            continue
        test, dotted = m.group(1), m.group(2)
        if dotted.rsplit(".", 1)[-1] == test:
            dotted = dotted.rsplit(".", 1)[0]
        if to_node_id(f"{dotted}.{test}") != test_id:
            continue
        end = i + 1
        if end < len(lines) and lines[end].startswith("-" * 10):
            end += 1  # the separator right under the header
        while end < len(lines) and not lines[end].startswith(("=" * 10, "-" * 10)):
            end += 1
        return "\n".join(lines[i:end]).strip()
    return None


def failure_excerpt(output: str, test_id: str, max_chars: int = EXCERPT_CHARS) -> str | None:
    """The pytest failure section or unittest FAIL/ERROR block for `test_id`, its last `max_chars`
    characters (the exception is at the end), or None when the output has no block for it (M3c)."""
    lines = output.replace("\r\n", "\n").split("\n")
    text = _pytest_section_text(lines, test_id) or _unittest_block_text(lines, test_id)
    if text is None:
        return None
    return text[-max_chars:]


# ---- reported test status (P9 pass definition) --------------------------------------------------
# A provided test passes only if the verbose runner output reports it as passed (pytest `PASSED`,
# unittest `ok`) and reports nothing else for it. Skipped, xfail, xpass, expected failure and
# unexpected success are not passes. Code under test can print a forged status line, but it cannot
# remove the runner's real one, so any non-pass report wins.

_PYTEST_STATUS = re.compile(
    r"^(\S.*?::.+?)(?: <- \S+)? (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"
)
_UNITTEST_TEST = re.compile(r"^(\w+) \(([\w.]+)\)(.*)$")
_UNITTEST_STATUSES = ("ok", "FAIL", "ERROR", "skipped", "expected failure", "unexpected success")


def _unittest_status(text: str) -> str | None:
    text = text.strip()
    return next((st for st in _UNITTEST_STATUSES if text == st or text.startswith(st + " ")), None)


def _test_reports(output: str) -> dict[str, list[str]]:
    lines = output.replace("\r\n", "\n").split("\n")
    reports: dict[str, list[str]] = {}
    for i, line in enumerate(lines):
        pm = _PYTEST_STATUS.match(line)
        if pm:
            reports.setdefault(pm.group(1), []).append(
                "passed" if pm.group(2) == "PASSED" else "other"
            )
            continue
        um = _UNITTEST_TEST.match(line)
        if not um:
            continue
        test, dotted, rest = um.groups()
        if dotted.rsplit(".", 1)[-1] == test:  # Python 3.11+ repeats the test name
            dotted = dotted.rsplit(".", 1)[0]
        status = None
        if " ... " in rest or rest.endswith(" ..."):
            status = _unittest_status(rest.split(" ...", 1)[1])
            # Log lines from the test can sit between "... " and the status: look further down.
            for later in lines[i + 1 : i + 50] if status is None else []:
                if _UNITTEST_TEST.match(later):
                    break
                status = _unittest_status(later.rsplit(" ... ", 1)[-1])
                if status is not None:
                    break
        node = to_node_id(f"{dotted}.{test}")
        reports.setdefault(node, []).append("passed" if status == "ok" else "other")
    return reports


def reported_passed(output: str) -> set[str]:
    """Node ids the runner reported as passed, with no other status reported for them."""
    return {t for t, rs in _test_reports(output).items() if rs and all(r == "passed" for r in rs)}
