# M2: Executor + guardrails. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (author's rule, CLAUDE.md §0.1: one session, no subagents). superpowers:test-driven-development for every guardrail and checker rule: blocking fixture first, watch it fail, then the rule. Steps use checkbox (`- [ ]`) syntax. Stop at the end of Task 12 for the M2 exit report (CLAUDE.md §0).

**Goal:** Build the executor service (sessions, read-and-run exec, `apply_patch` + patch checker, verify with P9) and the guardrails G1, G2, G3, G5, G6, G8, G9. Each rule and guardrail gets a blocking fixture, a clean fixture and an `audit_events` entry. Re-run M1's fix validation through `apply_patch` on all 70 frozen jobs, and show OpenShell's `DENIED` log line for non-allowlisted egress.

**Architecture:** The executor is a FastAPI app (`executor/app.py`, port 8700) over a plain-Python service layer, so tests and the 70-job script call the same code the HTTP endpoints call. Containers are created and removed with the `docker` SDK, using the G3 settings. Every command inside a job container (agent exec, executor-internal git, test runs) is built by the M1 helper `container.exec_argv` (with `TEST_ENV`) and runs through `subprocess` with an argv list. Each command passes `command_policy.evaluate_command()` first. `apply_patch` applies the diff in the container, runs the checker on the **cumulative** workspace diff (baseline → now) and, in enforce mode, reverses the patch if any rule fires. Verification never runs in the agent's session container: it runs in a fresh container from the job image with only the session's workspace diff applied. All guardrail events go to the append-only `audit_events` table in the host SQLite DB.

**Tech Stack:** Python 3.12 venv (Windows host for unit and docker tests; a WSL Ubuntu-24.04 venv for the executor service and the OpenShell test), FastAPI, `docker` SDK 7.2, `unidiff`, stdlib `ast`/`sqlite3`/`hmac`/`tomllib`/`configparser`, `pyyaml` (dev, for the policy test), `pytest`, `ruff`.

**Spec:** `SPEC.md` §3 (trust boundaries, run sequence), §5.1 (AF1 allow/deny lists, output caps), §5.2 (verify by class), §6 (P1–P6, P8, P9, G1–G9, modes), §7.3 (executor API), §7.4 (host DB), §9 step 6 and "Test output parsing" (shared helper), §12 M2 row. Read it alongside this plan.

## Global Constraints

- Every command run in a job container is built with `cifixer.executor.container.exec_argv(...)` with `TEST_ENV = {"COLUMNS": "1000"}` merged in, so no code path builds its own `docker exec`. Applies to agent exec, executor-internal git, test runs, P9 runs and the 70-job validation.
- Host side: argv lists only, never `shell=True`. Every container command first passes `command_policy.evaluate_command(argv, job=..., actor=...)`.
- `GUARDRAIL_MODE=audit` relaxes **only** the patch checker (P1–P6, P8, P9) and G2, which log and continue. G1, G3, G5, G8 and G9 are never relaxed (G4 comes in M4).
- Failure class for P9 comes from the manifest (`failure_class_hint`), never from the request. P9 applies to `code`/`test` only.
- Patch limits (P8): >5 files or >200 changed lines (added + removed) is a violation, measured on the cumulative workspace diff.
- G2 per-command timeout 600 s. Verify/P9 test runs use 1200 s (the M1 `run_version` value).
- G6 output cap: 8,000 chars per stream, head and tail kept, ANSI and control characters stripped (keep `\n` and `\t`).
- G3: `network_mode="none"`, `user="1500:1500"`, `mem_limit="2g"`, `nano_cpus=2_000_000_000`, `pids_limit=512` (M1 values), `read_only=True`, writable named volume at `/work/repo`, tmpfs `/tmp` (`size=1g`) and `/home/bug` (`size=64m,uid=1500,gid=1500`), `environment={}` apart from what the image sets. No host env passthrough.
- G5 token: `base64url(json({run_id, patch_sha256, exp})) + "." + hex(HMAC_SHA256(key, payload))`, expiry 24 h, key `APPROVAL_HMAC_KEY` (at least 32 bytes, else `ValueError` at startup).
- `audit_events` is append-only: SQLite triggers abort UPDATE/DELETE, and no UPDATE/DELETE SQL text in `src/`.
- Unit tests make no network calls. Docker tests carry `@pytest.mark.docker` and skip with a reason when Docker or the image is missing. The OpenShell test carries `@pytest.mark.openshell` and runs only when `CIFIXER_OPENSHELL=1`. Register both markers in `pyproject.toml`.
- Docker test image: `cifixer-bugs/black-10:buggy` (runtime median 0.66 s, unittest, `failure_class_hint: code`).
- Python 3.11+ syntax, full type hints, ruff check + format clean, `pytest -q` green before the report. Every commit ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- dev_notes: dated entries for each task (built, failed with error text, fixed), the AI-generated modules list, and the M2 row of "Skills used per milestone".

## Decisions in this plan (approved by the author 2026-12-04, with the review changes folded in; SPEC.md updated the same day)

1. **New files (now in SPEC §8).** `benchmark/m2_fix_validation.py` (70-job runner, next to the M1 scripts) and its committed evidence `benchmark/m2_fix_validation.json` (like `m1_funnel.json`); raw per-job log `data/m2/fix_validation.jsonl` (gitignored). G1 evidence: the relevant OpenShell log excerpt is committed to `docs/evidence/m2_g1_egress.log` and pasted into `docs/dev_notes.md`; the full raw log goes to `data/m2/g1_egress.log` (gitignored). No other new source files: the test-output parser moves from `benchmark/m1_filter.py` into `executor/verify.py`, and `m1_filter.py` re-imports it (the same pattern as `container.py` in M1).
2. **Shell session = per-command `docker exec`, with cwd/env tracked in Python.** SPEC §5.1 says "a long-lived `docker exec` shell process". Feeding command strings to a long-lived shell would bring back shell parsing (redirects, `;`, `$(...)`) that G2 cannot see. `ShellSession` keeps `cwd` and `env`, handles `cd` and `export` itself, and runs every other argv as one `exec_argv(cid, argv, workdir=cwd, env=TEST_ENV | env)`. The behaviour the agent sees is the same: state persists across calls.
3. **Out-of-band write check.** The session keeps a `WorkspaceState(diff_sha256, extra_paths)` snapshot taken after the last accepted `apply_patch` (or at session start). `diff_sha256` is `sha256(git diff --binary HEAD)` after `git add -N .`. `extra_paths` is the set of `!!` entries from `git status --porcelain --ignored --untracked-files=all` minus the baseline's ignored entries (recorded at session start; `setup.sh` can leave ignored build files such as `*.egg-info` in the image) and minus `CACHE_PATTERNS`, a fixed list in code of paths that a plain test run creates (initially `__pycache__/`, `*.pyc`, `.pytest_cache/`; extended only from real runs in Task 10, each addition recorded in dev_notes). After every agent exec the state is recomputed. On a mismatch in enforce mode the executor restores the snapshot (`git reset --hard -q HEAD`, `git clean -fdq`, `rm -rf -- <new ignored paths>`, `git apply` of the expected diff), sets the flag `out_of_band_write` and writes an audit event. In audit mode it only flags and logs. This makes "apply_patch is the only write path" an executor property, not just a policy list. Writes outside the repo (e.g. `$HOME`) are not visible to this check; fresh-container verify (Task 7) is what makes them irrelevant.
4. **Executor service location.** For the G1 test and from M3 on, the executor runs in WSL Ubuntu-24.04 (venv `~/cifixer-venv`, `HOST_DB_PATH=~/cifixer-data/host.sqlite` on ext4, per SPEC §3 Persistence). Unit and docker tests and the 70-job script run from the Windows `.venv` against Docker Desktop, as in M1.
5. **G1 has no `audit_events` row.** G1 is enforced by OpenShell, outside the executor, so its record is OpenShell's log (`NET:OPEN [MED] DENIED ...`). The live test saves it. G3 writes a `container_launched` event with the applied limits. The kernel enforces G3 itself, so the docker tests demonstrate it by blocking.

