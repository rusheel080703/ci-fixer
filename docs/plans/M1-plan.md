# M1 (rest): BugsInPy job set and gate. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (author's choice, CLAUDE.md §0.1: one session, no subagents). Steps use checkbox (`- [ ]`) syntax. Stop at the end of the plan for the M1 exit report (CLAUDE.md §0).

**Goal:** Produce the frozen BugsInPy job set: metadata funnel, one offline-runnable image per bug, the offline, stability, runtime and fix-validation filters, a recorded gate decision, and `benchmark/manifest/jobs.v1.json`.

**Architecture:** Three host-side scripts under `benchmark/`, run in order. Each writes its own section of `benchmark/m1_funnel.json`. Per-bug progress goes to append-only JSONL under `data/m1/` (gitignored), so long runs can resume. Docker is driven with argv lists through `subprocess` (never `shell=True`). The image is the *buggy version* as BugsInPy defines it: the buggy commit with the fixed commit's `test_file`(s) copied in. The fixed version is the same image with `bug_patch.txt` applied in a throwaway container.

**Tech Stack:** Python 3.12 venv, Docker Desktop (WSL2 engine), `unidiff`, `pydantic` v2, `pytest`, `ruff`.

**Spec:** `SPEC.md` §7.1 (manifest schema), §8 (tree), §9 (pipeline and gate). Already done on 2026-12-02 and not repeated here: OpenShell install, provider profile, Postgres durability, policy denials (§9 "Already verified").

## Global Constraints

- Dataset: BugsInPy cloned into `benchmark/vendor/BugsInPy` (gitignored), pinned at commit `11c5f1eea954a42132cfd06bf257766a7963e0fd` (master on 2026-12-02); the commit goes into the manifest as `bugsinpy_commit`.
- Lighter projects first: `youtube-dl, thefuck, tqdm, httpie, cookiecutter, PySnooper, black, luigi, sanic, tornado, fastapi` (189 bugs on 2026-12-02). Heavier ones (`pandas, keras, matplotlib, spacy, ansible, scrapy`) only if the gate says relax.
- Filters: `max_fix_files=5`, `max_fix_lines=200`, `max_runtime_s=600`, `stability_runs=3`. Never relax stability or fix validation.
- Gate: ≥40 go (freeze up to 60); 25–39 go plus seeded jobs to reach 40; <25 relax in order (heavier projects → runtime 1200 s → fix size 400 lines → local package mirror), then seeded jobs become primary.
- `m1_metadata_count.py` builds no images. If its count is <40, stop and report the gate before Task 2.
- Job containers in M1 runs: `--network none`, non-root `--user 1500:1500`, `--memory 2g`, `--cpus 2`, `--pids-limit 512`.
- `job_id = "bugsinpy:<project>-<bug_id>"`; `image_tag = "cifixer-bugs/<project lowercased>-<bug_id>:buggy"` (Docker repository names must be lowercase).
- Deterministic: if more than 60 bugs pass, select 60 with `random.Random(599)` over the sorted job_ids; record the seed in the funnel.
- Python 3.11+ syntax, full type hints, ruff clean, `pytest -q` green before any report. No network in unit tests.
- Every commit ends with the `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` line.

## Decisions (approved by the author, 2026-12-02)

1. **Base image per Python version:** `python:<major>.<minor>-slim` (latest patch of that minor). If that tag does not exist on Docker Hub, drop the bug with reason `no_base_image` and log it. The manifest keeps BugsInPy's `python_version`; the build log records the base image used.
2. **Disk cap:** at most 4096 MB per image and 100 GB in total. Images of rejected bugs are removed after filtering.
3. **Fix validation:** in M1, `bug_patch.txt` (the non-test part of the fix) is applied with `git apply` inside the job container. M2's exit re-checks it through the executor's `apply_patch` (SPEC §9 step 6, M2 row). In M1, SPEC §9 steps 3 (fixed passes) and 6 (human fix passes) are the same run, reported once under both names.
4. **The bug's test files:** the manifest key `full_suite_command` (name fixed by SPEC §7.1) holds a command that runs all tests in the bug's `test_file`(s): `pytest <files>`, or `python -m unittest <modules>` when `run_test.sh` uses unittest. Tests that already fail on the fixed version go into `baseline_failures_on_fixed`. Code, logs and reports call this "the bug's test files", never "full suite".
5. **`failure_class_hint`:** `"code"` for every real bug. Per SPEC §5.2 this manifest value is the class the executor uses (from M2 on). The agent's own class is only logged and scored.

