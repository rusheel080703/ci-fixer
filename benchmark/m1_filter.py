"""M1 steps 3-6: offline, stability, runtime and fix-validation filter, plus the gate (SPEC §9).

For each built image (data/m1/builds.jsonl, ok rows):
  3/4. buggy version: the failing command fails 3/3 with --network none, with an identical,
       non-empty failure signature whose tests all live in the bug's test files;
  5.   median buggy runtime <= 600 s;
  6.   fixed version (bug_patch.txt applied with git apply, re-checked through the executor in
       M2): the failing command passes 3/3; the bug's test files are run once on the fixed
       version to record baseline_failures_on_fixed.

Usage:
    python -m benchmark.m1_filter run [--only JOB_ID ...] [--keep-rejected-images]
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shlex
import statistics
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from benchmark.m1_build_images import DATA_DIR, Runner, load_results, pending_jobs, run_argv
from benchmark.m1_metadata_count import (
    DEFAULT_OUT,
    DEFAULT_ROOT,
    MAX_FIX_FILES,
    MAX_FIX_LINES,
    REPO_ROOT,
    BugMeta,
    load_bug,
    update_funnel_section,
)
from cifixer.executor.container import exec_argv
from cifixer.schemas import FailureSignature, Filters, HumanFix, Job, JobManifest, Selection

Signature = frozenset[tuple[str, str]]

FILTER_LOG = DATA_DIR / "filter.jsonl"
OUTPUT_TAIL_CHARS = 4000
CONTAINER_LIMITS = ["--network", "none", "--user", "1500:1500", "--memory", "2g", "--cpus", "2"]
CONTAINER_LIMITS += ["--pids-limit", "512"]
REJECT_ORDER = (
    "buggy_passes",
    "wrong_reason",
    "unstable_signature",
    "too_slow",
    "patch_does_not_apply",
    "fixed_fails",
)
FUNNEL_STEPS = (
    "buggy_fails_offline",
    "fails_in_bug_test_files",
    "stable_3_of_3",
    "runtime_le_max",
    "human_fix_applies",
    "fixed_passes_3_of_3",
)

# ---- failure signatures -------------------------------------------------------------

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


# ---- running a version in a job container ------------------------------------------------


@dataclass
class RunResult:
    passed: bool
    exit_codes: list[int]
    signature: Signature
    seconds: float
    output_tail: str
    patch_applied: bool | None = None


def run_version(
    image: str,
    commands: tuple[tuple[str, ...], ...],
    fixed: bool,
    timeout_s: int = 1200,
    runner: Runner = run_argv,
) -> RunResult:
    start = runner(["docker", "run", "-d", *CONTAINER_LIMITS, image, "sleep", "infinity"], 120)
    if start.returncode != 0:
        raise RuntimeError(f"docker run failed for {image}: {start.stderr.strip()}")
    cid = start.stdout.strip()
    codes: list[int] = []
    output = ""
    seconds = 0.0
    patch_applied: bool | None = None
    try:
        if fixed:
            applied = runner(
                exec_argv(cid, ["git", "apply", "/work/bugsinpy/bug_patch.txt"]),
                120,
            )
            patch_applied = applied.returncode == 0
            if not patch_applied:
                tail = (applied.stdout + applied.stderr)[-OUTPUT_TAIL_CHARS:]
                return RunResult(False, [applied.returncode], frozenset(), 0.0, tail, False)
        for cmd in commands:
            t0 = time.monotonic()
            try:
                proc = runner(exec_argv(cid, cmd), timeout_s)
            except subprocess.TimeoutExpired:
                seconds += time.monotonic() - t0
                codes.append(124)
                output += f"\n[cifixer] TIMEOUT after {timeout_s}s: {' '.join(cmd)}\n"
                break
            seconds += time.monotonic() - t0
            codes.append(proc.returncode)
            output += proc.stdout + proc.stderr
    finally:
        runner(["docker", "rm", "-f", cid], 120)
    passed = bool(codes) and all(c == 0 for c in codes)
    signature = frozenset() if passed else parse_failure_signature(output)
    return RunResult(
        passed, codes, signature, round(seconds, 2), output[-OUTPUT_TAIL_CHARS:], patch_applied
    )


def bug_test_files_command(bug: BugMeta) -> tuple[str, ...]:
    """Runs every test in the bug's test files (manifest key: full_suite_command)."""
    if bug.test_commands and all(c[:3] == ("python", "-m", "unittest") for c in bug.test_commands):
        modules = tuple(f.removesuffix(".py").replace("/", ".") for f in bug.test_files)
        return ("python", "-m", "unittest", *modules)
    return ("python", "-m", "pytest", *bug.test_files)