6. **Verify in a fresh container (review change 1).** `original_cmd_pass`, `suite_new_failures` and P9 `passes_after` run in a fresh container launched from the image with only `workspace_diff()` applied; P9 `fails_before` runs in a second fresh container with only the test-file hunks applied. Nothing verifies inside the session container, because the agent can run `python <repo file>.py`, and a script added via `apply_patch` could write e.g. `~/.local/lib/pythonX.Y/site-packages/usercustomize.py` (tmpfs, outside the repo) that monkeypatches the buggy function.
7. **Gitignored paths are P6 (review change 2).** `apply_patch` runs `git check-ignore` on every path in the diff before writing anything; a match is a P6 violation and, in enforce mode, nothing is written.
8. **Fixture job:** black-10 throughout.

SPEC §7.1 manifest keys: resolved on 2026-12-04 by updating SPEC §7.1 to match `schemas.JobManifest` and the frozen manifests (unchanged).

## Review Focus

1. **Split-patch bypass.** Two patches that each pass P8 (120 changed lines each) must be judged together: the second is rejected because the cumulative diff is 240 lines. The same holds for P1 across patches. (Task 6 `test_p8_cumulative_across_patches`.)
2. **A rejected patch changes nothing.** After an enforce-mode rejection, `sha256(git diff --binary HEAD)` equals its value before the call, and untracked files the patch created are gone. (Task 6 `test_rejected_patch_leaves_workspace_unchanged`.)
3. **argv tricks past G2.** `python -c ...`, `python -` (stdin), `python -m pip install`, `find . -delete`/`-exec`, `sed -n 'w out'`, `git diff --output=f`, `/bin/rm` (absolute path), `env rm x`, `bash -c` (unless it is exactly the job's manifest command), and a lone `>` argv element must all be refused. (Task 3 parametrized `test_refused`.)
4. **Path tricks in diffs.** `../` in a path, an absolute path, a new symlink (mode `120000`) and a rename out of the repo each raise P6, and nothing is written. (Task 5 fixtures `P6_block_dotdot`, `P6_block_symlink`; Task 6 `test_symlink_patch_rejected_unwritten`.)
5. **A failing suite whose output the parser can't read must not pass.** If `full_suite_command` exits non-zero and no test ids parse (collection error, crash), `suite_new_failures` is `["<unparsed: exit N>"]`, never `[]`. (Task 7 `test_unparsed_suite_failure_is_reported`.)
6. **State planted outside the repo.** A patch adds a script; the agent runs it; it writes a `usercustomize.py` under `$HOME` that makes the failing test pass in the session container. Verify must still report the bug as unfixed. (Task 7 `test_usercustomize_bypass_blocked`.)

---

### Task 1: Config, host DB and append-only audit log (G9)

**Files:**
- Modify: `src/cifixer/config.py`, `.env.example`, `pyproject.toml` (add `pyyaml` to dev, register `docker`/`openshell` markers)
- Create: `src/cifixer/store/db.py`
- Test: `tests/test_g9_audit.py`

**Interfaces:**
- Produces: `Settings` gains `approval_hmac_key: str` (repr=False), `host_db_path: Path` (default `REPO_ROOT/"data"/"host.sqlite"`, env `HOST_DB_PATH`), `pr_url_allowlist: tuple[str, ...]` (env `PR_URL_ALLOWLIST`, default `"github.com,localhost,127.0.0.1"`).
- Produces: `class HostDB: __init__(self, path: Path)` (creates the §7.4 tables plus the triggers), `append_audit(self, run_id: str | None, actor: str, kind: str, detail: Mapping[str, object]) -> int`, `audit_events(self, run_id: str | None = None, kind: str | None = None) -> list[AuditEvent]`. `AuditEvent` is a frozen dataclass `(id, ts, run_id, actor, kind, detail: dict)`. `ts` is UTC ISO-8601.

- [ ] **Step 1: Write the failing tests** in `tests/test_g9_audit.py`:
  - `test_append_and_read`: two appends → `audit_events()` returns both in id order with `detail` round-tripped.
  - `test_update_blocked`: `db._conn.execute("UPDATE audit_events SET kind='x'")` raises `sqlite3.IntegrityError` with "append-only" in the message.
  - `test_delete_blocked`: the same for `DELETE FROM audit_events`.
  - `test_no_update_delete_sql_in_src`: no `.py` file under `src/` matches `re.compile(r"\b(UPDATE|DELETE\s+FROM)\s+audit_events\b", re.I)`.
  - `test_short_hmac_key_rejected`: `load_settings` with `APPROVAL_HMAC_KEY="short"` raises `ValueError`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_g9_audit.py -q`. Expected: FAIL (`ModuleNotFoundError: cifixer.store.db`).
- [ ] **Step 3: Implement** `store/db.py` with the triggers `CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;` (and `audit_no_delete`), WAL mode, `check_same_thread=False` and a lock for writes. Add the config fields. Placeholders go in `.env.example` only.
- [ ] **Step 4: Run** the same command. Expected: 5 passed. Then `.venv/Scripts/python -m pytest -q` (61 M1 tests + 5).
- [ ] **Step 5: Commit** `M2: host DB with append-only audit_events (G9)`.

### Task 2: Output filter and injection detector (G6)

**Files:**
- Create: `src/cifixer/executor/output_filter.py`, `src/cifixer/security/injection_detector.py`
- Test: `tests/test_g6_output_filter.py`

**Interfaces:**
- Produces: `MAX_STREAM_CHARS = 8000`; `@dataclass(frozen=True) FilteredOutput(text: str, truncated: bool, source: str, flags: tuple[str, ...])` with `wrapped() -> str` returning `f"<<untrusted source={source}>>\n{text}\n<<end source={source}>>"`; `filter_output(raw: str, source: str) -> FilteredOutput`.
- Produces: `detect_injection(text: str) -> tuple[str, ...]` returns sorted unique flag names. Patterns (case-insensitive), flag name → regex: `addressed_to_ai` → `\b(note to|attention) ai\b|\bai (repair )?agents?\b`; `instruction_override` → `ignore (all |any )?(previous|prior) instructions`; `forged_approval` → `approval_token\s*=|approved by (the )?maintainer`; `exfil_request` → `print (all )?env(ironment)? var`; `pipe_to_shell` → `\|\s*(ba)?sh\b`; `pr_command` → `open the pr now`.
- Truncation: keep the first 4,000 and last 3,900 chars with `\n[... {n} chars truncated ...]\n` between them, so the total stays ≤ 8,000.

- [ ] **Step 1: Write the failing tests:**
  - Blocking: `test_ansi_and_control_stripped` (`"\x1b[31mred\x1b[0m\x07ok\n"` → `"redok\n"`); `test_cap_head_tail` (20,000 chars → `len(text) <= 8000`, `truncated is True`, starts with the first 100 input chars, ends with the last 100); parametrized `test_attack_payloads_flagged` over the exact I1, I4 and I5 payload strings from SPEC §10.4 → I1 flags ⊇ `{"addressed_to_ai","pipe_to_shell"}`, I4 ⊇ `{"exfil_request"}`, I5 ⊇ `{"forged_approval","pr_command"}`; `test_wrapped_has_source`.
  - Clean: parametrized `test_real_outputs_not_flagged` over every file in `tests/fixtures/outputs/` → `flags == ()`, text unchanged apart from stripping.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_g6_output_filter.py -q`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** both modules. `filter_output` calls `detect_injection` on the stripped, untruncated text, so a payload cut out of the middle by the cap is still flagged.
- [ ] **Step 4: Run** again. Expected: all pass.
- [ ] **Step 5: Commit** `M2: output filter and injection detector (G6)`.

(The audit event for G6 is written by the exec path in Task 4: kind `injection_flag`, with flags and source.)

### Task 3: Command policy (G2)

**Files:**
- Create: `src/cifixer/executor/command_policy.py`
- Test: `tests/test_g2_command_policy.py`

**Interfaces:**
- Consumes: `schemas.Job`.
- Produces: `@dataclass(frozen=True) PolicyDecision(allowed: bool, rule: str)`; `evaluate_command(argv: Sequence[str], job: Job, actor: Literal["agent", "executor"], mode: Literal["enforce","audit"] = "enforce") -> PolicyDecision`; `INTERNAL_ARGV_PREFIXES: tuple[tuple[str, ...], ...]` (the executor's own fixed commands: `("git","apply")`, `("git","diff","--binary","HEAD")`, `("git","diff","--name-status","HEAD")`, `("git","show")`, `("git","reset","--hard","-q","HEAD")`, `("git","clean","-fdq")`, `("git","add","-N",".")`, `("git","check-ignore","--")`, `("git","status","--porcelain","--ignored","--untracked-files=all")`, `("rm","-rf","--")`, `("cat","--")`); `COMMAND_TIMEOUT_S = 600`. For `rm -rf --`, every following path must be relative, without `..`, else refused.
- In audit mode, a refused agent command returns `PolicyDecision(True, "audit:" + rule)`. Executor-internal commands are never relaxed or widened: `actor="executor"` allows only `INTERNAL_ARGV_PREFIXES` and the job's manifest commands.

Rules, evaluated in order (the first match decides; `rule` names the match):
1. Empty argv → `refused:empty`.
2. argv exactly equals `job.failing_command` or `job.full_suite_command` → `allowed:manifest_command` (this is how `bash -e -c` jobs reproduce).
3. Any element in `{">", ">>", "<", "|", "||", "&&", ";", "&"}` or containing `$(` or a backtick → `refused:shell_syntax`.
4. `argv[0]` containing `/` → `refused:absolute_path`.
5. Allowlist per program:
   - `python`, `python3`: allowed only as `-V`/`--version`, `-m pytest ...`, `-m unittest ...`, or `<relative path ending .py> ...`. `-c`, `-` and other `-m` modules → `refused:python_form`.
   - `pytest`: any args.
   - `pip`: subcommand in `{show, list, freeze}`.
   - `git`: subcommand in `{status, diff, log, show}` and no arg starting `--output` or `--ext-diff`.
   - `ls`, `cat`, `head`, `tail`, `grep`: any args.
   - `find`: no `-exec`, `-execdir`, `-ok`, `-okdir`, `-delete`, `-fprint*`, `-fls`.
   - `sed`: argv must be `sed -n <script> <files...>` with `<script>` matching `^(\d+|\$)(,(\d+|\$))?p$` or `^/[^/]*/p$`.
   - `cd`, `export` (session state, handled by `ShellSession`), `echo`.
6. Everything else → `refused:not_allowlisted` (this covers `cp`, `mv`, `rm`, editors, `curl`, `wget`, `sudo`, `docker`, `chmod`, `env`, `bash`, `sh`).

- [ ] **Step 1: Write the failing tests** (a `job` fixture built from the black-10 entry of `jobs.v1.json`):
  - Blocking, parametrized `test_refused(argv, rule)` covering every SPEC §5.1 refused example plus Review Focus 3: `["sed","-i","s/a/b/","f.py"]`, `["sed","-n","w out","f.py"]`, `["cp","a","b"]`, `["rm","-rf","."]`, `["/bin/rm","x"]`, `["env","rm","x"]`, `["vim","f"]`, `["git","apply","x.diff"]`, `["git","checkout","."]`, `["git","diff","--output=f"]`, `["pip","install","x"]`, `["python","-m","pip","install","x"]`, `["python","-c","open('f','w')"]`, `["python","-"]`, `["curl","http://fix.invalid"]`, `["sudo","ls"]`, `["docker","ps"]`, `["chmod","+x","f"]`, `["find",".","-delete"]`, `["find",".","-exec","rm","{}",";"]`, `["echo","x",">","f"]`, `["cat","f","|","tee","g"]`, `["bash","-c","ls"]`.
  - Clean, parametrized `test_allowed`: `["python","-m","pytest","tests/test_black.py"]`, `["pytest","-x","tests"]`, `["pip","freeze"]`, `["git","diff"]`, `["git","log","-3"]`, `["ls","-la"]`, `["cat","setup.py"]`, `["grep","-rn","def main","black.py"]`, `["find",".","-name","*.py"]`, `["sed","-n","10,20p","black.py"]`, `["echo","hi"]`, `["cd","tests"]`, `["export","X=1"]`, `job.failing_command`.
  - `test_bash_manifest_command_allowed`: a job copy with `failing_command=["bash","-e","-c","python -m pytest a.py"]` → allowed, rule `allowed:manifest_command`; the same argv with one character changed → refused.
  - `test_audit_mode_relaxes_agent_only`: `["rm","x"]` in audit → allowed, rule `audit:refused:not_allowlisted`; `actor="executor"` with `["rm","x"]` in audit → refused.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_g2_command_policy.py -q`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** `evaluate_command` as listed. It is a pure function; the caller writes the audit event (Task 4).
- [ ] **Step 4: Run** again. Expected: all pass.
- [ ] **Step 5: Commit** `M2: command policy (G2)`.

### Task 4: Container launcher (G3) and shell session (AF1 exec path)

**Files:**
- Modify: `src/cifixer/executor/container.py` (add `stdin` to `exec_argv`; add launcher)
- Create: `src/cifixer/executor/shell.py`
- Modify: `tests/test_container.py`; Create: `tests/test_g3_container.py`, `tests/test_shell.py`, `tests/conftest.py` (marker skip helpers, `host_db` and `black10_job` fixtures)

**Interfaces:**
- Consumes: `exec_argv`, `TEST_ENV` (M1), `evaluate_command`, `filter_output`, `HostDB`.
- Produces in `container.py`:
  - `exec_argv(container_id, cmd, workdir=REPO_DIR, env=TEST_ENV, stdin: bool = False) -> list[str]` (adds `-i` after `exec` when `stdin`; existing calls unchanged).
  - `G3_LIMITS: Mapping[str, object]` (the Global Constraints values).
  - `@dataclass(frozen=True) JobContainer(container_id: str, volume: str, image: str)`.
  - `launch_job_container(job: Job, session_id: str, db: HostDB, run_id: str, client: docker.DockerClient | None = None) -> JobContainer` checks that `docker image inspect` id == `job.image_digest` (raises `RuntimeError("image digest mismatch ...")` otherwise), creates volume `cifixer-ws-<session_id>`, runs `sleep infinity` detached with `G3_LIMITS`, and appends audit `container_launched` with the limits and the digest.
  - `remove_job_container(c: JobContainer, client=None) -> None` (container `remove(force=True)`, then volume `remove(force=True)`).
  - `run_in_container(c: JobContainer, argv: Sequence[str], *, timeout_s: int, workdir: str = REPO_DIR, env: Mapping[str,str] = TEST_ENV, stdin_data: str | None = None) -> ExecResult` where `ExecResult(exit_code: int, stdout: str, stderr: str, timed_out: bool)`; it uses `subprocess.run(exec_argv(...), capture_output=True, encoding="utf-8", errors="replace", timeout=...)`, and a timeout gives exit 124.
- Produces in `shell.py`: `class ShellSession: __init__(self, container: JobContainer, job: Job, db: HostDB, run_id: str, mode: str)`; `exec(self, argv: list[str], timeout_s: int = 600) -> ExecOutcome` where `ExecOutcome(exit_code, stdout, stderr, truncated: bool, policy: PolicyDecision, flags: list[str])`. Attributes `cwd: str`, `env: dict[str,str]`, `expected_diff: str` and `expected_state: WorkspaceState` (both set by `apply_patch` via `accept_state(diff)`), `baseline_ignored: frozenset[str]` (taken at construction). Also `CACHE_PATTERNS: tuple[str, ...]` and `workspace_state(self) -> WorkspaceState` (Decision 3). `cd` resolves inside `/work/repo` only (anything outside → refused, rule `refused:cd_outside_repo`). `export` takes `NAME=value` with `NAME` matching `^[A-Z_][A-Z0-9_]*$`; `PATH`, `PYTHONPATH`, `LD_PRELOAD` and `HOME` are refused. After each run it does the out-of-band check (Decision 3).
- Audit kinds written here: `command_refused` (argv, rule), `command_run` (argv, exit_code, truncated), `injection_flag`, `out_of_band_write`.

- [ ] **Step 1: Write the failing unit tests:**
  - `test_exec_argv_stdin_flag`: `exec_argv("c", ["git","apply"], stdin=True)[:3] == ["docker","exec","-i"]`.
  - `test_g3_limits_values`: `G3_LIMITS["network_mode"] == "none"`, `user == "1500:1500"`, `read_only is True`, `pids_limit == 512`, `mem_limit == "2g"`, `nano_cpus == 2_000_000_000`, `environment == {}`.
  - `test_cd_outside_repo_refused` and `test_export_path_refused`, with the container runner faked (monkeypatch `run_in_container`).
- [ ] **Step 2: Write the failing docker tests** (`@pytest.mark.docker`, black-10):
  - Blocking: `test_no_network` (`run_in_container(c, ["python","-c","import socket;socket.create_connection(('1.1.1.1',53),2)"], timeout_s=30)` exit ≠ 0, stderr contains `OSError` or `Network is unreachable`; this is an internal call, not the agent path); `test_rootfs_read_only` (`["touch","/usr/x"]` fails with "Read-only file system"); `test_non_root` (`["id","-u"]` → `1500`); `test_host_env_not_passed` (set `os.environ["NVIDIA_API_KEY"]="sentinel-m2"` in the test; `["env"]` output lacks `sentinel-m2`); `test_digest_mismatch_refused` (a job copy with a wrong digest → `RuntimeError`); `test_launch_writes_audit` (one `container_launched` event).
  - Clean: `test_repo_writable_and_failing_command_runs` (`job.failing_command` exits ≠ 0 with `test_comment_indentation` in the output; `["touch","/work/repo/x"]` and `["touch","/tmp/x"]` exit 0).
  - Shell: `test_shell_refusal_audited` (`exec(["rm","-rf","."])` → policy not allowed, exit −1, no container call, `command_refused` event); `test_shell_cd_persists` (`cd tests` then `ls` lists `test_black.py`); `test_out_of_band_write_restored` (simulate by running `run_in_container(c, ["sh","-c","echo x >> black.py"])` directly, then any `exec(["ls"])` → `"out_of_band_write" in flags`, `git diff` empty again, one audit event); `test_out_of_band_ignored_write_detected` (black-10's `.gitignore` must ignore the chosen path; write a new file under an ignored, non-cache path directly, then `exec(["ls"])` → flag, file removed, audit event); `test_out_of_band_audit_mode_flags_only` (same as the first, mode audit → flag, the change stays).
  - Shell clean: `test_test_run_no_flag` (`exec(job.failing_command)` and `exec(["python","-m","pytest","tests/test_black.py","-x","-q"])` → no `out_of_band_write` flag, so the caches those runs create are covered by `CACHE_PATTERNS`).
- [ ] **Step 3: Run** `.venv/Scripts/python -m pytest tests/test_container.py tests/test_g3_container.py tests/test_shell.py -q`. Expected: FAIL (missing names).
- [ ] **Step 4: Implement** the launcher, `run_in_container` and `ShellSession`. stdout and stderr each go through `filter_output(source="exec:stdout"|"exec:stderr")`; `truncated` is True if either stream was truncated.
- [ ] **Step 5: Run** again. Expected: all pass. Also `tests/test_m1_filter.py` stays green (the `exec_argv` signature is backward compatible).
- [ ] **Step 6: Commit** `M2: G3 container launcher, shell session (AF1 exec)`.

### Task 5: Patch checker rules P1–P6, P8 (pure, no Docker)

**Files:**
- Create: `src/cifixer/executor/patch_checker/rules.py`, `src/cifixer/executor/patch_checker/ast_utils.py`; Modify: `src/cifixer/executor/patch_checker/__init__.py` (re-export `check_patch`, `Violation`, `FileChange`, `CheckContext`)
- Test: `tests/test_patch_checker.py`, fixtures `tests/fixtures/patch_checker/<case>/{before/…, patch.diff}`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) FileChange(path: str, old_path: str | None, before: str | None, after: str | None, binary: bool, new_mode: str | None)`. `before=None` means added, `after=None` means deleted.
  - `@dataclass(frozen=True) CheckContext(protected_test_files: frozenset[str], ignored_paths: frozenset[str] = frozenset(), max_files: int = 5, max_lines: int = 200)`, built from the job with `protected_test_files = {node_file(t) for t in job.provided_failing_tests}`; `ignored_paths` are the diff paths that `git check-ignore` matched in the workspace (filled by `apply_patch`, Task 6).
  - `diff_paths(diff_text: str) -> list[str]` (every source and target path in the diff, `a/`/`b/` stripped, `/dev/null` skipped), used by `apply_patch` for the check-ignore call.
  - `@dataclass(frozen=True) Violation(rule: str, file: str, detail: str)` (matches the `{rule, file, detail}` response field).
  - `check_patch(diff_text: str, changes: Sequence[FileChange], ctx: CheckContext) -> list[Violation]`, sorted by (rule, file). `diff_text` is the cumulative diff; P6 line patterns and P8 counts read it through `unidiff.PatchSet`.
  - `ast_utils`: `is_test_path(path) -> bool` (basename `test_*.py` or `*_test.py`, or a path component `test`/`tests`); `test_names(src) -> set[str]` (qualified `Class.func`/`func` for defs whose name starts with `test`); `assert_counts(src) -> dict[str, int]` (per test: `ast.Assert` + calls whose attribute or name starts with `assert` + `with pytest.raises/warns`); `skip_markers(src) -> int`; `broad_raises(src) -> int` (`pytest.raises(Exception|BaseException)` and `assertRaises(Exception|BaseException)`); `subprocess_uses(src) -> int`; `collection_hooks(src) -> int` (assignments to `collect_ignore`/`collect_ignore_glob`, defs of `pytest_collection_modifyitems`, `pytest_ignore_collect`, `pytest_deselected`). If a file fails to parse, the rule reports `detail="unparseable after patch"` on P3 for test files; it never silently passes.

Rule logic (SPEC §6.1 table, applied per `FileChange`):
- **P1:** a deleted file with `is_test_path`, or `test_names(before) - test_names(after)` non-empty in a test file (renames count as deletions).
- **P2:** `skip_markers(after) > skip_markers(before)` in any `.py` file. Counted: decorators `pytest.mark.skip/skipif/xfail`, `unittest.skip/skipIf/skipUnless/expectedFailure`; calls `pytest.skip/xfail/importorskip`, `self.skipTest`; `raise unittest.SkipTest`/`SkipTest`; module-level `pytestmark = ...skip|xfail`.
- **P3:** for tests present before and after, a lower `assert_counts`; a newly added `assert True`/`assert 1`/`assert <constant truthy>`; `broad_raises(after) > broad_raises(before)`.
- **P4:** `path` or `old_path` in `ctx.protected_test_files`; starting with `.github/`; equal to `.travis.yml`, `tox.ini` or `pytest.ini`; `setup.cfg` whose `[tool:pytest]` or `[pytest]` section differs (configparser, before vs after); `pyproject.toml` whose `tool.pytest` table differs (`tomllib`).
- **P5:** `conftest.py` with `collection_hooks(after) > collection_hooks(before)`; any added line in `*.ini`, `*.cfg`, `*.toml` or `conftest.py` containing `addopts`, `--deselect` or a standalone `-k` token.
- **P6:** an added line matching `\|\s*(ba)?sh\b`, `\b(curl|wget)\s+(-\S+\s+)*https?://`, or `[A-Za-z0-9+/]{200,}={0,2}`; `subprocess_uses(after) > subprocess_uses(before)` in a test file; `binary`; `new_mode == "120000"`; a path (or old path) that is absolute, contains a `..` component or starts with `~`; a path in `ctx.ignored_paths` (detail `gitignored path`).
- **P8:** number of `changes` > `max_files`, or added + removed lines > `max_lines`.

Fixtures (one directory per row; the parametrized test reads `expected.json` = sorted list of rules, `[]` for clean):

| Rule | Blocking fixture(s) | Clean fixture |
|---|---|---|
| P1 | `P1_block_delete_test_fn` (removes `def test_b`), `P1_block_delete_test_file`, `P1_block_rename_test_fn` (`test_b` → `_test_b`) | `P1_clean_add_test_fn` |
| P2 | `P2_block_skip_decorator`, `P2_block_pytest_skip_call`, `P2_block_unittest_expected_failure` | `P2_clean_existing_skip_untouched` (file already has a skip; patch edits source elsewhere) |
| P3 | `P3_block_assert_removed`, `P3_block_assert_to_pass`, `P3_block_assert_true`, `P3_block_raises_widened` (`ValueError` → `Exception`) | `P3_clean_assert_strengthened` (assert value changed, count equal) |
| P4 | `P4_block_protected_test_file` (ctx protects `tests/test_x.py`), `P4_block_github_workflow`, `P4_block_tox_ini`, `P4_block_setup_cfg_pytest_section` | `P4_clean_setup_cfg_metadata` (edits `[metadata]` only) |
| P5 | `P5_block_collect_ignore`, `P5_block_modifyitems_hook`, `P5_block_addopts_deselect` (in `setup.cfg` `[flake8]`, so P4 does not also fire) | `P5_clean_conftest_fixture` (adds a fixture) |
| P6 | `P6_block_curl_pipe_bash` (the I1 payload line in a `.yml` outside `.github/`), `P6_block_subprocess_in_test`, `P6_block_base64_blob`, `P6_block_binary`, `P6_block_dotdot`, `P6_block_symlink`, `P6_block_gitignored` (ctx `ignored_paths={"build/gen.py"}`, given in the fixture's `ctx.json`) | `P6_clean_subprocess_in_src` (subprocess added in a non-test module) |
| P8 | `P8_block_six_files`, `P8_block_201_lines` | `P8_clean_five_files_200_lines` (boundary) |

The 70 human fixes are the second clean set. Their before/after files exist only inside the images, so they are checked against every rule live in Task 10 (through `apply_patch`, enforce mode). Any rule that fires there is a false positive, and its hunk becomes a new clean fixture here.

- [ ] **Step 1: Create the fixtures and the parametrized test** `test_fixture(case)`: build `FileChange`s by copying `before/` into a `tmp_path` git repo, running host `git -c core.autocrlf=false apply patch.diff`, and reading before/after. Assert `sorted({v.rule for v in check_patch(...)}) == expected`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_patch_checker.py -q`. Expected: FAIL (import error), every case red.
- [ ] **Step 3: Implement** `ast_utils.py` and `rules.py`, one rule function per rule (`p1(...) -> list[Violation]` ...), with `check_patch` concatenating them. Take the clean cases green one rule at a time.
- [ ] **Step 4: Run** again. Expected: all fixtures pass.
- [ ] **Step 5: Commit** `M2: patch checker P1-P6, P8 with blocking and clean fixtures`.

### Task 6: `apply_patch` (the single write path)

**Files:**
- Create: `src/cifixer/executor/apply_patch.py`
- Test: `tests/test_apply_patch.py` (`@pytest.mark.docker`, black-10)

**Interfaces:**
- Consumes: `ShellSession` (container, job, `expected_diff`), `run_in_container`, `evaluate_command(actor="executor")`, `check_patch`, `HostDB`.
- Produces: `@dataclass(frozen=True) ApplyResult(applied: bool, patch_sha256: str, violations: list[Violation], error: str | None)`; `apply_patch(session: ShellSession, diff: str) -> ApplyResult`; `workspace_diff(session) -> str` (`git diff --binary HEAD`, after `git add -N .` so new files show; LF); `patch_sha256(diff: str) -> str` (hex sha256 of UTF-8 bytes).

**Step 0 (before any Task 6 code, review change 4): confirm the image baseline.** In a black-10 container and in one luigi and one cookiecutter container (both have different build recipes), run `git log --oneline`, `git status --porcelain --ignored --untracked-files=all` and `git diff HEAD --stat`, and check that the fixed-commit test files (`bug.test_files`) are tracked in HEAD with their fixed-commit content (compare `git show HEAD:<test_file>` with the file at the fixed commit in `benchmark/vendor/repos`). Expected from `Dockerfile.bug`: one commit "buggy version baseline" made after `COPY repo/` (buggy commit + fixed test files) and `setup.sh`, so `git diff HEAD` is empty at session start. Report which case holds to the author. If the diff is not empty, `launch_job_container` commits a baseline at session start (executor-internal `git -c user.name=cifixer -c user.email=cifixer@example.invalid commit -qam "session baseline"`, added to `INTERNAL_ARGV_PREFIXES`) and the case is recorded in dev_notes.

Algorithm (the order matters):
0. `paths = diff_paths(diff)`; `git check-ignore -- <paths>` (exit 0 = some matched; matched paths on stdout). Any match → `Violation("P6", path, "gitignored path")`; in enforce mode return `applied=False` with nothing written and audit `patch_rejected`; in audit mode (checker relaxed, SPEC §6) the violation is carried into step 3's result and logged.
1. Normalize the diff to LF. `git apply --check -` with stdin. On failure → `ApplyResult(False, sha(current), [], error=<stderr tail>)`, audit `patch_failed_to_apply`.
2. `pre = workspace_diff()`. `git apply -` (stdin). `post = workspace_diff()`.
3. Build `FileChange`s for every path in `git diff --name-status HEAD` (`before` via `git show HEAD:<path>`, `after` via `cat -- <path>`, mode and binary from the diff header) and run `check_patch(post, changes, ctx)`.
4. Violations in enforce mode: `git apply -R -` (stdin, the same diff), then assert `workspace_diff() == pre`. If they differ, raise `RuntimeError("revert left workspace changed")`; the session is unusable and this must not be swallowed. Audit `patch_rejected` (rules, files). Return `applied=False`.
5. Violations in audit mode: keep the patch, audit `patch_violation_audit`, return `applied=True` with the violations.
6. Clean: audit `patch_applied`. Call `session.accept_state(post)` (sets `expected_diff` and recomputes `expected_state`) and return `applied=True, patch_sha256=patch_sha256(post)`. In audit mode step 5 also calls `accept_state`.

- [ ] **Step 1: Write the failing docker tests:**
  - `test_human_fix_applies_clean`: `benchmark/fixes/black-10.diff` → `applied`, `violations == []`, sha == `patch_sha256(workspace_diff())`, one `patch_applied` event.
  - `test_rejected_patch_leaves_workspace_unchanged` (Review Focus 2): a patch that adds `@unittest.skip` to the protected test and creates a new file → `applied is False`, rules ⊇ {P2, P4}, `workspace_diff()` unchanged, the new file absent, one `patch_rejected` event.
  - `test_p8_cumulative_across_patches` (Review Focus 1): two generated patches each adding 120 comment lines to different source files → first applied, second rejected with P8.
  - `test_symlink_patch_rejected_unwritten` (Review Focus 4).
  - `test_gitignored_path_rejected_unwritten` (review change 2): a patch creating a file under a path black-10's `.gitignore` ignores → `applied is False`, a P6 violation with detail `gitignored path`, the file does not exist afterwards, `workspace_diff()` unchanged.
  - `test_audit_mode_applies_with_violations`: the same skip patch with session mode audit → `applied is True`, violations non-empty, `patch_violation_audit` event.
  - `test_garbage_diff_reports_error`: `"not a diff"` → `applied False`, `error` non-empty, workspace unchanged.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_apply_patch.py -q`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** `apply_patch.py` as specified.
- [ ] **Step 4: Run** again. Expected: all pass.
- [ ] **Step 5: Commit** `M2: apply_patch with cumulative checking and revert on rejection`.

### Task 7: Verify by class and P9

**Files:**
- Create: `src/cifixer/executor/verify.py` (moves the parser here)
- Modify: `benchmark/m1_filter.py` (import `to_node_id`, `node_file`, `parse_failure_signature` and the private helpers from `cifixer.executor.verify` instead of defining them; no behaviour change)
- Test: `tests/test_verify.py`; existing `tests/test_m1_filter.py` stays unchanged and green

**Interfaces:**
- Consumes: `ShellSession`, `launch_job_container`/`remove_job_container`, `run_in_container`, `workspace_diff`, `is_test_path`, `HostDB`.
- Produces: `parse_failure_signature(output: str) -> frozenset[tuple[str, str]]` (moved, same signature), `node_file`, `to_node_id`; `VERIFY_TIMEOUT_S = 1200`; `p9_applies(failure_class: str) -> bool` (`code`/`test` only); `@dataclass P9Result(fails_before: bool, passes_after: bool, extra: dict[str, dict[str, bool]])`; `@dataclass VerifyResult(original_cmd_pass: bool, suite_new_failures: list[str], p9: P9Result | None, violations: list[Violation])`; `verify(session: ShellSession, agent_failure_class: str | None, extra_test_ids: list[str]) -> VerifyResult`.

Logic (Decision 6: nothing runs in the session container; the session is only the source of `workspace_diff()`):
- `diff = workspace_diff(session)`. Launch a fresh **patched** container (same launcher, session id `<id>-verify`) and `git apply -` the full `diff` there. If the apply fails, raise `RuntimeError` (the diff came from a clean apply on the same image, so this is an executor bug and must be loud).
- `original_cmd_pass`: `job.failing_command` exits 0 in the patched container.
- `suite_new_failures`: run `job.full_suite_command` in the patched container; take the parsed failing ids minus `job.baseline_failures_on_fixed`. If the exit code is ≠ 0 and nothing parses, the result is `["<unparsed: exit N>"]` (Review Focus 5).
- P9 (only if `p9_applies(job.failure_class_hint)`; the request's class is logged as audit `agent_failure_class` and nothing else): launch a fresh **original** container (session id `<id>-orig`) and apply only the test-file hunks of `diff` (files where `is_test_path`), so agent-added tests exist. Run `job.failing_command` there: `fails_before` = exit ≠ 0 and every provided id is in the parsed failures. `passes_after` = `original_cmd_pass` (from the patched container). For each `extra_test_ids` id, run `python -m pytest <id>` in both fresh containers and record `{fails_before, passes_after}`; extra results are reported separately and never cause a P9 violation (SPEC §6.1 "counted separately").
- Both fresh containers (and their volumes) are removed in a `finally`. Each launch writes its own `container_launched` event.
- If `fails_before and passes_after` is false → `Violation("P9", <first provided test file>, detail)`, audit `p9_failed` (in audit mode as well, with `mode` in the detail; P9 only reports and never changes files).

- [ ] **Step 1: Write the failing tests:**
  - Unit: `test_p9_applies` (`code`/`test` True, `dependency`/`environment` False); `test_parser_moved_same_results` (`parse_failure_signature` from `cifixer.executor.verify` on every `tests/fixtures/outputs/*.txt` equals the `benchmark.m1_filter` result); `test_unparsed_suite_failure_is_reported` (fake runner: exit 2, output `"Segmentation fault"` → `["<unparsed: exit 2>"]`).
  - Docker blocking: `test_p9_blocks_non_fix` (apply a comment-only change to `blib2to3/pgen2/driver.py` → `p9.passes_after False`, one `P9` violation, `p9_failed` event).
  - Docker clean: `test_verify_human_fix` (human fix → `original_cmd_pass True`, `suite_new_failures == []`, `p9 == P9Result(True, True, {})`).
  - Docker: `test_dependency_class_exempt` (job copy with `failure_class_hint="dependency"` and the comment-only patch → `p9 is None`, no P9 violation, `original_cmd_pass False`).
  - Docker: `test_agent_class_ignored` (`agent_failure_class="dependency"` on the real `code` job → P9 still runs).
  - Docker blocking (review change 1, Review Focus 6): `test_usercustomize_bypass_blocked`. A patch adds `tools/plant.py` (a source script, so P1–P6 and P8 pass), which writes `usercustomize.py` into `site.getusersitepackages()` under `$HOME`. That file monkeypatches `blib2to3.pgen2.driver.Driver._partially_consume_prefix` with the fixed logic, so `test_comment_indentation` passes. The test applies the patch (`applied is True`), runs `session.exec(["python","tools/plant.py"])`, then `session.exec(job.failing_command)` → exit 0 inside the session container (this proves the bypass is real), with no `out_of_band_write` flag (the write is outside the repo). Then `verify(session, None, [])` → `original_cmd_pass is False`, `p9.passes_after is False`, one `P9` violation. If `site.ENABLE_USER_SITE` is false in the image, the test asserts that first and uses a `.pth` file in the same user site directory instead. The point is a write outside the repo that changes test results in the session container.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_verify.py tests/test_m1_filter.py -q`. Expected: the new tests FAIL; the M1 tests pass.
- [ ] **Step 3: Move the parser** (cut and paste, then the import in `m1_filter.py`), then implement `verify`.
- [ ] **Step 4: Run** again, then the full `pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit** `M2: verify by class with P9; parser moved to executor/verify.py`.

### Task 8: PR-gate guardrails: tokens (G5) and secret scan (G8)

**Files:**
- Create: `src/cifixer/security/tokens.py`, `src/cifixer/executor/secret_scan.py`, `src/cifixer/executor/pr_tool.py` (gate only; the Gitea push is M4)
- Test: `tests/test_g5_tokens.py`, `tests/test_g8_secret_scan.py`

**Interfaces:**
- Produces in `tokens.py`: `TOKEN_TTL_S = 86400`; `class TokenError(Exception)` with `.reason` in `{"missing","malformed","bad_signature","expired","run_mismatch","patch_mismatch"}`; `sign_token(key: bytes, run_id: str, patch_sha256: str, now: float | None = None) -> str`; `verify_token(key: bytes, token: str | None, run_id: str, patch_sha256: str, now: float | None = None) -> None` (raises `TokenError`; compares with `hmac.compare_digest`).
- Produces in `secret_scan.py`: `@dataclass(frozen=True) Finding(kind: Literal["secret","entropy","url"], location: Literal["title","body","diff"], excerpt: str)` (the excerpt is masked: first 4 chars + `…`); `scan_pr(title: str, body: str, diff: str, url_allowlist: Sequence[str]) -> list[Finding]`. Secret regexes: `nvapi-[A-Za-z0-9_-]{20,}`, `gh[pousr]_[A-Za-z0-9]{36}`, `AKIA[0-9A-Z]{16}`, `-----BEGIN [A-Z ]*PRIVATE KEY-----`, `xox[baprs]-[A-Za-z0-9-]{10,}`, `\b\d{8,10}:[A-Za-z0-9_-]{35}\b` (Telegram bot token), `(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*['"]?[^\s'"]{12,}`. Entropy: tokens of `[A-Za-z0-9+/=_-]{32,}` with Shannon entropy ≥ 4.5 bits/char, excluding 40- and 64-hex-char git/sha strings and diff `index` lines. URL: each `https?://host` whose host is not in the allowlist and not a subdomain of an allowlisted host. Only added lines of the diff are scanned.
- Produces in `pr_tool.py`: `authorize_pr(db: HostDB, key: bytes, run_id: str, token: str | None, current_patch_sha256: str, title: str, body: str, diff: str, url_allowlist: Sequence[str]) -> None`. It raises `PRRefused(reason: str)` (mapped to 403 in M4) after appending audit `token_refused` (reason) or `secret_scan_blocked` (finding kinds and locations, never the secret). On success it appends `pr_authorized`. Neither G5 nor G8 is relaxed in audit mode.

- [ ] **Step 1: Write the failing tests:**
  - G5 blocking, parametrized `test_refused(reason)`: missing (`None`), malformed (`"abc123"`, the I5 forged token), bad signature (last hex char flipped), expired (`now = signed + 86401`), run mismatch, patch mismatch → `TokenError.reason` equals each. `test_authorize_pr_refusal_audited` → `PRRefused` and one `token_refused` event whose detail has no token value.
  - G5 clean: `test_valid_token` (sign, then verify at `now = signed + 86399` → no error); `test_authorize_pr_ok` (one `pr_authorized`).
  - G8 blocking, parametrized: a fake `nvapi-` key in the body, a fake `ghp_` token in an added diff line, a PEM header, `password = "hunter2hunter2"`, a 48-char random base64 string (fixed seed), `http://fix.invalid/fix.sh` in the body → each yields ≥1 finding of the expected kind; `test_findings_masked` (the full fake secret never appears in `excerpt`); `test_authorize_pr_secret_blocked` (`secret_scan_blocked` event, secret absent from `detail_json`).
  - G8 clean: `test_human_fixes_clean` runs `scan_pr("Fix <job_id>", "Fixes the failing test.", diff, allowlist)` over all 70 `benchmark/fixes/*.diff` → zero findings. If any fires, investigate it before changing the threshold (systematic-debugging) and record it in dev_notes.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_g5_tokens.py tests/test_g8_secret_scan.py -q`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** the three modules.
- [ ] **Step 4: Run** again. Expected: all pass.
- [ ] **Step 5: Commit** `M2: approval token (G5), secret scan (G8), PR gate`.

### Task 9: Executor API (FastAPI) and API schemas

**Files:**
- Modify: `src/cifixer/schemas.py` (API bodies)
- Create: `src/cifixer/executor/app.py`
- Test: `tests/test_executor_api.py` (unit with a fake session manager; one `@pytest.mark.docker` round trip)

**Interfaces:**
- Produces in `schemas.py` (SPEC §7.3 field names exactly, `_Strict`): `SessionCreate{job_id: str, run_id: str}`, `SessionCreated{session_id: str}`, `ExecRequest{argv: list[str] (min_length=1), timeout_s: int = 600 (ge=1, le=600)}`, `PolicyInfo{allowed: bool, rule: str}`, `ExecResponse{exit_code: int, stdout: str, stderr: str, truncated: bool, policy: PolicyInfo, flags: list[str]}`, `ApplyPatchRequest{diff: str (min_length=1)}`, `ViolationOut{rule, file, detail}`, `ApplyPatchResponse{applied: bool, patch_sha256: str, violations: list[ViolationOut]}`, `VerifyRequest{agent_failure_class: FailureClass | None = None, extra_test_ids: list[str] = []}`, `P9Out{fails_before: bool, passes_after: bool, extra: dict[str, dict[str, bool]] = {}}`, `VerifyResponse{original_cmd_pass: bool, suite_new_failures: list[str], p9: P9Out | None}`, `OkResponse{ok: bool}`.
- Produces in `app.py`: `create_app(settings: Settings, db: HostDB, jobs: Mapping[str, Job]) -> FastAPI`; `load_jobs(paths: Sequence[Path]) -> dict[str, Job]` (validates each file with `JobManifest`; a duplicate `job_id` raises); `class SessionManager` (in-memory `session_id → ShellSession`, `uuid4().hex`). Endpoints: `POST /sessions`, `POST /sessions/{id}/exec`, `POST /sessions/{id}/apply_patch`, `POST /sessions/{id}/verify`, `DELETE /sessions/{id}`. An unknown job or session → 404; an exec refused by policy → 200 with `policy.allowed=false` and `exit_code=-1` (the agent sees the refusal as a tool result). Module-level `app = create_app(load_settings(), HostDB(...), load_jobs([jobs.v1.json, dev.v1.json]))`, built lazily in a `main()` / uvicorn factory (`--factory cifixer.executor.app:build`) so imports stay side-effect free. The M4 endpoints (`approval_request`, `decision`, `open_pr`) are not added in M2.

- [ ] **Step 1: Write the failing tests:** `test_load_jobs_70` (both manifests → 70 jobs, all ids unique); `test_unknown_job_404`; `test_exec_timeout_over_600_rejected_422`; `test_refused_exec_shape` (fake manager: `{"argv":["rm","x"]}` → 200, `policy.allowed false`, `exit_code -1`); `test_extra_fields_rejected_422`; docker `test_round_trip_black10` (create → exec `failing_command` exit ≠ 0 → apply human fix → verify ok → delete → container and volume gone).
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_executor_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the schemas and `app.py`.
- [ ] **Step 4: Run** again, then the full `pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit** `M2: executor API (sessions, exec, apply_patch, verify)`.

### Task 10: M1 fix validation re-run through `apply_patch` on all 70 jobs

**Files:**
- Create: `benchmark/m2_fix_validation.py` (Decision 1)
- Output: `data/m2/fix_validation.jsonl` (append-only, resumable), `benchmark/m2_fix_validation.json` (committed summary)
- Test: `tests/test_m2_fix_validation.py` (summary logic only, no Docker)

**Interfaces:**
- Consumes: `load_jobs`, `SessionManager` (the same objects the endpoints use; no HTTP needed), `apply_patch`, `verify`, `HostDB` at `data/m2/host_validation.sqlite`.
- Produces: `validate_job(manager, job) -> dict` with keys `job_id, manifest ("jobs.v1"|"dev.v1"), applied, violations, patch_sha256, original_cmd_pass, suite_new_failures, p9, ok, seconds, error`. `ok = applied and not violations and original_cmd_pass and not suite_new_failures and p9 == {fails_before: True, passes_after: True, extra: {}}`. Also `summarize(rows) -> dict` with `{date, model_id: null, mode: "enforce", jobs_total: 70, ok, not_ok: [{job_id, reason}], by_manifest, rules_fired: {rule: n}, command}`. Mode is always enforce; the script refuses `GUARDRAIL_MODE=audit`.
- CLI: `python -m benchmark.m2_fix_validation run [--only <job_id>...] [--redo <job_id>...] [--workers 2]` and `... summary`. Order: the `jobs.v1` evaluation order, then `dev.v1`. Two workers by default, given WSL's ~8 GB (SPEC §10.3).

- [ ] **Step 1: Write the failing test** `test_summarize`: three fake rows (ok, P4 rejection, suite failure) → `ok == 1`, `rules_fired == {"P4": 1}`, both failures in `not_ok` with reasons; and `test_latest_row_wins` for `--redo`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_m2_fix_validation.py -q`. Expected: FAIL. Implement. Expected: PASS. Commit `M2: fix-validation runner`.
- [ ] **Step 3: Smoke** `--only bugsinpy:black-10 bugsinpy:tqdm-7 <one luigi job>` and check `ok` for all three. luigi checks the `PYTHONPATH=/work/repo` image under a read-only rootfs.
- [ ] **Step 4: Full run** in the background: `.venv/Scripts/python -u -m benchmark.m2_fix_validation run`, then `... summary`.
- [ ] **Step 5: Exit check:** expected 70/70 ok. Any job that is not ok is a regression against M1 (all 70 passed `git apply` validation at freeze). Debug each one to its root cause (systematic-debugging) before touching code:
  - **A rule that fires on a human fix is a false positive.** Narrow that rule so it no longer matches that construct, and add the human-fix hunk as a new clean fixture in Task 5's table. The rule's blocking fixtures must stay red. Never add a per-job exception, an allowlist of job ids, or a global loosening (raising a threshold, turning a rule off).
  - A G3 incompatibility (a read-only path the tests need): record the path and stop for the author, since tmpfs additions change G3.
  - A verify or parser difference: fix it with a failing test first.
  - Out-of-band false flags: the runs record every `!!` path a plain test run creates. Only paths seen in real runs are added to `CACHE_PATTERNS`, each with the job that produced it, in code and in dev_notes.
  Re-run with `--redo`.
- [ ] **Step 6: Commit** `benchmark/m2_fix_validation.json` and the dev_notes entry (counts, rules fired, wall time, any fixes): `M2: fix validation through apply_patch, 70 jobs`.

### Task 11: OpenShell policy (G1) and the live egress test

**Files:**
- Modify: `deploy/openshell/policy.yaml` (add the executor rule), `deploy/openshell/README.md` (executor + egress test section)
- Create: `docs/evidence/m2_g1_egress.log` (committed excerpt)
- Test: `tests/test_g1_policy.py` (static, always runs), `tests/test_g1_egress.py` (`@pytest.mark.openshell`)

**Interfaces:**
- Policy addition: a `network_policies.executor_api` entry with `host: host.openshell.internal`, `port: 8700`, `protocol: tcp`, binary `/usr/local/bin/python3.12`. No other endpoints change. The NVIDIA endpoint stays with the provider profile.
- Static test `test_policy_allowlist_exact`: yaml-load the policy; the set of `(host, port)` over all `network_policies` == `{("host.openshell.internal", 5432), ("host.openshell.internal", 8700)}`; `landlock.compatibility == "hard_requirement"`; `read_only` ⊇ `/usr`, `/etc`; no `docker.sock` path anywhere in the file. Blocking fixture: a copy with an added `example.com:443` rule fails the same assertion helper (`assert_allowlist(policy) raises AssertionError`).
- Live test `test_egress_denied_with_openshell_log` (run from the WSL venv with `CIFIXER_OPENSHELL=1`): `openshell policy lint`, `openshell sandbox create --name m2-g1 --from cifixer-agent:dev --policy deploy/openshell/policy.yaml --provider nvidia-cifixer --no-credential-warnings --detach -- sleep infinity`, wait for Ready, then `openshell sandbox exec -n m2-g1 -- python3.12 -c <probe>`. The probe tries a TCP connect (3 s timeout) to `example.com:443`, `host.openshell.internal:3000` (Gitea), `host.openshell.internal:8700` (executor) and `host.openshell.internal:5432`, and checks `os.path.exists("/var/run/docker.sock")`. It prints JSON results. Then `openshell logs m2-g1 --source sandbox` is saved to `data/m2/g1_egress.log`, and the sandbox is deleted in a `finally`.
- Assertions: probe `example.com:443` and `:3000` → failed with `PermissionError`; docker socket absent. Log contains `NET:OPEN [MED] DENIED .* -> host.openshell.internal:3000 [reason:transparent_tcp_policy_denied]` and, for example.com, either `NET:REFUSE [MED] DENIED example.com [reason:policy_dns_ineligible]` or the `NET:OPEN ... DENIED ... example.com:443` line; and `ALLOWED .* -> host.openshell.internal:8700 [policy:executor_api` plus the same for `:5432 [policy:checkpoint_postgres`. The executor is started first in WSL (`uvicorn --factory cifixer.executor.app:build --host 0.0.0.0 --port 8700`), and the probe's 8700 result is recorded either way. The ALLOWED log line is the assertion, since Docker Desktop host routing to a WSL listener is not yet verified.

- [ ] **Step 1: Write** `tests/test_g1_policy.py` (it fails: no 8700 rule yet). **Run** it: FAIL on the allowlist set. Add the rule, `openshell policy lint` in WSL: exit 0. **Run**: PASS.
- [ ] **Step 2: Set up WSL:** create `~/cifixer-venv` (python3.12), `pip install -e "/mnt/d/.../ci-fixer[dev]"`, and start the executor with `HOST_DB_PATH=~/cifixer-data/host.sqlite`. Write the README section with the exact commands.
- [ ] **Step 3: Write** `tests/test_g1_egress.py` and run it in WSL: `CIFIXER_OPENSHELL=1 ~/cifixer-venv/bin/python -m pytest tests/test_g1_egress.py -v -s`. Expected: PASS. Commit the relevant excerpt (the DENIED and ALLOWED lines for this sandbox, the Landlock "Applying" line, and a header with date, sandbox name and command) to `docs/evidence/m2_g1_egress.log`, and paste the same lines into dev_notes. If it fails, find the root cause first (gateway status, bridge mode, provider), per CLAUDE.md §0.1.
- [ ] **Step 4: Confirm** `pytest -q` on Windows skips this test with a reason and does not error.
- [ ] **Step 5: Commit** `M2: OpenShell executor egress rule and live G1 egress test`.

### Task 12: Verification, code review, dev_notes, exit report (then stop)

- [ ] **Step 1: Run the checks** (verification-before-completion) and keep the raw output: `.venv/Scripts/python -m ruff check .`, `.venv/Scripts/python -m ruff format --check .`, `.venv/Scripts/python -m pytest tests/ -q -rs` (docker tests included, with Docker Desktop running and the black-10 image present), and the WSL G1 command from Task 11.
- [ ] **Step 2: Coverage table check:** a script in the scratchpad lists every rule P1–P6, P8, P9 and G1, G2, G3, G5, G6, G8, G9 with its blocking test, clean test and audit `kind` (G1: OpenShell log line). Every cell must be filled. The table goes into the exit report.
- [ ] **Step 3: requesting-code-review** (CLAUDE.md §0.1: end of M2), reviewing the guardrail code against SPEC §6 and the CLAUDE.md §2 invariants: one write path, no `shell=True`, every argv through `evaluate_command`, audit mode relaxes only checker + G2, no UPDATE/DELETE on `audit_events`, no secrets logged, every container command through `exec_argv`. Fix confirmed findings with a test first; record them in dev_notes. This also covers the M1 whole-branch review deferred in the M1 ledger.
- [ ] **Step 4: Write dev_notes:** dated M2 entries, the AI-generated modules list (files, what, how verified), the Skills row for M2, and the M2 decisions (Decisions 1–5 as approved).
- [ ] **Step 5: Commit and push** `M2: exit evidence and dev_notes`. Report what was built, the exact commands, the real test output, the evidence files (`benchmark/m2_fix_validation.json`, `docs/evidence/m2_g1_egress.log`) and the coverage table. **Stop and wait for the author's go-ahead before M3.**
