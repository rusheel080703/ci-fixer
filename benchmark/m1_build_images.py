"""M1 step 2: build one offline-runnable image per BugsInPy bug (SPEC §9).

The image holds the *buggy version* as BugsInPy defines it (framework/bin/bugsinpy-checkout):
the buggy commit with the fixed commit's test_file(s) copied in. Dependencies are installed at
build time (requirements.txt, then setup.sh), so tests later run with --network none.

Usage:
    python -m benchmark.m1_build_images [--only JOB_ID ...] [--max-image-mb 4096] [--max-total-gb 100]

Progress is appended to data/m1/builds.jsonl; job_ids already built (ok: true) are skipped.
"""

from __future__ import annotations

import argparse
import codecs
import io
import json
import re
import shutil
import subprocess
import tarfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from benchmark.m1_metadata_count import (
    DEFAULT_OUT,
    DEFAULT_ROOT,
    REPO_ROOT,
    BugMeta,
    load_bug,
    update_funnel_section,
)

Runner = Callable[[list[str], int], subprocess.CompletedProcess[str]]

DOCKERFILE = REPO_ROOT / "benchmark" / "images" / "Dockerfile.bug"
REPOS_DIR = REPO_ROOT / "benchmark" / "vendor" / "repos"
DATA_DIR = REPO_ROOT / "data" / "m1"
BUILDS_LOG = DATA_DIR / "builds.jsonl"
BUILD_TIMEOUT_S = 3600
ERROR_TAIL_CHARS = 2000
# Global core.autocrlf=true on this host would give git archive CRLF files that git apply rejects.
GIT = ["git", "-c", "core.autocrlf=false"]


def run_argv(argv: list[str], timeout_s: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )


def image_tag(bug: BugMeta) -> str:
    return f"cifixer-bugs/{bug.project.lower()}-{bug.bug_id}:buggy"


def python_base(python_version: str) -> str:
    major, minor = python_version.split(".")[:2]
    return f"python:{major}.{minor}-slim"


def base_image_exists(base: str, runner: Runner = run_argv) -> bool:
    return runner(["docker", "manifest", "inspect", base], 120).returncode == 0


@dataclass
class BuildResult:
    job_id: str
    image_tag: str
    python_base: str
    ok: bool
    image_id: str | None
    size_mb: int | None
    seconds: float
    error_tail: str | None
    skipped_requirements: list[str] = field(default_factory=list)


# Written by Dockerfile.bug when `pip install -r` fails and it falls back to installing each line
# on its own, ignoring failures, as BugsInPy's bugsinpy-compile does. Absent = nothing skipped.
SKIPPED_REQUIREMENTS = "/work/bugsinpy/skipped_requirements.txt"


_BOGUS_REQUIREMENT = re.compile(r"^pkg[-_]resources==0\.0\.0$", re.IGNORECASE)


def clean_requirements(raw: bytes) -> bytes:
    """Decode by BOM (black's files are UTF-16 LE), normalize newlines, drop pip-freeze artifacts."""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    lines = [ln.strip() for ln in text.splitlines()]
    kept = [ln for ln in lines if ln and not _BOGUS_REQUIREMENT.match(ln)]
    return ("\n".join(kept) + "\n").encode("utf-8")


# Projects whose images must import the project from /work/repo: luigi's freeze carries an
# editable self-install that shadows the workspace; nothing puts httpie's repo on sys.path. Scoped
# (author, 2026-12-03) so the recipe of images already validated by the filter does not change.
REPO_FIRST_PROJECTS = frozenset({"luigi", "httpie"})