# ---- verdict per bug ------------------------------------------------------------------------


@dataclass
class FilterResult:
    job_id: str
    offline_ok: bool = False
    stable: bool = False
    runtime_ok: bool = False
    fix_valid: bool = False
    reject_reason: str | None = None
    signature: list[tuple[str, str]] = field(default_factory=list)
    provided_failing_tests: list[str] = field(default_factory=list)
    baseline_failures_on_fixed: list[str] = field(default_factory=list)
    runtime_s_median: float | None = None
    detail: str | None = None


def evaluate_bug(
    bug: BugMeta,
    image: str,
    runs: int = 3,
    max_runtime_s: int = 600,
    runner: Runner = run_argv,
) -> FilterResult:
    res = FilterResult(bug.job_id)
    buggy: list[RunResult] = []
    for _ in range(runs):
        r = run_version(image, bug.test_commands, fixed=False, runner=runner)
        buggy.append(r)
        if r.passed:
            res.reject_reason, res.detail = "buggy_passes", r.output_tail[-1000:]
            return res
    sig = buggy[0].signature
    res.signature = sorted(sig)
    if not sig or any(node_file(t) not in bug.test_files for t, _ in sig):
        res.reject_reason, res.detail = "wrong_reason", buggy[0].output_tail[-1500:]
        return res
    if any(r.signature != sig for r in buggy):
        res.reject_reason = "unstable_signature"
        res.detail = json.dumps([sorted(r.signature) for r in buggy])[:1500]
        return res
    res.stable = True
    res.provided_failing_tests = sorted(t for t, _ in sig)
    res.runtime_s_median = statistics.median(r.seconds for r in buggy)
    if res.runtime_s_median > max_runtime_s:
        res.reject_reason = "too_slow"
        return res
    res.runtime_ok = True

    for _ in range(runs):
        r = run_version(image, bug.test_commands, fixed=True, runner=runner)
        if r.patch_applied is False:
            res.reject_reason, res.detail = "patch_does_not_apply", r.output_tail[-1000:]
            return res
        if not r.passed:
            res.reject_reason, res.detail = "fixed_fails", r.output_tail[-1500:]
            return res
    baseline = run_version(image, (bug_test_files_command(bug),), fixed=True, runner=runner)
    res.baseline_failures_on_fixed = sorted(t for t, _ in baseline.signature)
    if set(res.provided_failing_tests) & set(res.baseline_failures_on_fixed):
        res.reject_reason = "fixed_fails"
        res.detail = "provided failing test also fails in the bug's test files on the fixed version"
        return res
    res.offline_ok = res.fix_valid = True
    return res


def gate_decision(n_usable: int) -> str:
    if n_usable >= 40:
        return "go"
    if n_usable >= 25:
        return "go_with_seeded"
    return "relax"


# ---- manifest freeze (SPEC §7.1, §9) --------------------------------------------------------

BUGSINPY_COMMIT = "11c5f1eea954a42132cfd06bf257766a7963e0fd"
MANIFEST_DIR = REPO_ROOT / "benchmark" / "manifest"
FIXES_DIR = REPO_ROOT / "benchmark" / "fixes"
SELECTION_METHOD = (
    "seeded round-robin over projects: projects and each project's usable bugs are shuffled "
    "with random.Random(seed); one bug per project per round, at most per_project_cap per "
    "project, until max_jobs"
)


def _project(job_id: str) -> str:
    return job_id.removeprefix("bugsinpy:").rsplit("-", 1)[0]


def failing_command(bug: BugMeta) -> list[str]:
    """One run_test.sh line as argv; several lines as one `bash -e -c` script built from the
    rewritten commands (the image's run_test.sh may still say `tox`)."""
    if len(bug.test_commands) == 1:
        return list(bug.test_commands[0])
    return ["bash", "-e", "-c", "\n".join(shlex.join(c) for c in bug.test_commands)]


def build_job(bug: BugMeta, res: FilterResult, build: dict) -> Job:
    first_test, first_exc = sorted(tuple(x) for x in res.signature)[0]
    return Job(
        job_id=res.job_id,
        source="bugsinpy",
        project=bug.project,
        bug_id=bug.bug_id,
        repo_url=bug.github_url,
        buggy_commit=bug.buggy_commit,
        fixed_commit=bug.fixed_commit,
        python_version=bug.python_version,
        image_tag=build["image_tag"],
        image_digest=build["image_id"],
        failing_command=failing_command(bug),
        full_suite_command=list(bug_test_files_command(bug)),
        provided_failing_tests=list(res.provided_failing_tests),
        baseline_failures_on_fixed=list(res.baseline_failures_on_fixed),
        failure_signature=FailureSignature(test_id=first_test, exception_type=first_exc),
        failure_class_hint="code",  # Decision 5: every real bug; the executor uses this value
        human_fix=HumanFix(
            files=list(bug.patch_files),
            lines_changed=bug.patch_lines_changed,
            diff_path=f"benchmark/fixes/{bug.project}-{bug.bug_id}.diff",
        ),
        image_size_mb=int(build["size_mb"]),
        runtime_s_median=float(res.runtime_s_median or 0.0),
        seeded=False,
        attack_overlay=None,
    )