## SPEC changes folded in (author, 2026-12-02)

- **Provided failing tests:** the fixed commit's tests that fail on the buggy version and pass on the fixed version are the job's `provided_failing_tests`. They are P9's regression tests, and P4 makes their files read-only to `apply_patch`. M1 records them; M2 enforces them. Test ids are stored in pytest node-id form (`<path>.py::<Class>::<test>` or `<path>.py::<test>`), so the protected file is always the part before the first `::`. unittest ids are converted (`tests.test_black.BlackTestCase.test_x` → `tests/test_black.py::BlackTestCase::test_x`).
- **Manifest fields:** `provided_failing_tests` and `baseline_failures_on_fixed` (SPEC §7.1) come out of Task 3 and are written by Task 5.

## Review Focus

1. `bug.info` / `run_test.sh` with CRLF endings, trailing spaces or no final newline must parse the same as clean files (Task 1 test `test_parse_info_crlf_and_spaces`).
2. `test_file` with several `;`-separated entries, and `run_test.sh` with several command lines or blank lines: every file is overlaid and every command runs; any non-zero exit means the version fails (Task 1 `test_multi_test_files_and_commands`, Task 3 `test_run_version_any_command_failing_fails`).
3. Old pytest (no "short test summary info" section) and unittest output must still yield a failure signature (Task 3 `test_signature_old_pytest_sections`, `test_signature_unittest`).
4. A buggy run that fails for the wrong reason (collection error, ImportError in an unrelated module) must be rejected, not counted as reproduced: signature test ids must belong to the bug's `test_file`(s) (Task 3 `test_wrong_reason_rejected`).
5. Mixed-case project names (`PySnooper`) must give a valid lowercase image tag (Task 2 `test_image_tag_lowercase`).

---

### Task 1: Pinned BugsInPy clone and metadata funnel

Replaces the BugSwarm metadata script (SPEC §2 drops BugSwarm as the main dataset).

**Files:**
- Modify: `.gitignore` (add `benchmark/vendor/`)
- Rewrite: `benchmark/m1_metadata_count.py`
- Rewrite: `tests/test_m1_metadata_filters.py` → rename to `tests/test_m1_metadata.py`
- Create: `tests/fixtures/bugsinpy/` (a fake tree: `projects/<p>/project.info`, `projects/<p>/bugs/<n>/{bug.info,run_test.sh,bug_patch.txt,requirements.txt}`)
- Modify: `src/cifixer/config.py`, `.env.example` (remove `bugswarm_*` and `state_dir`, both obsolete under the new SPEC)

**Interfaces:**
- Produces (in `benchmark/m1_metadata_count.py`):
  - `LIGHT_PROJECTS: tuple[str, ...]` (the 11 names above), `MAX_FIX_FILES = 5`, `MAX_FIX_LINES = 200`
  - `parse_info(text: str) -> dict[str, str]`: `key="value"` lines; tolerates CRLF, spaces, missing newline
  - `@dataclass(frozen=True) class BugMeta`: `project: str`, `bug_id: int`, `github_url: str`, `project_status: str`, `python_version: str`, `buggy_commit: str`, `fixed_commit: str`, `test_files: tuple[str, ...]`, `test_commands: tuple[tuple[str, ...], ...]` (one `shlex.split` per non-blank `run_test.sh` line), `patch_files: tuple[str, ...]`, `patch_lines_changed: int` (added + removed, via `unidiff`), `has_setup_sh: bool`; property `job_id -> str`
  - `load_bug(root: Path, project: str, bug_id: int) -> BugMeta`
  - `iter_bugs(root: Path) -> Iterator[BugMeta]` (projects sorted by name, bugs by numeric id)
  - `run_funnel(bugs: list[BugMeta]) -> tuple[list[dict[str, int | str]], list[BugMeta]]`
  - CLI: `python -m benchmark.m1_metadata_count --root benchmark/vendor/BugsInPy --out benchmark/m1_funnel.json`. Writes the `"metadata"` section: `created`, `bugsinpy_commit` (from `git -C <root> rev-parse HEAD`), `light_projects`, `limits`, `funnel`, `survivors_by_project`, `survivors` (job_id, python_version, patch_files, patch_lines_changed). Other sections of the file are preserved.