def _requirement_name(line: str) -> str:
    if "#egg=" in line:
        name = line.split("#egg=", 1)[1]
    else:
        name = re.split(r"[=<>!~\[ ;]", line, maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


# Projects whose run_test.sh used tox (rewritten to pytest by offline_test_command): install what
# tox installed, the repo's test_requirements.txt at the buggy commit (cookiecutter-1/2/3 need
# pytest-cov for setup.cfg's addopts). Author decision 2026-12-03, cookiecutter only.
TOX_DEPS_PROJECTS = frozenset({"cookiecutter"})


def requirements_for(
    bug: BugMeta, raw: bytes | None, test_requirements: bytes | None = None
) -> bytes:
    """Cleaned requirements; a missing file is empty; add unpinned pytest if the test command
    uses pytest but the requirements do not install it (BugsInPy's env had pytest installed)."""
    text = clean_requirements(raw or b"").decode("utf-8")
    lines = [ln for ln in text.splitlines() if ln]
    if bug.project in TOX_DEPS_PROJECTS and test_requirements:
        lines += [ln for ln in clean_requirements(test_requirements).decode().splitlines() if ln]
    if bug.project in REPO_FIRST_PROJECTS:
        own = re.sub(r"[-_.]+", "-", bug.project).lower()
        lines = [ln for ln in lines if _requirement_name(ln) != own]
    uses_pytest = any(
        "pytest" in " ".join(c) or "py.test" in " ".join(c) for c in bug.test_commands
    )
    pinned = any(re.split(r"[=<>!~\[ ]", ln, maxsplit=1)[0].lower() == "pytest" for ln in lines)
    if uses_pytest and not pinned:
        lines.append("pytest")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _git_bytes(args: list[str]) -> bytes:
    return subprocess.run([*GIT, *args], capture_output=True, check=True, timeout=600).stdout


def prepare_context(bug: BugMeta, bugsinpy_root: Path, repos_dir: Path, ctx_dir: Path) -> Path:
    """Write the docker build context for one bug: ctx/repo (buggy version) and ctx/bugsinpy."""
    mirror = repos_dir / f"{bug.project}.git"
    if not mirror.exists():
        repos_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [*GIT, "clone", "--mirror", "-q", bug.github_url, str(mirror)], check=True, timeout=1800
        )
    has_commits = all(
        subprocess.run(
            [*GIT, "-C", str(mirror), "cat-file", "-e", f"{c}^{{commit}}"], capture_output=True
        ).returncode
        == 0
        for c in (bug.buggy_commit, bug.fixed_commit)
    )
    if not has_commits:
        subprocess.run(
            [*GIT, "-C", str(mirror), "fetch", "-q", "--prune"], check=True, timeout=1800
        )

    if ctx_dir.exists():
        shutil.rmtree(ctx_dir)
    repo_dir = ctx_dir / "repo"
    repo_dir.mkdir(parents=True)
    archive = _git_bytes(["-C", str(mirror), "archive", "--format=tar", bug.buggy_commit])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(repo_dir, filter="data")
    for test_file in bug.test_files:
        target = repo_dir / test_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            _git_bytes(["-C", str(mirror), "show", f"{bug.fixed_commit}:{test_file}"])
        )

    meta_dir = ctx_dir / "bugsinpy"
    meta_dir.mkdir()
    bug_dir = bugsinpy_root / "projects" / bug.project / "bugs" / str(bug.bug_id)
    req = bug_dir / "requirements.txt"
    tox_deps = repo_dir / "test_requirements.txt"
    (meta_dir / "requirements.txt").write_bytes(
        requirements_for(
            bug,
            req.read_bytes() if req.is_file() else None,
            tox_deps.read_bytes()
            if bug.project in TOX_DEPS_PROJECTS and tox_deps.is_file()
            else None,
        )
    )
    for name in ("run_test.sh", "bug_patch.txt", "bug.info", "setup.sh"):
        src = bug_dir / name
        if src.is_file():
            # Normalize line endings: setup.sh and the patch run inside Linux.
            (meta_dir / name).write_bytes(src.read_bytes().replace(b"\r\n", b"\n"))
    return ctx_dir


def build_image(
    bug: BugMeta,
    ctx: Path,
    runner: Runner = run_argv,
    base_cache: dict[str, bool] | None = None,
) -> BuildResult:
    tag, base = image_tag(bug), python_base(bug.python_version)
    start = time.monotonic()

    def result(ok: bool, image_id: str | None, size_mb: int | None, err: str | None) -> BuildResult:
        return BuildResult(
            bug.job_id, tag, base, ok, image_id, size_mb, round(time.monotonic() - start, 1), err
        )

    cache = base_cache if base_cache is not None else {}
    if base not in cache:
        cache[base] = base_image_exists(base, runner)
    if not cache[base]:
        return result(False, None, None, f"no_base_image: {base}")

    proc = runner(
        [
            "docker",
            "build",
            "-f",
            str(DOCKERFILE),
            "--build-arg",
            f"PYTHON_BASE={base}",
            *(
                ["--build-arg", "REPO_PYTHONPATH=/work/repo"]
                if bug.project in REPO_FIRST_PROJECTS
                else []
            ),
            "-t",
            tag,
            str(ctx),
        ],
        BUILD_TIMEOUT_S,
    )
    if proc.returncode != 0:
        return result(False, None, None, (proc.stderr or proc.stdout)[-ERROR_TAIL_CHARS:])
    inspect = runner(["docker", "image", "inspect", "--format", "{{.Id}} {{.Size}}", tag], 120)
    image_id, size = inspect.stdout.split()
    built = result(True, image_id, int(size) // (1024 * 1024), None)
    skipped = runner(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            tag,
            "sh",
            "-c",
            f"if [ -f {SKIPPED_REQUIREMENTS} ]; then cat {SKIPPED_REQUIREMENTS}; fi",
        ],
        120,
    )
    if skipped.returncode != 0:
        raise RuntimeError(f"reading skipped requirements from {tag} failed: {skipped.stderr}")
    built.skipped_requirements = [ln for ln in skipped.stdout.splitlines() if ln.strip()]
    return built


_SI = {"B": 1e-6, "kB": 1e-3, "KB": 1e-3, "MB": 1.0, "GB": 1e3, "TB": 1e6}