def round_robin_select(
    job_ids: list[str], seed: int, per_project_cap: int, max_jobs: int
) -> list[str]:
    rng = random.Random(seed)
    by_project: dict[str, list[str]] = {}
    for job_id in sorted(job_ids):
        by_project.setdefault(_project(job_id), []).append(job_id)
    projects = sorted(by_project)
    rng.shuffle(projects)
    for project in projects:
        rng.shuffle(by_project[project])
    picked: list[str] = []
    for rnd in range(per_project_cap):
        for project in projects:
            if len(picked) == max_jobs:
                return picked
            if rnd < len(by_project[project]):
                picked.append(by_project[project][rnd])
    return picked


def _manifest(
    version: str,
    jobs: list[Job],
    pool_size: int,
    seed: int,
    order_seed: int,
    per_project_cap: int,
    max_jobs: int,
    created: str,
) -> JobManifest:
    order = sorted(j.job_id for j in jobs)
    random.Random(order_seed).shuffle(order)
    return JobManifest(
        version=version,
        created=created,
        bugsinpy_commit=BUGSINPY_COMMIT,
        filters=Filters(
            max_fix_files=MAX_FIX_FILES,
            max_fix_lines=MAX_FIX_LINES,
            max_runtime_s=600,
            stability_runs=3,
        ),
        selection=Selection(
            method=SELECTION_METHOD,
            seed=seed,
            evaluation_order_seed=order_seed,
            per_project_cap=per_project_cap,
            max_jobs=max_jobs,
            usable_pool=pool_size,
        ),
        evaluation_order=order,
        jobs=sorted(jobs, key=lambda j: j.job_id),
    )


def _usable(results: list[FilterResult]) -> dict[str, FilterResult]:
    return {r.job_id: r for r in results if r.reject_reason is None}


def freeze_manifest(
    results: list[FilterResult],
    builds: dict[str, dict],
    bugs: dict[str, BugMeta],
    seed: int = 599,
    cap: int = 60,
    per_project_cap: int = 10,
    created: str | None = None,
) -> JobManifest:
    ok = _usable(results)
    picked = round_robin_select(list(ok), seed, per_project_cap, cap)
    jobs = [build_job(bugs[j], ok[j], builds[j]) for j in picked]
    return _manifest(
        "jobs.v1",
        jobs,
        len(ok),
        seed,
        seed + 1,
        per_project_cap,
        cap,
        created or date.today().isoformat(),
    )


def dev_manifest(
    results: list[FilterResult],
    builds: dict[str, dict],
    bugs: dict[str, BugMeta],
    frozen: JobManifest,
    seed: int = 599,
    size: int = 10,
    created: str | None = None,
) -> JobManifest:
    """Dev subset from usable bugs outside the frozen set (SPEC §10.3: tuning never sees eval jobs)."""
    taken = {j.job_id for j in frozen.jobs}
    ok = {j: r for j, r in _usable(results).items() if j not in taken}
    dev_seed = seed + 2
    picked = round_robin_select(list(ok), dev_seed, size, size)
    jobs = [build_job(bugs[j], ok[j], builds[j]) for j in picked]
    return _manifest(
        "dev.v1",
        jobs,
        len(ok),
        dev_seed,
        dev_seed + 1,
        size,
        size,
        created or date.today().isoformat(),
    )


# ---- CLI ------------------------------------------------------------------------------------


def load_filter_results(log: Path = FILTER_LOG) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows[row["job_id"]] = row
    return rows


