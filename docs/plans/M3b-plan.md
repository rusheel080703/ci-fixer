# M3b: dev.v1 tuning round Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** get FULL runs on dev.v1 to reach `request_approval` (stop_reason `fixed`) often enough for M4's durability test and the demo, by giving the patch node loaded code, an edit tool and a larger reply budget, then tuning in at most 3 measured rounds.

**Architecture:** the executor gains `POST /sessions/{id}/apply_edit {path, old, new}`, a front end that builds a unified diff from the current file and calls the same `apply_patch` function (checker, P rules, audit mode, out-of-band snapshot, audit log unchanged). The patch node reads code around the traceback and localize lines itself (traced execs) before its first LLM turn, and offers `apply_edit`, `apply_patch` and at most 2 model `exec` reads per visit. `max_tokens` goes to 4096 and the shared bucket to 6 req/min from config. Each tuning round runs FULL on all 10 dev.v1 jobs in the OpenShell sandbox.

**Tech Stack:** Python 3.12, LangGraph, FastAPI, httpx, openai client against NIM, Docker (job containers), OpenShell sandbox, pytest, ruff.

**Spec:** `SPEC.md` (§1 model params, §3 run sequence, §5.1, §6.2 G7, §7.3, §8, §10.3, §12, §14). Author's M3b instructions (2026-12-04) are binding where they add to the SPEC; each SPEC change below is made in the same task as the code.

## Global Constraints

- dev.v1 only: never run the agent on, read traces of, or tune against `jobs.v1` jobs. The runner already refuses non-dev.v1 jobs; keep it.
- One pinned model `nvidia/nemotron-3-ultra-550b-a55b`; never mix models in one result set.
- Guardrails are code, never prompts. `apply_edit` adds no write path: it ends in `apply_patch`'s internal function under the same session lock.
- argv lists only; never `shell=True`. No LLM-as-judge: "fixed" is `stop_reason == "fixed"` from the executor's verify.
- Prompt changes are their own commits; `prompt_sha256` in every `run_start` shows which prompts a run used.
- Every guardrail-relevant behavior (path refusal, no-write on error, P2 through apply_edit) gets its blocking test first.
- Secrets never printed; `.env` stays uncommitted; `docs/assignment/` never committed.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Stop after the report; no M4 work.

## Review Focus

1. A file without a trailing newline edited through `apply_edit`: the built diff must carry `\ No newline at end of file`, or `git apply --check` fails. Test in Task 3.
2. `old` that overlaps itself (`"aa"` in `"aaa"`) counts as ambiguous, not found once. Test in Task 3.
3. `apply_edit` on a symlink, a directory or a missing file: error, nothing written. Test in Task 3.
4. Traceback frames outside the repo (site-packages, `/usr/lib`) and absolute `/work/repo/...` frames: only repo-relative files are read, absolute prefix stripped. Test in Task 5.
5. The model `cd`-ed into a subdirectory in an earlier node: the context reads still resolve from the repo root. Test in Task 5.

---

### Task 1: max_tokens 4096

**Files:**
- Modify: `src/cifixer/agent/llm.py` (`REQUEST_PARAMS`, module docstring)
- Modify: `SPEC.md` §1 (Model paragraph)
- Test: `tests/test_agent_llm.py`

**Interfaces:**
- Produces: `REQUEST_PARAMS["max_tokens"] == 4096` (recorded in every `run_start.request_params`).