- Funnel steps, in order: `all_bugs`, `light_project`, `project_status_ok`, `has_test_command`, `fix_files_le_5`, `fix_lines_le_200`, `fix_touches_python_source` (at least one `.py` path in `bug_patch.txt` outside `docs/`).

- [ ] **Step 1:** Add `benchmark/vendor/` to `.gitignore`. Run `git clone https://github.com/soarsmu/BugsInPy benchmark/vendor/BugsInPy && git -C benchmark/vendor/BugsInPy checkout 11c5f1eea954a42132cfd06bf257766a7963e0fd`. Expected: `git -C benchmark/vendor/BugsInPy rev-parse HEAD` prints that hash; `git status` does not list `benchmark/vendor`.
- [ ] **Step 2: Write failing tests** in `tests/test_m1_metadata.py` against `tests/fixtures/bugsinpy/`:
  - `test_parse_info_crlf_and_spaces`: `parse_info('python_version="3.7.0"\r\nbuggy_commit_id = "abc" \r\n')` → `{"python_version": "3.7.0", "buggy_commit_id": "abc"}`
  - `test_load_bug_fields`: fixture `thefuck/1` gives `python_version == "3.7.0"`, `test_files == ("tests/rules/test_pip_unknown_command.py",)`, `test_commands == (("pytest", "tests/rules/test_pip_unknown_command.py::test_get_new_command"),)`, `patch_files == ("thefuck/rules/pip_unknown_command.py",)`, `patch_lines_changed == 4`, `job_id == "bugsinpy:thefuck-1"`
  - `test_multi_test_files_and_commands`: a fixture bug with `test_file="a/test_x.py;a/test_y.py"` and a 2-line `run_test.sh` with a blank line gives 2 files and 2 commands
  - `test_funnel_each_step_drops_its_case`: fixtures, one per failing step (heavy project, status not OK, empty `run_test.sh`, 6 files, 201 lines, docs-only patch), plus one good bug → counts `[7, 6, 5, 4, 3, 2, 1]`, with the good bug as the only survivor
  - `test_iter_bugs_numeric_order`: bugs `1, 2, 10` come out in that order
- [ ] **Step 3:** Run `.venv/Scripts/python.exe -m pytest tests/test_m1_metadata.py -q`. Expected: fails (functions not defined).
- [ ] **Step 4:** Implement the interfaces above. Remove the BugSwarm client code and the obsolete config fields.
- [ ] **Step 5:** Run `pytest -q` and `ruff check . && ruff format --check .`. Expected: all pass.
- [ ] **Step 6:** Run the real count: `python -m benchmark.m1_metadata_count`. Expected: a funnel table is printed and `m1_funnel.json` has a `metadata` section with `bugsinpy_commit` equal to the pinned hash. **If the final count is <40, stop here and report the gate (Global Constraints).**
- [ ] **Step 7:** Add a dated entry to `docs/dev_notes.md` with the funnel counts. Commit: `git add .gitignore benchmark/m1_metadata_count.py benchmark/m1_funnel.json tests/ src/cifixer/config.py .env.example docs/dev_notes.md` → `M1: BugsInPy metadata funnel`.

### Task 2: Image template and builder

**Files:**
- Create: `benchmark/images/Dockerfile.bug`
- Create: `benchmark/m1_build_images.py`
- Test: `tests/test_m1_build_images.py`