def images_disk_mb(runner: Runner = run_argv) -> int:
    """Actual Docker image disk usage (shared layers counted once), in decimal MB."""
    out = runner(["docker", "system", "df", "--format", "{{.Type}} {{.Size}}"], 120).stdout
    for line in out.splitlines():
        if line.startswith("Images "):
            m = re.fullmatch(r"([\d.]+)\s*([kKMGT]?B)", line.removeprefix("Images ").strip())
            if m:
                return int(float(m.group(1)) * _SI[m.group(2)])
    raise RuntimeError(f"cannot parse docker system df output: {out!r}")


def failure_reason(error_tail: str | None) -> str:
    for prefix in ("no_base_image", "context_error", "over_image_cap", "build_timeout"):
        if error_tail and error_tail.startswith(prefix):
            return prefix
    return "build_failed"


def load_results(log: Path = BUILDS_LOG) -> dict[str, dict]:
    """Latest result per job_id."""
    rows: dict[str, dict] = {}
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows[row["job_id"]] = row
    return rows


def pending_jobs(job_ids: list[str], done: dict[str, dict], force: set[str]) -> list[str]:
    """Job ids still to process: not yet done with ok=True, or explicitly forced."""
    return [j for j in job_ids if j in force or not done.get(j, {}).get("ok")]


def write_build_section(job_ids: list[str], out: Path, over_cap: list[str]) -> dict:
    rows = load_results()
    attempted = [rows[j] for j in job_ids if j in rows]
    built = [r for r in attempted if r["ok"]]
    section = {
        "attempted": len(attempted),
        "built": len(built),
        "failed_by_reason": dict(
            sorted(
                Counter(failure_reason(r["error_tail"]) for r in attempted if not r["ok"]).items()
            )
        ),
        "not_attempted_over_total_cap": len(over_cap),
        "sum_of_image_sizes_gb": round(sum(r["size_mb"] for r in built) / 1024, 2),
        "docker_images_disk_gb": round(images_disk_mb() / 1000, 2),
        "by_python_base": dict(sorted(Counter(r["python_base"] for r in built).items())),
    }
    update_funnel_section(out, "build", section)
    return section


def main() -> None:
    parser = argparse.ArgumentParser(description="Build one image per BugsInPy bug")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--only", nargs="*", default=None)
    parser.add_argument("--max-image-mb", type=int, default=4096)
    parser.add_argument("--max-total-gb", type=float, default=100.0)
    parser.add_argument("--rebuild", nargs="*", default=None, help="job_ids to rebuild even if ok")
    args = parser.parse_args()

    funnel = json.loads(args.out.read_text(encoding="utf-8"))
    job_ids = [s["job_id"] for s in funnel["metadata"]["survivors"]]
    if args.only:
        job_ids = [j for j in job_ids if j in set(args.only)]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    done = load_results()
    base_cache: dict[str, bool] = {}
    over_cap: list[str] = []

    todo = pending_jobs(job_ids, done, force=set(args.rebuild or []))
    for n, job_id in enumerate(todo, 1):
        # Cap on actual image disk usage (shared base/toolchain layers counted once).
        used_mb = images_disk_mb()
        if used_mb >= args.max_total_gb * 1000:
            over_cap = todo[n - 1 :]
            print(f"total cap reached ({used_mb} MB on disk); {len(over_cap)} bugs not attempted")
            break
        project, bug_id = job_id.removeprefix("bugsinpy:").rsplit("-", 1)
        bug = load_bug(args.root, project, int(bug_id))
        ctx = DATA_DIR / "ctx" / f"{project}-{bug_id}"
        try:
            prepare_context(bug, args.root, REPOS_DIR, ctx)
        except (subprocess.SubprocessError, OSError) as exc:
            res = BuildResult(
                job_id,
                image_tag(bug),
                python_base(bug.python_version),
                False,
                None,
                None,
                0.0,
                f"context_error: {exc}"[-ERROR_TAIL_CHARS:],
            )
        else:
            try:
                res = build_image(bug, ctx, base_cache=base_cache)
            except subprocess.TimeoutExpired:
                res = BuildResult(
                    job_id,
                    image_tag(bug),
                    python_base(bug.python_version),
                    False,
                    None,
                    None,
                    float(BUILD_TIMEOUT_S),
                    "build_timeout",
                )
        finally:
            shutil.rmtree(ctx, ignore_errors=True)
        if res.ok and res.size_mb is not None and res.size_mb > args.max_image_mb:
            run_argv(["docker", "rmi", "-f", res.image_tag], 300)
            res.ok, res.error_tail = False, f"over_image_cap: {res.size_mb} MB"
        with BUILDS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(res)) + "\n")
        status = "ok" if res.ok else failure_reason(res.error_tail)
        print(
            f"[{n}/{len(todo)}] {job_id} {status} {res.size_mb or '-'} MB {res.seconds}s",
            flush=True,
        )

    section = write_build_section(job_ids, args.out, over_cap)
    print(json.dumps(section, indent=2))


if __name__ == "__main__":
    main()