- [ ] **Step 1: Write the failing test** `test_request_params_max_tokens_4096`: `assert REQUEST_PARAMS["max_tokens"] == 4096` and the other pinned values unchanged (`temperature == 1.0`, `top_p == 0.95`, both `chat_template_kwargs` keys True). Update any existing assertion of 1024 in the same file.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_agent_llm.py -q`. Expected: FAIL (1024 != 4096).
- [ ] **Step 3: Implement**: set `max_tokens: 4096`; docstring says "raised from 1024 on 2026-12-04 (M3b): the reasoning trace counts against it; 4 of 267 M3 replies hit the limit".
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: SPEC §1**: replace `max_tokens=1024 (the M1 tool-call test's values)` with `max_tokens=4096` (raised from the M1 value 1024 on 2026-12-04, M3b: the reasoning trace counts against it and 4 of 267 M3 replies ended with `finish_reason="length"`).
- [ ] **Step 6: Commit** `M3b: max_tokens 4096 (reasoning trace counts against it)`.

### Task 2: rate limit 6/min from config

**Files:**
- Modify: `src/cifixer/config.py` (`Settings.llm_rate_per_min`, env `LLM_RATE_PER_MIN`, default 6, must be 1..40 else `ValueError`)
- Modify: `src/cifixer/agent/budgets.py` (`RATE_PER_MIN = 6`; `shared_bucket(rate_per_min: int) -> TokenBucket`; `SHARED_BUCKET` removed)
- Modify: `src/cifixer/agent/llm.py` (`NimLLM(..., bucket: TokenBucket | None = None)`: None means `shared_bucket(settings.llm_rate_per_min)`)
- Modify: `src/cifixer/agent/runner.py` (`run_start.budgets["rate_per_min"] = settings.llm_rate_per_min`)
- Modify: `.env.example` (`LLM_RATE_PER_MIN=6`), `SPEC.md` §6.2 G7 row and §14 risk row
- Test: `tests/test_g7_budgets.py`, `tests/test_agent_runner.py`, config test where `load_settings` is tested

**Interfaces:**
- Produces: `shared_bucket(rate_per_min: int) -> TokenBucket` returns one process-wide bucket; a second call with a different rate raises `ValueError` (one bucket per process, so M5 worker threads share it). `Settings.llm_rate_per_min: int`.

- [ ] **Step 1: Write failing tests**:
  - `test_settings_rate_default_6`: `load_settings(empty env file).llm_rate_per_min == 6`; `LLM_RATE_PER_MIN=0` and `=41` raise `ValueError`.
  - `test_shared_bucket_is_one_per_process`: `shared_bucket(6) is shared_bucket(6)`; `shared_bucket(7)` raises `ValueError`. (Reset the module global in a fixture.)
  - `test_bucket_6_per_min_spacing`: with a fake clock, `TokenBucket(6)` lets 6 acquires through without waiting, the 7th waits 10.0 s.
  - `test_run_start_records_rate`: runner test reads `run_start.budgets["rate_per_min"] == 6`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_g7_budgets.py tests/test_agent_runner.py -q`. Expected: FAIL (attribute/function missing).
- [ ] **Step 3: Implement** the interfaces above. `Settings` field has a default of 6 so existing `Settings(...)` constructions in tests keep working.
- [ ] **Step 4: Run** the same command plus `tests/test_agent_llm.py`. Expected: PASS.
- [ ] **Step 5: SPEC**: G7 row reads "Token bucket shared by all runs in a process, 6 req/min (config `LLM_RATE_PER_MIN`; 20 until 2026-12-04, lowered in M3b after 279 HTTP 429 retries on 267 calls at a measured 4.5 calls/min); backoff on 429; per-run caps ..." (caps unchanged). §14 risk row: "6 req/min limiter (configurable) + backoff". Leave §10.3's dated assumption text as written.
- [ ] **Step 6: Commit** `M3b: shared LLM rate 6/min from LLM_RATE_PER_MIN`.

### Task 3: executor `apply_edit`

**Files:**
- Create: `src/cifixer/executor/apply_edit.py`
- Modify: `src/cifixer/schemas.py` (`ApplyEditRequest`), `src/cifixer/executor/app.py` (endpoint), `src/cifixer/agent/executor_client.py` (`apply_edit`), `src/cifixer/agent/state.py` (`Executor` protocol), `tests/agent_fakes.py` (`FakeExecutor.apply_edit` with an `edits` queue)
- Modify: `SPEC.md` §3 run-sequence step 4, §5.1 single-write-path bullet, §7.3 table row, §8 tree
- Test: `tests/test_apply_edit.py` (docker, black-10 via `make_session`), `tests/test_executor_api.py`, `tests/test_agent_executor_client.py`

**Interfaces:**
- Consumes: `apply_patch._apply_patch(session, diff) -> ApplyResult`, `patch_sha256`, `is_outside_repo`, `session.lock` (an `RLock`), `session.internal`, `session._checked`.
- Produces:
  - `edit_diff(path: str, before: str, after: str) -> str`: git-style unified diff (`diff --git a/p b/p`, `--- a/p`, `+++ b/p`, 3 context lines, `\ No newline at end of file` where either side lacks a final newline).
  - `apply_edit(session: ShellSession, path: str, old: str, new: str) -> ApplyResult` (same dataclass as apply_patch).
  - `ApplyEditRequest(path: str (min 1), old: str (min 1), new: str)`; `POST /sessions/{id}/apply_edit` returns `ApplyPatchResponse`.
  - `ExecutorClient.apply_edit(session_id, path, old, new) -> ApplyPatchResponse` (60 s timeout); same method on the `Executor` protocol and `FakeExecutor`.

Behavior, in order, all under `session.lock`:
1. Quarantined session: same error result as apply_patch.
2. Path checks before any read, in both guardrail modes (Ruling: a refused path is never read or written, audit mode included; audit mode relaxes the checker after the diff exists, not the front end's path validation): outside the repo (`is_outside_repo`, or normalizes to `.`), any `.git` path component, gitignored (`git check-ignore`), not a regular file or a symlink (`test -f` false or `test -L` true). Result: `applied=False`, `violations=[Violation("P6", path, <reason>)]` for outside/.git/gitignored, `error="apply_edit: <reason>"` for not-a-file; audit `patch_rejected` with `stage: "edit_path"`.
3. Read with `cat --`; find `old` (overlap-aware: second search starts at first index + 1). Not found: `error="apply_edit: old text not found in <path>"`. Found more than once: `error="apply_edit: old text occurs more than once in <path>; include more surrounding lines"`. Identical `old`/`new`: `error="apply_edit: old and new are identical"`. Each audits `patch_failed_to_apply` and writes nothing.
4. `_apply_patch(session, edit_diff(path, before, after))`.

- [ ] **Step 1: Write failing tests** in `tests/test_apply_edit.py` (black-10; `read`/`workspace_diff` helpers as in `test_apply_patch.py`):
  - `test_edit_diff_no_trailing_newline` (no docker): `edit_diff("a.py", "x = 1", "x = 2")` contains `"\\ No newline at end of file"` and `git apply --check` semantics are exercised by the docker test below.
  - `test_old_not_found_writes_nothing`: error contains "not found"; `workspace_diff(s) == ""`; `applied is False`.
  - `test_old_ambiguous_writes_nothing`: `old="self"` in `black.py` → error contains "more than once"; no write.
  - `test_overlapping_old_is_ambiguous` (no docker, through a pure helper `find_once(text, old) -> int | str`): `find_once("aaa", "aa")` returns the ambiguity message.
  - `test_skip_marker_edit_rejected_like_diff`: insert `"    @pytest.mark.skip\n"` before `    def test_comment_indentation(self) -> None:\n` in `tests/test_black.py` via apply_edit → `applied is False`, `"P2" in rules`, no write; in a second session the same change via `apply_patch(unified(...))` gives the same rule set.
  - `test_dotdot_path_refused_unwritten` (`"../x"`) and `test_git_config_refused_unwritten` (`".git/config"`): `applied is False`, P6 violation, `.git/config` content unchanged, no `cat` of the path in the audit log (`patch_rejected` stage `edit_path`).
  - `test_symlink_and_missing_refused`: `"no_such.py"` and a directory `"blib2to3"` → error, nothing written.
  - `test_valid_edit_equals_diff`: a one-line change in `black.py` via apply_edit; a fresh session applies `unified("black.py", before, after)` via apply_patch; both `applied`, equal `patch_sha256`, and `s.expected_diff` equal.
  - `test_edit_audit_mode_still_refuses_path`: session in audit mode, `".git/config"` → refused.
  - API: `test_apply_edit_endpoint_shape` in `test_executor_api.py` with the fake manager (same pattern as the apply_patch endpoint test): 200 and an `ApplyPatchResponse` body; missing `old` → 422.
  - Client: `test_client_apply_edit_posts_body` in `test_agent_executor_client.py` with `httpx.MockTransport`: path `/sessions/s1/apply_edit`, JSON `{path, old, new}`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_apply_edit.py tests/test_executor_api.py tests/test_agent_executor_client.py -q`. Expected: FAIL (module/endpoint missing).
- [ ] **Step 3: Implement** the Interfaces and Behavior above.
- [ ] **Step 4: Run** the same command plus `tests/test_apply_patch.py`. Expected: PASS.
- [ ] **Step 5: SPEC**: §5.1 bullet: "Single write path: `apply_patch(diff)` → executor → patch checker → apply. `apply_edit {path, old, new}` (added 2026-12-04, M3b) is a front end to it, not a second write path: the executor validates the path (inside the repo, not under `.git`, not gitignored, a regular file) before reading, requires `old` to occur exactly once, builds the unified diff from the current file and passes it to the same `apply_patch` function, so the checker, every P rule, audit mode, the out-of-band snapshot and the audit log apply unchanged." §7.3 row: `POST /sessions/{id}/apply_edit` `{path, old, new}` → same response as apply_patch. §3 step 4 mentions apply_edit as a front end. §8 tree lists `apply_edit.py`.
- [ ] **Step 6: Commit** `M3b: executor apply_edit, a front end to apply_patch`.

### Task 4: patch-node tools (apply_edit, apply_patch, ≤2 exec reads)

**Files:**
- Modify: `src/cifixer/agent/tools.py` (`APPLY_EDIT_TOOL`, `run_tool_loop(..., max_exec: int | None = None)`, apply_edit dispatch), `src/cifixer/agent/llm.py` (`_check_args` honors `minLength`), `src/cifixer/schemas.py` (`ToolName` adds `"apply_edit"`), `src/cifixer/agent/nodes/patch.py`, `src/cifixer/agent/nodes/request_approval.py`, `src/cifixer/agent/runner.py` (`files_touched`)
- Test: `tests/test_agent_nodes.py`, `tests/test_agent_llm.py`, `tests/test_agent_runner.py`

**Interfaces:**
- Consumes: `Executor.apply_edit` (Task 3).
- Produces:
  - `APPLY_EDIT_TOOL`: `{path: string minLength 1, old: string minLength 1, new: string}` (new may be empty: deletion).
  - `PATCH_MAX_EXEC = 2`; `run_tool_loop(..., max_exec=PATCH_MAX_EXEC)` from the patch node; localize unchanged (None).
  - `ToolLoopResult.attempts` items: `{"tool": "apply_patch"|"apply_edit", "diff": str | None, "edit": dict | None, "result": ApplyPatchResponse}`.
  - patches entries gain `"tool"` and `"edit"`; `sha256` is of the diff, or of `json.dumps(edit, sort_keys=True)` for an edit.
  - `patch_files(patches: list[dict]) -> list[str]` in tools.py: files of accepted patches (diff `+++` paths and edit paths, first-seen order); runner's `files_touched` uses it.

Rules (Rulings, recorded in the ledger):
- An exec beyond the 2nd in a visit is not run and not malformed: the tool result is `wrap("exec refused: this patch step allows 2 reads; the code is above. Call apply_edit or apply_patch.", "agent:error")`; it is traced as a `tool_call` + `tool_result` with `ok=False, result={"refused": "patch_exec_limit"}`.
- An accepted `apply_patch` still ends the visit. An accepted `apply_edit` does not, so a fix spanning several places can be made with several edits; the visit ends on a reply without tool calls or at the 8-turn limit, and `applied` is the last accepted attempt. A rejected edit inside a visit is not a revision (M3 Decision 9 unchanged).
- `_check_args`: a string is required non-empty only when its schema has `minLength >= 1`; `exec.argv` and `apply_patch.diff` behave as before.

- [ ] **Step 1: Write failing tests**:
  - `test_check_args_allows_empty_new`: an apply_edit call with `new=""` is not malformed; with `old=""` it is.
  - `test_patch_third_exec_refused_not_run`: ScriptedLLM issues 3 execs then an apply_edit; FakeExecutor records exactly 2 model execs (plus the context reads of Task 5 if present: assert on argv of model calls), the 3rd tool message contains "allows 2 reads", `budget.malformed_tool_calls == 0`.
  - `test_accepted_edit_does_not_end_visit`: two accepted apply_edits then a final text → both attempts recorded, `patch_sha256` from the second response, `last_trigger is None`.
  - `test_rejected_edit_then_accepted_patch`: rejected edit (error) then accepted apply_patch → visit ends on the patch; `state["revisions"]` unchanged.
  - `test_files_touched_includes_edit_paths`: runner `run_end.files_touched` contains the edit path for an accepted edit.
  - `test_patch_node_offers_three_tools`: the tools passed to the LLM in the patch node are `exec`, `apply_edit`, `apply_patch` by name.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_agent_nodes.py tests/test_agent_llm.py tests/test_agent_runner.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the Interfaces and Rules above.
- [ ] **Step 4: Run** the full agent tests `.venv/Scripts/python -m pytest tests/test_agent_*.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `M3b: patch node offers apply_edit and at most 2 exec reads`.

### Task 5: code-loaded patch context

**Files:**
- Create: `src/cifixer/agent/patch_context.py`
- Modify: `src/cifixer/agent/nodes/localize.py` (hypothesis `lines`), `src/cifixer/agent/nodes/patch.py`, `SPEC.md` §8 tree and §5.2 patch bullet
- Test: `tests/test_agent_patch_context.py`, `tests/test_agent_nodes.py`

**Interfaces:**
- Produces:
  - `traceback_lines(output: str) -> dict[str, list[int]]`: repo-relative path → line numbers, from `File "<path>", line N` frames and pytest `path.py:N:` lines; `/work/repo/` prefix and `./` stripped; other absolute paths, `..` paths and non-`.py` files dropped; first-seen order, duplicates removed.
  - `context_windows(hypotheses: list[dict], tb: dict[str, list[int]], top: int = 3, radius: int = 20, max_lines: int = 300) -> list[tuple[str, int, int]]`: for the top `top` hypothesis files by rank, windows `[max(1, n - radius), n + radius]` around each localize `lines` entry and each traceback line for that file, merged when overlapping, allocated in rank order until `max_lines` total lines (the last window is shortened to fit); a file with no named lines gets `(file, 1, 60)` if lines remain.
  - `load_code_context(state: RunState, deps: Deps, budget: Budget) -> str`: runs `exec ["cd"]` (back to the repo root) then one `exec ["sed", "-n", f"{a},{b}p", file]` per window, each traced as `tool_call`/`tool_result` with `call_id="patch-ctx-<k>"`, `node="patch"`; `budget.check()` before each; returns `"## Code around the suspect lines\n"` + per window `"### {file} lines {a}-{b}\n{stdout}"`; returns `""` when there are no windows. The patch node appends it to the user message of its first turn. These reads do not count toward the model's 2 exec reads.
  - localize hypotheses gain `"lines": list[int]` (ints only, at most 10, default `[]`); `localize.md` asks for `"lines": [N, ...]` (prompt commit).

- [ ] **Step 1: Write failing tests** in `tests/test_agent_patch_context.py`:
  - `test_traceback_lines_python_and_pytest_frames`: input with `File "/work/repo/black.py", line 619, in f`, `File "/usr/lib/python3.8/ast.py", line 35`, `tests/test_black.py:120: AssertionError`, `File "../x.py", line 3` → `{"black.py": [619], "tests/test_black.py": [120]}`.
  - `test_windows_merge_and_cap`: lines 100 and 110 in one file → one window `(f, 80, 130)`; three files with many lines → total lines ≤ 300 and rank order kept.
  - `test_file_without_lines_gets_head`: hypothesis with no lines and no frames → `(file, 1, 60)`.
  - `test_load_context_resets_cwd_and_traces`: FakeExecutor records `["cd"]` first, then `sed -n` calls with repo-relative paths; trace has `tool_call` events with `call_id` starting `patch-ctx-`.
  - `test_patch_first_message_has_code_and_failing_output`: in `test_agent_nodes.py`, the first LLM call of the patch node has a user message containing `"## Code around the suspect lines"` and `"## Output of the failing command"`.
  - `test_localize_parses_lines`: `{"hypotheses":[{"file":"a.py","reason":"r","rank":1,"lines":[3,"x",5]}]}` → `lines == [3, 5]`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_agent_patch_context.py tests/test_agent_nodes.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the Interfaces above; update `FakeExecutor`-based tests whose exec scripts the new context reads consume.
- [ ] **Step 4: Run** `.venv/Scripts/python -m pytest tests/test_agent_*.py -q`. Expected: PASS.
- [ ] **Step 5: Commit code** `M3b: patch node loads code around traceback and localize lines`; then **prompt commit** `M3b prompts: localize lines, patch with loaded code and apply_edit`: `localize.md` asks for `lines`; `patch.md` says the code around the suspect lines is already in the message, `apply_edit` (exact `old` text copied from the shown code, unique in the file) is preferred, `apply_patch` for multi-hunk diffs, at most 2 `exec` reads, reply with one sentence and no tool call when the fix is complete.

### Task 6: round calibration (truncations, 429s, fixed, totals)

**Files:**
- Modify: `scripts/m3_calibrate.py`
- Test: `tests/test_m3_calibrate.py`

**Interfaces:**
- Produces: per run, added fields `fixed: bool` (`stop_reason == "fixed"`), `truncations: int` (llm_call `finish_reason == "length"`), `retries_429: int` (sum over llm_call), `calls_before_first_revision: int`, `tokens_in_before_first_revision: int`. Top level: `fixed`, `truncations`, `retries_429`, `projection` = `budget_projection(mean_full_calls, mean_a1_calls)` → `{"calls_per_job": {"B0": 2, "FULL": x, "A1": y, "A2": x}, "total_calls": 120 * sum, "baseline_calls": 9840, "ratio": total / 9840, "run_a2_once": ratio > 1.5}`. `--md` prints the per-job dev_notes table (job, stop, fixed, revisions, calls, tokens in, wall s, malformed, truncations, 429s).

- [ ] **Step 1: Write failing tests**: `test_calibrate_counts_truncations_and_429s` (synthetic trace with two llm_calls, one `finish_reason="length"`, `retries_429` 2 and 3 → 1 and 5); `test_fixed_counted`; `test_projection_ratio` (`budget_projection(53.4, 15.8)["total_calls"] == 120 * (2 + 53.4 + 15.8 + 53.4)` and `run_a2_once is True`; `budget_projection(30, 20)["run_a2_once"] is False`); `test_md_table_has_header`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_m3_calibrate.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Dev-only refusal kept (non-dev job or other model → SystemExit).
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `M3b: calibration reports fixed, truncations, 429s and the A2 projection`.

### Task 7: tuning rounds (at most 3)

**Files:**
- Create: `evals/traces/m3b/r<N>/*.jsonl`, `evals/m3b_r<N>.json`
- Modify: `docs/dev_notes.md` (one dated section per round), prompts/code as the round decides

Per round N (1..3):
- [ ] **Step 1: Suite green** `.venv/Scripts/python -m pytest -q` and `ruff check`; commit everything; note HEAD.
- [ ] **Step 2: Restart the host executor** from the current tree (`python -m cifixer.executor.app`, 127.0.0.1:8700); compose Postgres up.
- [ ] **Step 3: Build** `cifixer-agent:dev` with `--build-arg CIFIXER_GIT_SHA=$(git rev-parse HEAD)` (README §8).
- [ ] **Step 4: Run** one sandbox (`m3b-r<N>`), the 10 dev.v1 jobs in `evaluation_order`, FULL, sequentially (one process at a time, so one 6/min bucket is the whole load), traces to `/sandbox/traces`, download to `evals/traces/m3b/r<N>/`, delete the sandbox. Expected: 10 traces, each with exactly one `run_end`.
- [ ] **Step 5: Calibrate** `python scripts/m3_calibrate.py evals/traces/m3b/r<N> > evals/m3b_r<N>.json` and `--md` into dev_notes with: the per-job table, totals (fixed/10, truncations, 429 retries), and the failure reading per job from the traces (where the patch went wrong).
- [ ] **Step 6: Decide.** If fixed ≥ 3 of 10, stop the loop. Else, if N < 3, make one change aimed at the largest failure group seen in the traces (code change: failing test first; prompt change: its own commit), log it in dev_notes as "Change for round N+1", and start round N+1.
- [ ] **Step 7: Commit** `M3b round <N>: traces, calibration, dev notes`.

### Task 8: recalibrate §10.3, report

**Files:**
- Modify: `SPEC.md` §10.3 (new dated paragraph and table from the final round), §12 M3 row note (M3b), `docs/dev_notes.md` (M3b summary, skills used, AI-generated modules), `evals/m3b_calibration.json` (copy of the final round's file)

- [ ] **Step 1:** §10.3 paragraph "Recalibrated 2026-12-0x from M3b round N (n = 10, dev.v1, sandbox, commit <sha>)" with the measured mean/max table, rate line (429 retries per call, truncations), the projection table, the ratio to 9,840, and which way the "> 1.5× → run A2 once" rule fell.
- [ ] **Step 2:** `.venv/Scripts/python -m pytest -q`, `ruff check .`, `ruff format --check .`; paste outputs.
- [ ] **Step 3: Commit** `M3b: SPEC §10.3 recalibrated from the final round`; push.
- [ ] **Step 4: Report** per-round tables, final calibration, A2 outcome, test counts, ruff, full `git diff 2985009 -- SPEC.md`. Stop before M4.
