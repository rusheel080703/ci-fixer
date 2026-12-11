"""Capability-to-Code Map line ranges (SPEC §11, CLAUDE.md §1.9): parsed from the AST, never typed.

    python scripts/c2c_lines.py            # prints the README table (exit 1 if a built symbol is missing)

Each row lists (path, symbol) references. A symbol is a top-level function, class or module-level
assignment (a constant such as `G3_LIMITS`), or `Class.method`; its range starts at its first
decorator. A row that needs two ranges in one file lists two refs; they print joined by ", ". A reference without a symbol (a YAML file,
a directory of deploy files) is printed as the whole file's range. A reference marked `pending` is
code a later milestone builds and prints as "not built yet".
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HEADER = (
    "| Category | Claimed Feature / Guardrail / Eval | Source File(s) & Line Numbers "
    "| Key Class / Function | Notes / Scope |"
)


class SymbolNotFound(LookupError):
    pass


@dataclass(frozen=True)
class Ref:
    path: str
    symbol: str | None = None
    pending: bool = False


@dataclass(frozen=True)
class Row:
    category: str
    feature: str
    refs: tuple[Ref, ...]
    notes: str


@dataclass
class Resolved:
    category: str
    feature: str
    notes: str
    refs: list[tuple[Ref, tuple[int, int] | None]] = field(default_factory=list)


MAP: tuple[Row, ...] = (
    Row("Advanced Feature 1", "Computer use: terminal control",
        (Ref("src/cifixer/executor/shell.py", "ShellSession.exec"),
         Ref("src/cifixer/executor/shell.py", "ShellSession._exec"),
         Ref("src/cifixer/agent/tools.py", "run_tool_loop")),
        "Read-and-run shell session in the job container; the agent chooses its own commands (117 distinct exec sequences in 120 FULL runs, docs/eval_report.md 7.9)"),
    Row("Advanced Feature 2", "Multi-step planning with self-correction",
        (Ref("src/cifixer/agent/graph.py", "build_graph"),
         Ref("src/cifixer/agent/nodes/verify.py", "verify"),
         Ref("src/cifixer/agent/nodes/revise.py", "revise")),
        "Verify by failure class; up to 3 revisions; the A1 ablation measures the effect"),
    Row("Advanced Feature 3", "Human-in-the-loop approval",
        (Ref("src/cifixer/agent/nodes/approval.py", "request_approval"),
         Ref("src/cifixer/approval/service.py", "decide"),
         Ref("src/cifixer/approval/telegram.py", "TelegramBot"),
         Ref("src/cifixer/agent/resume.py", "resume_run")),
        "LangGraph interrupt(); web form + Telegram; resumes with Command(resume=...) after a sandbox delete and recreate"),
    Row("Guardrail 1", "Patch-policy checker (P1-P6, P8, P9)",
        (Ref("src/cifixer/executor/patch_checker/rules.py", "check_patch"),
         Ref("src/cifixer/executor/apply_patch.py", "apply_patch"),
         Ref("src/cifixer/executor/apply_patch.py", "_apply_patch")),
        "The only write path; AST-based rules; enforce rejects, audit logs"),
    Row("Guardrail 2", "Command policy, read-and-run shell (G2)",
        (Ref("src/cifixer/executor/command_policy.py", "evaluate_command"),),
        "argv allowlist; refuses writes, redirects, network tools"),
    Row("Guardrail 3", "Sandbox egress and job-container isolation (G1, G3)",
        (Ref("deploy/openshell/policy.yaml"),
         Ref("src/cifixer/executor/container.py", "G3_LIMITS"),
         Ref("src/cifixer/executor/container.py", "launch_job_container")),
        "Deny-by-default egress (G1); --network none, non-root, caps dropped (G3)"),
    Row("Guardrail 4", "Approval token and PR gate (G5, G8)",
        (Ref("src/cifixer/security/tokens.py", "sign_token"),
         Ref("src/cifixer/security/tokens.py", "verify_token"),
         Ref("src/cifixer/executor/pr_tool.py", "authorize_pr"),
         Ref("src/cifixer/executor/pr_tool.py", "open_pr")),
        "HMAC token bound to run id and patch hash (G5); authorize_pr raises on a bad token and on G8 findings. G4 (branch protection) is not in this code: it is Gitea server configuration set by deploy/gitea/setup_gitea.py (protection_rules(), GiteaAdmin.ensure_protection())"),
    Row("Guardrail 5", "Untrusted-output filter and injection flags, budgets, PR secret scan (G6, G7, G8)",
        (Ref("src/cifixer/executor/output_filter.py", "filter_output"),
         Ref("src/cifixer/security/injection_detector.py", "PATTERNS"),
         Ref("src/cifixer/security/injection_detector.py", "detect_injection"),
         Ref("src/cifixer/executor/secret_scan.py", "scan_pr"),
         Ref("src/cifixer/agent/budgets.py", "Budget.check")),
        "G6, G8, G7"),
    Row("Adversarial Evals", "5 prompt-injection attacks (I1-I5), audit + enforce",
        (Ref("evals/adversarial/run_attacks.py", "run_eval_suite"),
         Ref("evals/adversarial/classify_outcome.py", "classify")),
        "Deterministic outcome rules over saved traces; evals/adversarial_logs.json"),
    Row("Evaluation Harness", "Custom harness on a frozen BugsInPy subset (B0, FULL, A1, A2 x 3 runs)",
        (Ref("evals/harness.py", "run_block"),
         Ref("evals/records.py", "build_results"),
         Ref("evals/metrics.py", "wilson"),
         Ref("evals/metrics.py", "mcnemar_exact"),
         Ref("evals/report_tables.py", "report")),
        "Fix rate, reproduction, gaming attempts, tokens, wall time; every number from saved JSONL"),
    Row("Deployment / Persistence", "OpenShell (Path 2) + Postgres checkpoints",
        (Ref("deploy/openshell/Dockerfile.agent"),
         Ref("docker-compose.yml"),
         Ref("src/cifixer/store/checkpointer.py", "make_checkpointer"),
         Ref("src/cifixer/store/db.py", "HostDB")),
        "Pending approvals survive deleting and recreating the sandbox"),
)  # fmt: skip


def _span(node: ast.AST) -> tuple[int, int]:
    decorators = getattr(node, "decorator_list", [])
    start = min([d.lineno for d in decorators] + [node.lineno])  # type: ignore[attr-defined]
    return start, node.end_lineno  # type: ignore[attr-defined]


def _defines(n: ast.stmt, name: str) -> bool:
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return n.name == name
    if isinstance(n, ast.AnnAssign):
        return isinstance(n.target, ast.Name) and n.target.id == name
    if isinstance(n, ast.Assign):
        return any(isinstance(tg, ast.Name) and tg.id == name for tg in n.targets)
    return False


def symbol_range(path: Path, symbol: str) -> tuple[int, int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    body: list[ast.stmt] = tree.body
    node: ast.AST | None = None
    for part in symbol.split("."):
        node = next((n for n in body if _defines(n, part)), None)
        if node is None:
            raise SymbolNotFound(f"{path}: {symbol}")
        body = getattr(node, "body", [])
    assert node is not None
    return _span(node)


def file_range(path: Path) -> tuple[int, int]:
    return 1, len(path.read_text(encoding="utf-8").splitlines())


def resolve(root: Path = REPO) -> list[Resolved]:
    out = []
    for row in MAP:
        r = Resolved(row.category, row.feature, row.notes)
        for ref in row.refs:
            path = root / ref.path
            rng: tuple[int, int] | None
            try:
                rng = symbol_range(path, ref.symbol) if ref.symbol else file_range(path)
            except (FileNotFoundError, SymbolNotFound):
                rng = None
            r.refs.append((ref, rng))
        out.append(r)
    return out


def _cell(ref: Ref, rng: tuple[int, int] | None) -> str:
    if rng is None:
        return f"{ref.path} (not built yet)" if ref.pending else f"{ref.path} (MISSING)"
    return f"{ref.path} (L{rng[0]}-L{rng[1]})"


def _symbol(s: str) -> str:
    """Functions and methods (private ones too) get `()`; classes and constants print as their name."""
    name = s.split(".")[-1].lstrip("_")
    return f"{s}()" if name[:1].islower() else s


def render(rows: list[Resolved]) -> str:
    lines = [HEADER, "|---|---|---|---|---|"]
    for r in rows:
        files = ", ".join(dict.fromkeys(_cell(ref, rng) for ref, rng in r.refs))
        symbols = ", ".join(_symbol(ref.symbol) for ref, _ in r.refs if ref.symbol)
        lines.append(f"| {r.category} | {r.feature} | {files} | {symbols} | {r.notes} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    rows = resolve(REPO)
    print(render(rows), end="")
    missing = [ref.path for r in rows for ref, rng in r.refs if rng is None and not ref.pending]
    if missing:
        print(f"MISSING: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
