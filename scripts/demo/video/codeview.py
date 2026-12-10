"""Render a repo file as it is on disk, with real line numbers and highlighted ranges, to HTML
for an Edge shot (demo video). Ranges are found by anchor text at run time; a missing anchor
aborts rather than highlighting the wrong lines."""

from __future__ import annotations

import re
from pathlib import Path

from common import OUT, ROOT, Abort

CODE_DIR = OUT / "code"
CSS_EXTRA = """
body { background:#0d1117; margin:0; padding:28px 36px; font-family:'Cascadia Mono',Consolas,monospace; }
h1 { color:#e6edf3; font:600 22px 'Segoe UI',sans-serif; margin:0 0 14px; }
h1 span { color:#8b949e; font-weight:400; }
.highlight pre, .linenos pre { font-size:17px; line-height:1.45; }
td.linenos { color:#6e7681; padding-right:14px; user-select:none; }
.hll { background:rgba(245,158,11,.22) !important; display:block; }
"""


def find_range(
    lines: list[str], start: str, end: str | None, *, end_inclusive: bool = True
) -> tuple[int, int]:
    """1-based inclusive line range from the first line matching `start` (regex) to the next line
    matching `end` (or the last line)."""
    s = next((i for i, ln in enumerate(lines) if re.search(start, ln)), None)
    if s is None:
        raise Abort(f"anchor {start!r} not found")
    if end is None:
        return s + 1, len(lines)
    e = next((i for i in range(s + 1, len(lines)) if re.search(end, lines[i])), None)
    if e is None:
        raise Abort(f"end anchor {end!r} not found after line {s + 1}")
    return s + 1, (e + 1 if end_inclusive else e)


# name -> (path, start anchor, end anchor, end inclusive, title)
VIEWS: dict[str, tuple[str, str, str | None, bool, str]] = {
    "code_command_policy": ("src/cifixer/executor/command_policy.py", r"^_SHELL_TOKENS = frozenset",
                            r'return "refused:not_allowlisted"', True, "command allowlist"),
    "code_policy_yaml": ("deploy/openshell/policy.yaml", r"^filesystem_policy:", None, True,
                         "OpenShell sandbox policy"),
    "code_harness": ("evals/harness.py", r"^def run_block\(", r"^class RealDeps", False,
                     "evaluation harness"),
    "code_readme_c2c": ("README.md", r"^## Capability-to-Code Map", r"^## ", False,
                        "Capability-to-Code Map"),
}  # fmt: skip


def render(name: str) -> tuple[Path, tuple[int, int]]:
    from pygments import highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import get_lexer_for_filename

    rel, start, end, incl, title = VIEWS[name]
    src = (ROOT / rel).read_text(encoding="utf-8")
    lines = src.splitlines()
    rng = find_range(lines, start, end, end_inclusive=incl)
    if name == "code_policy_yaml" and (rng[0] != 7 or len(lines) != 29):
        raise Abort(
            f"policy.yaml changed: filesystem_policy at L{rng[0]}, {len(lines)} lines (runbook: L7, 29)"
        )
    fmt = HtmlFormatter(
        linenos="table", hl_lines=list(range(rng[0], rng[1] + 1)), style="github-dark"
    )
    body = highlight(src, get_lexer_for_filename(rel), fmt)
    html = (
        "<!doctype html><meta charset='utf-8'><title>" + rel + "</title><style>"
        + fmt.get_style_defs(".highlight") + CSS_EXTRA + "</style>"
        + f"<h1>{rel} <span>· {title} · L{rng[0]}-L{rng[1]}</span></h1>" + body
    )  # fmt: skip
    CODE_DIR.mkdir(parents=True, exist_ok=True)
    out = CODE_DIR / f"{name}.html"
    out.write_text(html, encoding="utf-8")
    return out, rng


if __name__ == "__main__":
    for n in VIEWS:
        path, r = render(n)
        print(f"{n}: {VIEWS[n][0]} L{r[0]}-L{r[1]} -> {path}")
