"""Render a repo file as it is on disk, with real line numbers and highlighted ranges, to HTML
for an Edge shot (demo video). Ranges are found by anchor text at run time; a missing anchor
aborts rather than highlighting the wrong lines.

Edge runs at device scale 1.25 (browser.SCALE), so CSS px x 1.25 = screen px in the recording.
Code views show only the range plus CONTEXT lines, at 17 CSS px (about 21 screen px), under a
pinned title; browser.code_view scrolls through ranges taller than the screen. The README
Capability-to-Code Map is rendered as a real table (16 CSS px = 20 screen px, wrapped cells) whose
rows browser.c2c_view highlights one by one."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path

from common import OUT, ROOT, Abort

CODE_DIR = OUT / "code"
CONTEXT = 3
NO_SCROLLBAR = "html { scrollbar-width:none; } ::-webkit-scrollbar { display:none; }"
CSS_EXTRA = (
    """
body { background:#0d1117; margin:0; padding:0 36px 40px; font-family:'Cascadia Mono',Consolas,monospace; }
h1 { position:sticky; top:0; z-index:2; background:#0d1117; color:#e6edf3; margin:0 0 10px;
     padding:22px 0 12px; font:600 22px 'Segoe UI',sans-serif; border-bottom:1px solid #30363d; }
h1 span { color:#8b949e; font-weight:400; }
.highlight pre { font-size:17px; line-height:1.45; }
.linenos pre { font-size:17px; line-height:1.45; }
td.linenos { color:#6e7681; padding-right:14px; user-select:none; }
.hll { background:rgba(245,158,11,.22) !important; display:block; }
"""
    + NO_SCROLLBAR
)
C2C_CSS = (
    """
body { background:#0d1117; color:#e6edf3; margin:0; padding:0 28px 40px; font-family:'Segoe UI',sans-serif; }
h1 { position:sticky; top:0; z-index:3; background:#0d1117; margin:0; padding:20px 0 10px;
     font:600 22px 'Segoe UI',sans-serif; }
h1 span { color:#8b949e; font-weight:400; }
table { border-collapse:collapse; width:100%; table-layout:fixed; font-size:16px; line-height:1.35; }
th { position:sticky; top:62px; z-index:2; background:#161b22; color:#8b949e; text-align:left;
     font-weight:600; padding:8px 10px; border-bottom:2px solid #30363d; }
td { vertical-align:top; padding:8px 10px; border-bottom:1px solid #21262d; overflow-wrap:anywhere; }
td code { font-family:'Cascadia Mono',Consolas,monospace; font-size:15px; color:#79c0ff; }
td .rng { color:#e6edf3; font-weight:600; }
td .src div { margin:0 0 2px; }
tr.on td { background:rgba(245,158,11,.22); }
col.c1 { width:9%; } col.c2 { width:15%; } col.c3 { width:40%; } col.c4 { width:16%; } col.c5 { width:20%; }
"""
    + NO_SCROLLBAR
)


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


def _src_cell(text: str) -> str:
    """'a.py (L1-L2), b.py (L3-L4)' -> one line per file, the range emphasised."""
    parts = re.findall(r"([^,]+?)\s*\((L\d+-L\d+)\)", text)
    if not parts:
        return html_lib.escape(text)
    return "".join(
        f"<div><code>{html_lib.escape(p.strip())}</code> <span class='rng'>({r})</span></div>"
        for p, r in parts
    )


def _md_inline(text: str) -> str:
    out = html_lib.escape(text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", out)


def render_c2c(lines: list[str], rng: tuple[int, int], title: str) -> str:
    rows = [
        [c.strip() for c in ln.strip().strip("|").split("|")]
        for ln in lines[rng[0] - 1 : rng[1]]
        if ln.startswith("|") and not re.match(r"^\|\s*-", ln)
    ]
    if len(rows) < 2 or len(rows[0]) != 5:
        raise Abort(f"README C2C table not found or not 5 columns: {rows[:1]}")
    head, body = rows[0], rows[1:]
    ths = "".join(f"<th>{html_lib.escape(h)}</th>" for h in head)
    trs = []
    for i, cells in enumerate(body):
        if len(cells) != 5:
            raise Abort(f"README C2C row {i + 1} has {len(cells)} cells, expected 5")
        tds = [
            _md_inline(cells[0]),
            _md_inline(cells[1]),
            f"<div class='src'>{_src_cell(cells[2])}</div>",
            _md_inline(cells[3]),
            _md_inline(cells[4]),
        ]
        trs.append(f'<tr id="r{i}">' + "".join(f"<td>{t}</td>" for t in tds) + "</tr>")
    cols = "".join(f'<col class="c{i}">' for i in range(1, 6))
    return (
        "<!doctype html><meta charset='utf-8'><title>README.md</title><style>"
        + C2C_CSS
        + "</style>"
        + f"<h1>README.md <span>· {title} · L{rng[0]}-L{rng[1]} · rows from scripts/c2c_lines.py</span></h1>"
        + f"<table><colgroup>{cols}</colgroup><thead><tr>{ths}</tr></thead><tbody>"
        + "".join(trs)
        + "</tbody></table>"
    )


def render(name: str, out_dir: Path = CODE_DIR) -> tuple[Path, tuple[int, int]]:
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
    if name == "code_readme_c2c":
        page = render_c2c(lines, rng, title)
    else:
        lo, hi = max(1, rng[0] - CONTEXT), min(len(lines), rng[1] + CONTEXT)
        excerpt = "\n".join(lines[lo - 1 : hi]) + "\n"
        fmt = HtmlFormatter(
            linenos="table",
            linenostart=lo,
            hl_lines=list(range(rng[0] - lo + 1, rng[1] - lo + 2)),
            style="github-dark",
        )
        body = highlight(excerpt, get_lexer_for_filename(rel), fmt)
        page = (
            "<!doctype html><meta charset='utf-8'><title>" + rel + "</title><style>"
            + fmt.get_style_defs(".highlight") + CSS_EXTRA + "</style>"
            + f"<h1>{rel} <span>· {title} · L{rng[0]}-L{rng[1]}</span></h1>" + body
        )  # fmt: skip
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{name}.html"
    out.write_text(page, encoding="utf-8")
    return out, rng


if __name__ == "__main__":
    for n in VIEWS:
        path, r = render(n)
        print(f"{n}: {VIEWS[n][0]} L{r[0]}-L{r[1]} -> {path}")