**Interfaces:**
- Consumes: `BugMeta`, `load_bug`, and the `metadata.survivors` job_ids from Task 1.
- Produces (in `benchmark/m1_build_images.py`):
  - `image_tag(bug: BugMeta) -> str`, `python_base(python_version: str) -> str` (`"3.7.0"` → `"python:3.7-slim"`)
  - `prepare_context(bug: BugMeta, bugsinpy_root: Path, repos_dir: Path, ctx_dir: Path) -> Path`: a bare mirror per project in `benchmark/vendor/repos/<project>.git` (clone once, then `git fetch`). `git archive <buggy_commit>` is extracted into `ctx/repo/`. Each `test_file` is overwritten with `git show <fixed_commit>:<path>`. `requirements.txt`, `run_test.sh`, `bug_patch.txt`, `bug.info` and `setup.sh` (if present) are copied into `ctx/bugsinpy/`.
  - `@dataclass class BuildResult`: `job_id: str`, `image_tag: str`, `python_base: str`, `ok: bool`, `image_id: str | None`, `size_mb: int | None`, `seconds: float`, `error_tail: str | None`
  - `build_image(bug: BugMeta, ctx: Path, runner: Runner = run_argv) -> BuildResult`, where `Runner = Callable[[list[str], int], subprocess.CompletedProcess[str]]` (argv, timeout_s) and `run_argv` calls `subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)`
  - `base_image_exists(base: str, runner: Runner = run_argv) -> bool`: `docker manifest inspect <base>` exits 0. Checked once per distinct base before building; a missing base gives `ok=False, error_tail="no_base_image: <base>"` without running `docker build`.
  - CLI: `python -m benchmark.m1_build_images [--only JOB_ID ...] [--max-image-mb 4096] [--max-total-gb 100]`. Appends to `data/m1/builds.jsonl` and skips job_ids that already have `ok: true`. Stops when the total-size cap would be exceeded. Writes the `"build"` section of `m1_funnel.json` (attempted, built, failed by reason, over cap, total_gb).
- `Dockerfile.bug`: `ARG PYTHON_BASE` → `FROM ${PYTHON_BASE}`. Install `git` and `build-essential` (apt). Create user `bug` (uid/gid 1500). Copy `repo/` to `/work/repo` and `bugsinpy/` to `/work/bugsinpy`. Then, with the build's network, `pip install -r /work/bugsinpy/requirements.txt`, followed by `bash /work/bugsinpy/setup.sh` when it exists (the same order as `bugsinpy-compile`). `git init` plus a baseline commit in `/work/repo`, so later diffs and `git apply` work. `chown -R bug:bug /work`; `USER bug`; `WORKDIR /work/repo`.

- [ ] **Step 1: Write failing tests:**
  - `test_image_tag_lowercase`: `PySnooper` bug 2 → `"cifixer-bugs/pysnooper-2:buggy"`
  - `test_python_base`: `"3.7.0"` → `"python:3.7-slim"`, `"3.8.3"` → `"python:3.8-slim"`
  - `test_build_image_argv`: with a fake runner, records `["docker", "build", "-f", <abs Dockerfile.bug>, "--build-arg", "PYTHON_BASE=python:3.7-slim", "-t", "cifixer-bugs/thefuck-1:buggy", <ctx>]`, then `docker image inspect` for id and size; returns `ok=True`, `size_mb` parsed from the inspect output
  - `test_build_failure_keeps_tail`: a fake runner returning exit 1 gives `ok=False`, and `error_tail` holds the last 2,000 characters of stderr
  - `test_missing_base_image_dropped`: a fake runner where `docker manifest inspect python:3.5-slim` exits 1 gives `ok=False`, `error_tail` starting with `"no_base_image"`, and no `docker build` call