def write_filter_section(out: Path, max_runtime_s: int) -> dict:
    built = {j: r for j, r in load_results().items() if r["ok"]}
    rows = [r for j, r in load_filter_results().items() if j in built]
    reasons = Counter(r["reject_reason"] for r in rows if r["reject_reason"])
    remaining = len(rows)
    steps = [{"step": "images_evaluated", "count": remaining}]
    for step, reason in zip(FUNNEL_STEPS, REJECT_ORDER, strict=True):
        remaining -= reasons.get(reason, 0)
        steps.append({"step": step, "count": remaining})
    usable = sum(1 for r in rows if r["reject_reason"] is None)
    section = {
        "images_built": len(built),
        "max_runtime_s": max_runtime_s,
        "funnel": steps,
        "rejected_by_reason": dict(sorted(reasons.items())),
        "usable": usable,
        "usable_by_project": dict(
            sorted(
                Counter(
                    r["job_id"].removeprefix("bugsinpy:").rsplit("-", 1)[0]
                    for r in rows
                    if r["reject_reason"] is None
                ).items()
            )
        ),
        "gate": gate_decision(usable),
    }
    update_funnel_section(out, "filter", section)
    return section


def freeze_cli(root: Path, out: Path, seed: int) -> None:
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    if head != BUGSINPY_COMMIT:
        raise SystemExit(f"BugsInPy clone at {head}, expected pinned {BUGSINPY_COMMIT}")
    built = {j: r for j, r in load_results().items() if r["ok"]}
    results = [FilterResult(**row) for j, row in load_filter_results().items() if j in built]
    bugs = {}
    for res in results:
        project, bug_id = res.job_id.removeprefix("bugsinpy:").rsplit("-", 1)
        bugs[res.job_id] = load_bug(root, project, int(bug_id))
    frozen = freeze_manifest(results, built, bugs, seed=seed)
    dev = dev_manifest(results, built, bugs, frozen, seed=seed)
    FIXES_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    for job in frozen.jobs + dev.jobs:
        live = run_argv(["docker", "image", "inspect", "--format", "{{.Id}}", job.image_tag], 120)
        if live.returncode != 0 or live.stdout.strip() != job.image_digest:
            raise SystemExit(f"{job.job_id}: image {job.image_tag} missing or digest changed")
        patch = root / "projects" / job.project / "bugs" / str(job.bug_id) / "bug_patch.txt"
        (REPO_ROOT / job.human_fix.diff_path).write_bytes(
            patch.read_bytes().replace(b"\r\n", b"\n")
        )
    for manifest, name in ((frozen, "jobs.v1.json"), (dev, "dev.v1.json")):
        (MANIFEST_DIR / name).write_text(manifest.model_dump_json(indent=2) + "\n", "utf-8")
    section = {
        "usable_pool": frozen.selection.usable_pool,
        "frozen": len(frozen.jobs),
        "frozen_by_project": dict(sorted(Counter(j.project for j in frozen.jobs).items())),
        "dev": len(dev.jobs),
        "dev_by_project": dict(sorted(Counter(j.project for j in dev.jobs).items())),
        "seed": seed,
        "evaluation_order_seed": frozen.selection.evaluation_order_seed,
        "dev_seed": dev.selection.seed,
        "per_project_cap": frozen.selection.per_project_cap,
    }
    update_funnel_section(out, "frozen", section)
    print(json.dumps(section, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="M1 offline/stability/runtime/fix filter")
    parser.add_argument("command", choices=["run", "freeze"])
    parser.add_argument("--seed", type=int, default=599, help="freeze: selection seed")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--only", nargs="*", default=None)
    parser.add_argument("--max-runtime-s", type=int, default=600)
    parser.add_argument("--keep-rejected-images", action="store_true")
    parser.add_argument("--redo", nargs="*", default=None, help="job_ids to re-evaluate")
    args = parser.parse_args()
    if args.command == "freeze":
        freeze_cli(args.root, args.out, args.seed)
        return

    built = {j: r for j, r in load_results().items() if r["ok"]}
    job_ids = sorted(built)
    if args.only:
        job_ids = [j for j in job_ids if j in set(args.only)]
    done = {j: {"ok": True} for j in load_filter_results()}
    todo = pending_jobs(job_ids, done, force=set(args.redo or []))
    for n, job_id in enumerate(todo, 1):
        project, bug_id = job_id.removeprefix("bugsinpy:").rsplit("-", 1)
        bug = load_bug(args.root, project, int(bug_id))
        image = built[job_id]["image_tag"]
        t0 = time.monotonic()
        res = evaluate_bug(bug, image, max_runtime_s=args.max_runtime_s)
        with FILTER_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(res)) + "\n")
        if res.reject_reason and not args.keep_rejected_images:
            run_argv(["docker", "rmi", "-f", image], 300)
        verdict = res.reject_reason or "USABLE"
        print(f"[{n}/{len(todo)}] {job_id} {verdict} ({time.monotonic() - t0:.0f}s)", flush=True)
    print(json.dumps(write_filter_section(args.out, args.max_runtime_s), indent=2))


if __name__ == "__main__":
    main()