- [ ] **Step 2:** Run the tests. Expected: they fail.
- [ ] **Step 3:** Implement `Dockerfile.bug` and `m1_build_images.py`.
- [ ] **Step 4:** Run `pytest -q`, ruff. Expected: all pass.
- [ ] **Step 5: Smoke build** of one bug per distinct Python minor version among the survivors (e.g. `--only bugsinpy:thefuck-1`). Expected: `ok: true` in `data/m1/builds.jsonl`; `docker run --rm --network none cifixer-bugs/thefuck-1:buggy id` prints `uid=1500`. On a failure: systematic-debugging (root cause first), and log the error text in dev_notes.
- [ ] **Step 6:** Run the full build in the background (expect hours; it can resume). Expected: a `build` section in the funnel; `total_gb` under the cap.
- [ ] **Step 7:** Commit `benchmark/images/ benchmark/m1_build_images.py tests/test_m1_build_images.py benchmark/m1_funnel.json docs/dev_notes.md` → `M1: per-bug images`.

### Task 3: Offline, stability, runtime and fix-validation filter

**Files:**
- Create: `benchmark/m1_filter.py`
- Test: `tests/test_m1_filter.py`, fixtures `tests/fixtures/outputs/{pytest_new.txt, pytest_old.txt, unittest.txt, collection_error.txt}`

**Interfaces:**
- Consumes: `BugMeta`, `image_tag`, `Runner`, `run_argv`, and `data/m1/builds.jsonl` (`ok: true` rows).
- Produces (in `benchmark/m1_filter.py`):
  - `Signature = frozenset[tuple[str, str]]` (test_id, exception_type)
  - `parse_failure_signature(output: str) -> Signature`: pytest `FAILED <id> - <Exc>` summary lines; pytest failure sections (`____ test_name ____` plus the first `E   <Exc>` line, with the file taken from the section's traceback location); unittest `FAIL:`/`ERROR: <test> (<module.Class>)` blocks, where the exception is the last `<Exc>:` line of the traceback. All ids are returned in pytest node-id form via `to_node_id`.
  - `to_node_id(raw: str) -> str`: pytest ids pass through unchanged; a unittest dotted id `tests.test_black.BlackTestCase.test_x` becomes `tests/test_black.py::BlackTestCase::test_x` (the module path is everything before the first segment that starts with an uppercase letter or `test_` and is not a module)
  - `node_file(node_id: str) -> str`: the part before the first `::`
  - `@dataclass class RunResult`: `passed: bool`, `exit_codes: list[int]`, `signature: Signature`, `seconds: float`, `output_tail: str`
  - `run_version(image: str, commands: tuple[tuple[str, ...], ...], fixed: bool, timeout_s: int = 1200, runner: Runner = run_argv) -> RunResult`: `docker run -d --network none --user 1500:1500 --memory 2g --cpus 2 --pids-limit 512 <image> sleep infinity`. If `fixed`: `docker exec <c> git apply /work/bugsinpy/bug_patch.txt`. Then one `docker exec <c> <argv>` per command; `passed` only if every exit code is 0; always `docker rm -f <c>`.
  - `bug_test_files_command(bug: BugMeta) -> tuple[str, ...]`: `("python", "-m", "pytest", *bug.test_files)`, or `("python", "-m", "unittest", *<modules>)` when every `run_test.sh` line starts with `python -m unittest` (modules = test file paths with `/` → `.` and no `.py`)
  - `@dataclass class FilterResult`: `job_id`, `offline_ok: bool`, `stable: bool`, `runtime_ok: bool`, `fix_valid: bool`, `reject_reason: str | None`, `signature: list[tuple[str, str]]`, `provided_failing_tests: list[str]` (sorted node ids from the stable signature), `baseline_failures_on_fixed: list[str]` (node ids failing in the bug's test files on the fixed version), `runtime_s_median: float | None`
  - `evaluate_bug(bug: BugMeta, image: str, runs: int = 3, max_runtime_s: int = 600, runner: Runner = run_argv) -> FilterResult`. Order: 3 buggy runs (all must fail, with the same non-empty signature, where `node_file()` of every id is in `bug.test_files`); 3 fixed runs (all must pass); median buggy runtime ≤ `max_runtime_s`; then one run of `bug_test_files_command(bug)` on the fixed version for `baseline_failures_on_fixed`. A provided failing test that also shows up in the baseline means `reject_reason = "fixed_fails"`. `reject_reason` is one of `buggy_passes | wrong_reason | unstable_signature | fixed_fails | too_slow | patch_does_not_apply`.
  - `gate_decision(n_usable: int) -> str`: `"go" | "go_with_seeded" | "relax"` for ≥40, 25–39, <25
  - CLI: `python -m benchmark.m1_filter run` (resumable via `data/m1/filter.jsonl`; writes the `"filter"` section with counts per step and per reject reason, and `gate`). Afterwards, `docker rmi` the images of rejected bugs.

- [ ] **Step 1: Write failing tests:**
  - `test_signature_pytest_summary`, `test_signature_old_pytest_sections`, `test_signature_unittest`: each fixture output gives the expected set, e.g. `{("tests/rules/test_pip_unknown_command.py::test_get_new_command", "AssertionError")}`; the unittest fixture gives `{("tests/test_black.py::BlackTestCase::test_works_in_mono_process_only_environment", "AssertionError")}`
  - `test_to_node_id`: `"tests.test_black.BlackTestCase.test_x"` → `"tests/test_black.py::BlackTestCase::test_x"`; a pytest id is unchanged; `node_file("a/test_b.py::C::t") == "a/test_b.py"`
  - `test_bug_test_files_command`: a pytest bug gives `("python", "-m", "pytest", "tests/rules/test_pip_unknown_command.py")`; a unittest bug with `tests/test_black.py` gives `("python", "-m", "unittest", "tests.test_black")`
  - `test_provided_tests_and_baseline_recorded`: fake runs where buggy fails on `t1` and the fixed version's test-files run fails only on unrelated `t9` give `provided_failing_tests == ["…::t1"]` and `baseline_failures_on_fixed == ["…::t9"]`
  - `test_run_version_any_command_failing_fails`: a fake runner with exits `[0, 1]` for two commands gives `passed=False`; `docker rm -f` is called even when a command times out
  - `test_fixed_applies_patch_first`: with `fixed=True`, the `git apply` exec comes before the first command exec
  - `test_wrong_reason_rejected`: buggy runs whose signature is a collection error in a file outside `test_files` give `reject_reason == "wrong_reason"`
  - `test_unstable_rejected`: signatures differ across the 3 buggy runs → `"unstable_signature"`
  - `test_gate_decision`: 40 → `"go"`, 39 → `"go_with_seeded"`, 25 → `"go_with_seeded"`, 24 → `"relax"`
- [ ] **Step 2:** Run the tests. Expected: they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `pytest -q`, ruff. Expected: all pass.
- [ ] **Step 5:** Smoke `--only bugsinpy:thefuck-1`. Expected: a `FilterResult` with `offline_ok=stable=fix_valid=True`, and the signature naming the test in `run_test.sh`.
- [ ] **Step 6:** Full run in the background. Expected: a `filter` section and the `gate` value. **Stop and report the gate to the author** (with counts by reject reason) before Task 4 or 5.
- [ ] **Step 7:** Commit `benchmark/m1_filter.py tests/ benchmark/m1_funnel.json docs/dev_notes.md` → `M1: filter and gate`.

### Task 4 (only if the gate is `go_with_seeded` or `relax`): seeded mutations

**Files:** Create `benchmark/seeded/mutate.py`, `tests/test_seeded_mutate.py`.

**Interfaces:**
- Produces: `MUTATIONS = ("flip_comparison", "off_by_one", "swap_args", "wrong_default", "remove_return")`; `mutate_source(src: str, kind: str, seed: int) -> tuple[str, str] | None` (new source and a unified diff, or None if no site exists; AST-located, applied as text, one mutation); CLI `python -m benchmark.seeded.mutate --base JOB_ID --n N --seed 599`, which runs each mutant on the fixed version through `run_version` and keeps it only if it fails 3/3 with a stable signature and its revert passes. Seeded jobs get `seeded: true`, `source: "seeded"`, `job_id = "seeded:<project>-<bug_id>-<kind>-<n>"`, and the revert diff in `benchmark/fixes/`.

- [ ] Tests first: one per mutation kind on a small source string (exact before/after line); `None` when no site exists; the same seed gives the same mutant. Then implement, run on the fixed versions of frozen real bugs until 40 total is reached, commit `M1: seeded slice`.

### Task 5: Manifest freeze, OpenShell host README, M1 exit report

**Files:**
- Modify: `src/cifixer/schemas.py` (create): pydantic v2 `FailureSignature`, `HumanFix`, `Filters`, `Job`, `JobManifest`, with exactly the SPEC §7.1 field names, including `provided_failing_tests: list[str]` (non-empty for real and seeded jobs) and `baseline_failures_on_fixed: list[str]`
- Modify: `benchmark/m1_filter.py` (add `freeze` subcommand)
- Create: `benchmark/manifest/jobs.v1.json`, `benchmark/fixes/<job>.diff`
- Create: `deploy/openshell/README.md`
- Test: `tests/test_manifest.py`

**Interfaces:**
- Consumes: `FilterResult` rows, `BuildResult` rows, `BugMeta`.
- Produces: `freeze_manifest(results: list[FilterResult], builds: dict[str, BuildResult], bugs: dict[str, BugMeta], seed: int = 599, cap: int = 60) -> JobManifest`. `image_digest` is the local image ID (`sha256:…`, from `docker image inspect --format {{.Id}}`; local builds have no RepoDigest). `human_fix.diff_path` = `benchmark/fixes/<project>-<bug_id>.diff` (a copy of `bug_patch.txt`); `failing_command` = the single `run_test.sh` command as argv; when `run_test.sh` has several lines, `["bash", "-e", "/work/bugsinpy/run_test.sh"]` (stops at the first failing line with its exit code, matching `run_version`'s any-failure rule); `full_suite_command` = `bug_test_files_command(bug)` (Decision 4); `provided_failing_tests` and `baseline_failures_on_fixed` copied from the `FilterResult`; `failure_signature` = the first (sorted) entry of the stable signature. Tests: `test_failing_command_multi_line`, `test_manifest_carries_provided_tests` (a job built from a `FilterResult` has the same two lists) (a 2-line `run_test.sh` gives the `bash -e` form).

- [ ] **Step 1: Write failing tests:** `test_failing_command_multi_line`; `test_manifest_carries_provided_tests`; `test_manifest_roundtrip` (`JobManifest.model_validate_json` on a written file); `test_freeze_caps_at_60_deterministic` (70 passing → 60, the same 60 on two calls with seed 599); `test_freeze_rejects_unknown_fields` (`extra="forbid"`).
- [ ] **Step 2:** Run the tests. Expected: they fail. **Step 3:** Implement. **Step 4:** Run `pytest -q`, ruff. Expected: all pass.
- [ ] **Step 5:** `python -m benchmark.m1_filter freeze`. Expected: `jobs.v1.json` validates, its job count matches the funnel, and every `image_digest` matches `docker image inspect`.
- [ ] **Step 6:** Write `deploy/openshell/README.md`: the verified host setup from dev_notes 2026-12-02 (installer run as root with `SUDO_USER`, linger, the `user@1000.service` restart after Docker integration, `gateway.toml` bridge mode, profile import, provider create, sandbox create flags).
- [ ] **Step 7 (verification-before-completion):** Fresh `pytest -q`, `ruff check .`, `ruff format --check .`; print the funnel (metadata → build → filter → frozen) from `m1_funnel.json`; record the gate decision and the skills used (writing-plans, executing-plans, verification-before-completion, systematic-debugging if used) in `docs/dev_notes.md`.
- [ ] **Step 8:** Commit and push `M1: frozen jobs.v1.json`, then **stop and give the M1 exit report** (what was built, exact commands, test output, evidence files `benchmark/m1_funnel.json` and `benchmark/manifest/jobs.v1.json`).
