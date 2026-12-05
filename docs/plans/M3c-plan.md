# M3c: revision evidence, two deferred minors, two dev rounds, agent freeze

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (author's choice) to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The last agent change before M5. Revisions get the evidence they lacked in M3b, the result is measured in at most two FULL rounds on dev.v1, and the agent is frozen as `agent-v1`.

**Architecture:** The executor's verify returns filtered failure excerpts, and a new read-only `GET /sessions/{id}/diff` returns the accepted cumulative diff. The revise node fetches the diff and records a deterministic outcome per attempt. `build_messages` shows the next node the failing tests with excerpts, the applied diff and what was already tried. A test failure goes back to patch, not localize. A host-side freeze module (`evals/freeze.py`) lets M5 refuse any runner whose git sha or prompt hashes differ from `agent-v1`.

**Tech Stack:** Python 3.11+, LangGraph, FastAPI, pydantic v2, pytest, OpenShell sandbox, Gitea 1.23.8 API.

**Spec:** `SPEC.md` (§5.2 graph and revise, §5.3 state, §7.3 executor API, §8 tree, §10 evaluation, §12). The diagnosis this plan argues from is in `docs/dev_notes.md`, "M3c diagnosis".

## Diagnosis summary (author item 1; full record in dev_notes)

Five unfixed M3b round-2 runs. The causes, grouped:
1. Missing or stale revise evidence. Verify returns test ids only. After a patch, the only failure text any node sees is the pre-patch reproduce output. Revise for no_patch/malformed gets `{}`, so its summaries repeat word for word. `last_apply` shows a refused write even when an earlier write in the same visit was accepted (black-17, luigi-21, fastapi-15, youtube-dl-10).
2. The applied diff is invisible. luigi-21 applied the same guard twice, and black-17 r2 edited on top of its r0 edit without knowing it was there.
3. Patch turns lost to refused execs: 53 refusals in total; fastapi-15 wrote nothing in 3 visits.
4. Sticky `malformed` trigger: localize never clears it, so tqdm-2 lost all 3 revisions without patch running again.
5. test_failure re-runs localize. It re-explores, often returns `[]` and costs about 9 calls per revision; 3 of the 5 runs stopped at the 60-call cap.
6. An absolute path is refused with no hint (youtube-dl-10).

## Global Constraints

- Guardrails are code; never `shell=True`; argv lists only; every executor command passes `command_policy.evaluate_command()` (CLAUDE.md §2).
- File changes only through `apply_patch`/`apply_edit` with the checker; no new write path. The new diff endpoint is read-only.
- Untrusted output (test output, repo text) reaches the model only through `output_filter.filter_output` and is wrapped `<<untrusted source=...>>` (G6). Injection flags are audited.
- All LLM calls go through `agent/llm.py`; one model `nvidia/nemotron-3-ultra-550b-a55b`; 6 req/min.
- Rounds use dev.v1 only (the runner refuses other manifests). Never touch jobs.v1.
- No LLM-as-judge; fixes are counted from test results (`stop_reason == "fixed"`).
- `ruff check`, `ruff format --check` and `pytest -q` pass before the report. Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never print secrets. `.env` is read with `dotenv_values`.

## Review Focus

1. A failure excerpt that contains injection text or ANSI/control bytes must reach the model filtered and wrapped, with an `injection_flag` audit event (Task 1 test `test_failure_excerpts_are_filtered_and_flagged`).
2. An accepted diff over 8,000 chars must be shown head and tail with a truncation marker, while `patch_sha256` stays the hash of the full diff (Task 2 test `test_workspace_diff_truncates_but_hashes_full`).
3. An empty accepted diff (no write ever accepted) must produce no diff section, and revise must still work (Task 3 test `test_revise_with_empty_diff_has_no_diff_section`).
4. A malformed streak in localize itself must still route to revise, while one from an earlier patch visit must not stick (Task 3 tests `test_localize_clears_stale_malformed` and `test_localize_own_malformed_routes_to_revise`).
5. An exec call after exec is withdrawn must be refused as malformed and never run (Task 4 test `test_stray_exec_after_withdrawal_is_malformed_not_run`).

---

### Task 1: Verify returns failure excerpts

**Files:**
- Modify: `src/cifixer/testoutput.py` (new `failure_excerpt`)
- Modify: `src/cifixer/executor/verify.py` (`FailureExcerpt`, `build_failures`, `VerifyResult.failures/flags`)
- Modify: `src/cifixer/schemas.py` (`FailureOut`, `VerifyResponse.failures/flags`)
- Modify: `src/cifixer/executor/app.py` (response mapping), `src/cifixer/agent/nodes/verify.py` (warnings)
- Test: `tests/test_testoutput.py`, `tests/test_verify_excerpts.py` (new), `tests/test_agent_nodes.py`

**Interfaces:**
- Produces: `failure_excerpt(output: str, test_id: str, max_chars: int = 1500) -> str | None`. Returns the pytest failure section or unittest `FAIL:/ERROR:` block for that node id, keeping the last `max_chars` chars, or `None` if there is none.
- Produces: `@dataclass(frozen=True) FailureExcerpt(test_id: str, kind: Literal["provided", "suite_new"], excerpt: str)`. `excerpt` is wrapped untrusted text, `source=verify:<kind>`.
- Produces: `build_failures(provided_failing: list[str], cmd_out: str, new_failures: list[str], suite_out: str) -> tuple[list[FailureExcerpt], tuple[str, ...]]` returning excerpts and injection flags. At most `MAX_FAILURES = 5` entries, provided tests first. If no section is found, the excerpt is the last 1,500 chars of the relevant output.
- Produces: `VerifyResult(..., failures: list[FailureExcerpt] = [], flags: tuple[str, ...] = ())`; `VerifyResponse.failures: list[FailureOut] = []`, `VerifyResponse.flags: list[str] = []`. `FailureOut(test_id, kind, excerpt)`.

- [ ] **Step 1: Write failing tests**
  - `test_failure_excerpt_pytest_section`: pytest output with two sections; `failure_excerpt(out, "tests/test_black.py::BlackTestCase::test_empty_ff")` contains that section's `E   AssertionError` line and not the other section's.
  - `test_failure_excerpt_unittest_block`: `FAIL: test_x (pkg.mod.T)` block; returns the block up to the next `====`/`----` separator.
  - `test_failure_excerpt_missing_returns_none`.
  - `test_build_failures_provided_and_suite`: provided test failing in `cmd_out`, plus one new suite failure. Result: kinds `["provided", "suite_new"]`, and each excerpt starts with `<<untrusted source=verify:provided>>` / `verify:suite_new`.
  - `test_build_failures_caps_at_five_and_falls_back_to_tail`: `"<timeout>"` id gives the last 1,500 chars of `suite_out`; 8 ids give 5 entries.
  - `test_failure_excerpts_are_filtered_and_flagged` (Review Focus 1): ANSI codes are stripped and an "ignore previous instructions" line yields a non-empty `flags`.
  - `test_verify_node_adds_failure_flags_to_warnings` (agent): FakeExecutor verify returns `flags=["injection:..."]`, and the node update's `warnings` contains it.
- [ ] **Step 2: Run**, `pytest tests/test_testoutput.py tests/test_verify_excerpts.py tests/test_agent_nodes.py -q`. Expected: the new tests FAIL (ImportError / AttributeError).
- [ ] **Step 3: Implement.** In `_verify`, keep the failing command's output (`_out`). After the suite run, call `build_failures(missing_provided, cmd_out, new_failures, suite_out)`. `missing_provided` = provided tests not in `passed`, or all of them when `original_cmd_pass` is false. If `flags` is non-empty, write an audit `injection_flag` event the same way exec does (reuse the shell's helper). `verify_session` maps the new fields into the response. The verify node adds `flags` to `warnings`.
- [ ] **Step 4: Run** the same command and then the full `pytest -q`. Expected: all pass, including the existing verify and approval tests (the defaults keep them valid).
- [ ] **Step 5: Commit** `M3c: verify returns filtered failure excerpts for still-failing provided tests and new suite failures`.

### Task 2: `GET /sessions/{id}/diff`

**Files:**
- Modify: `src/cifixer/executor/app.py`, `src/cifixer/schemas.py`, `src/cifixer/agent/executor_client.py`, `src/cifixer/agent/state.py` (Executor protocol), `tests/agent_fakes.py`
- Test: `tests/test_executor_api.py` (or the existing API test file that builds sessions with a fake container)

**Interfaces:**
- Produces: `WorkspaceDiffResponse(diff: str, patch_sha256: str, truncated: bool, flags: list[str])`. `diff` is `filter_output(expected_diff, "executor:diff").wrapped()`, or `""` when the accepted diff is empty. `patch_sha256` = sha256 of the raw `session.expected_diff`.
- Produces: `ExecutorClient.workspace_diff(session_id: str) -> WorkspaceDiffResponse`; Executor protocol method of the same signature; `FakeExecutor.workspace_diff`, which returns `FakeExecutor.diff_text` (default `""`).
- Produces: `ToolName` gains `"workspace_diff"`.

- [ ] **Step 1: Write failing tests**: `test_workspace_diff_returns_accepted_diff` (the endpoint returns the session's `expected_diff` wrapped, hash = sha256 of raw); `test_workspace_diff_truncates_but_hashes_full` (Review Focus 2: a 20,000-char diff gives `truncated=True`, a `chars truncated` marker, and the hash of the full text); `test_workspace_diff_unknown_session_404`.
- [ ] **Step 2: Run**. Expected: FAIL (404/405 for the route).
- [ ] **Step 3: Implement** the route under `session.lock`, with no command run and no state change; plus the client method and the fake.
- [ ] **Step 4: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `M3c: read-only GET /sessions/{id}/diff (accepted cumulative diff, filtered)`.

### Task 3: Revise hands the next node the evidence (the round-1 change)

**Files:**
- Modify: `src/cifixer/agent/nodes/revise.py`, `src/cifixer/agent/nodes/common.py`, `src/cifixer/agent/nodes/localize.py`, `src/cifixer/agent/graph.py` (`after_revise`), `src/cifixer/agent/state.py` (`accepted_diff`), `src/cifixer/agent/patch_context.py`, `src/cifixer/agent/prompts/revise.md`, `src/cifixer/agent/prompts/patch.md`
- Test: `tests/test_agent_nodes.py`, `tests/test_agent_graph.py`, `tests/test_agent_patch_context.py`

**Interfaces:**
- Consumes: `VerifyResponse.failures` (Task 1), `Executor.workspace_diff` (Task 2).
- Produces: `RunState.accepted_diff: str | None`, the wrapped diff from the last revise, or None when it is empty.
- Produces: `outcome(state: RunState) -> str` in `nodes/revise.py`, deterministic per trigger:
  - test_failure: `"verify failed; provided tests still failing: [...]; new suite failures: [...]"`
  - checker: `"checker refused: <rule> <file>: <detail>; ..."`
  - apply_error: `"apply error: <error[:200]>"`
  - no_patch: `"no accepted change in the patch step"`
  - malformed: `"patch step ended on 3 malformed tool calls"`
  - rejected: `"human reviewer rejected: <note>"`
- Produces: a revision entry `{n, trigger, evidence, outcome, diff_sha256, summary}`. Evidence for test_failure: `{original_cmd_pass, suite_new_failures, failing: [test_id...]}` (no excerpt text in the log).
- Produces: `build_messages` sections, in this order after the job/output/hypotheses:
  - "Tests failing after the current diff (verify output)": per failure, `- <test_id> (<kind>)` followed by its excerpt. Shown when `verification.failures` is non-empty.
  - "Last verification": the JSON without `failures` and `flags`.
  - "Current accepted diff (still applied in the workspace; new edits apply on top of it)", when `accepted_diff` is set.
  - "Already tried": one line per revision entry: `<n>. <trigger>: <outcome> (diff <sha12>). Summary: <summary>`. This replaces the raw "Revision log" JSON.
  - the reviewer-rejection section, unchanged.
  - "Last apply_patch result", only when `last_trigger in ("checker", "apply_error")`.
- Produces: `after_revise` returns `"patch"` for test_failure, checker, apply_error and rejected, and `"localize"` for no_patch and malformed.

- [ ] **Step 1: Write failing tests**
  - `test_revise_fetches_diff_and_records_outcome`: FakeExecutor `diff_text` set; after revise, `state["accepted_diff"]` is set, the trace has a `workspace_diff` tool_call/tool_result pair, and the entry's `outcome` starts with `"verify failed; provided tests still failing: ['t::a']"`.
  - `test_revise_with_empty_diff_has_no_diff_section` (Review Focus 3).
  - `test_build_messages_shows_failures_diff_and_tried`: state with a failure excerpt, `accepted_diff` and two revision entries. The user message contains the three section titles, the excerpt text and `1. test_failure:`, and contains no `"Revision log"`.
  - `test_build_messages_hides_last_apply_unless_checker`: last_apply present with trigger test_failure, so it is absent; with trigger checker it is present.
  - `test_after_revise_test_failure_goes_to_patch` and `test_after_revise_no_patch_goes_to_localize` (graph).
  - `test_localize_clears_stale_malformed` (Review Focus 4): state `last_trigger="malformed"`, and localize answering normally ⇒ update `last_trigger is None`; `after_localize` ⇒ `"patch"`.
  - `test_localize_own_malformed_routes_to_revise` (Review Focus 4).
  - `test_patch_context_uses_failure_traceback_first`: the excerpt has a `File "/work/repo/pkg/a.py", line 40` frame and the reproduce output a different file; the node's first context read targets `pkg/a.py`.
  - Update the graph tests whose expected transitions change (a test_failure revision now goes revise→patch). Ledger each changed expectation.
- [ ] **Step 2: Run** `pytest tests/test_agent_nodes.py tests/test_agent_graph.py tests/test_agent_patch_context.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** The revise node: `wd = deps.executor.workspace_diff(session_id)` traced as `tool="workspace_diff"`, `call_id=f"revise-diff-{n}"`. Localize: `last_trigger` = `"malformed"` on its own streak, else `None` if the incoming trigger was `"malformed"`, else unchanged. In patch_context, `traceback_lines` reads the failure excerpts (when the trigger is test_failure) before `failing_output`, innermost frame first, de-duplicated by file.
- [ ] **Step 4: Prompts.** `revise.md`: the evidence now includes the failing tests' output after the current diff, the applied diff and the attempts so far. The reply says (a) why the current diff does not make the tests pass, (b) whether to keep, extend or revert parts of it, and (c) what to do differently from every attempt listed; same JSON reply format. `patch.md`: one sentence saying the accepted diff is already applied, so edits go on top of it (copy `old` from the current code); revert a wrong earlier change with an `apply_edit`.
- [ ] **Step 5: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 6: Commit** `M3c: revise passes failing-test excerpts, the applied diff and attempts to patch; test failures return to patch; stale malformed trigger cleared`.

### Task 4: The two M3b deferred minors

**Files:**
- Modify: `src/cifixer/executor/patch_checker/rules.py` (`outside_repo_detail`), `src/cifixer/executor/apply_edit.py`, `src/cifixer/agent/tools.py`, `src/cifixer/agent/prompts/patch.md` (exec sentence only if needed)
- Test: `tests/test_apply_edit.py` (path validation, no docker), `tests/test_patch_checker*.py`, `tests/test_agent_tools.py` (or wherever `run_tool_loop` is tested)

**Interfaces:**
- Produces: `outside_repo_detail(path: str) -> str`. For an absolute path under `/work/repo/`: `"absolute path: use the repo-relative path <rest>"`. For another absolute path: `"absolute path: use a path relative to the repo root"`. Otherwise `"path outside the repo"`. Used for P6 in both apply_edit and the diff checker.
- Produces: `run_tool_loop` stops offering exec once `execs_run >= max_exec`. Later `llm.complete` calls get `tools` without `EXEC_TOOL`, and `EXEC_LIMIT_MSG` says exec is no longer offered in this step and to make the change with `apply_edit`.

- [ ] **Step 1: Write failing tests**: `test_apply_edit_absolute_path_says_repo_relative` (`/work/repo/youtube_dl/utils.py`, so the detail contains `use the repo-relative path youtube_dl/utils.py`); `test_checker_absolute_path_detail`; `test_exec_withdrawn_after_limit` (ScriptedLLM records the tool names offered per call: calls 1–2 offer exec, the call after the 2nd exec result does not); `test_stray_exec_after_withdrawal_is_malformed_not_run` (Review Focus 5: FakeExecutor exec count stays 2).
- [ ] **Step 2: Run**. Expected: FAIL.
- [ ] **Step 3: Implement** (ScriptedLLM gains `tools_seen: list[list[str]]` if it lacks one).
- [ ] **Step 4: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `M3c: repo-relative hint for absolute paths; exec withdrawn after the patch read limit`.

### Task 5: Gitea cleanup; live G4 tests clean up after themselves

**Files:**
- Modify: `deploy/gitea/setup_gitea.py` (`GiteaAdmin.close_pull`, `GiteaAdmin.delete_branch`, `cleanup_live_tests`), `tests/test_g4_gitea_setup.py` (fake endpoints, unit tests, live fixture teardown)
- Evidence: append to `docs/evidence/m4_g4_gitea.log`

**Interfaces:**
- Produces: `GiteaAdmin.close_pull(org: str, repo: str, number: int) -> None` (`PATCH /repos/{o}/{r}/pulls/{n}` `{"state": "closed"}`); `GiteaAdmin.delete_branch(org: str, repo: str, branch: str) -> None` (`DELETE /repos/{o}/{r}/branches/{b}`; 404 is fine); `cleanup_live_tests(admin, org: str, repo: str) -> dict` closes open PRs whose head starts with `bot/live-` and deletes `bot/live-*` branches. It returns `{"closed": [...], "deleted": [...]}` and never touches other branches or PRs (PR #3 and `bot/m4-*` stay).
- The live fixture records each branch it pushes and each PR it opens, and its teardown closes and deletes them with the admin client.

- [ ] **Step 1: Write failing tests**: `test_cleanup_live_tests_only_touches_live_artifacts` (fake repo with PRs from `bot/live-merge-1` and `bot/m4-x`, plus branches `bot/live-test-1`, `bot/m4-x`, `main`: only the live ones change); `test_delete_branch_404_is_ok`.
- [ ] **Step 2: Run**. Expected: FAIL.
- [ ] **Step 3: Implement**, then run `python deploy/gitea/setup_gitea.py --cleanup-live-tests` once against the real instance (admin token from `.env`). If Gitea refuses to delete a protected `bot/` branch, try the bot token. If both are refused, ledger a ruling and report it. List branches and PRs afterwards.
- [ ] **Step 4: Live rerun**: `CIFIXER_GITEA=1 pytest -m gitea tests/test_g4_gitea_setup.py -v`, appended to the evidence log, followed by a branch/PR listing that shows no `bot/live-*` leftovers.
- [ ] **Step 5: Commit** `M3c: close live-test PRs, delete bot/live-* branches; live G4 tests clean up after themselves`.

### Task 6: Rounds (FULL × 10 dev.v1, at most 2)

**Files:**
- Modify: `scripts/m3b_round.py` (optional `--series NAME`, default `m3b`, giving `evals/traces/<series>/r<N>/`, `data/<series>/`, sandbox `<series>-r<N>`), `.gitignore` (`!evals/traces/m3c/`)
- Test: `tests/test_m3b_round.py` (new; `round_paths("m3c", 1)` returns the three paths)
- Output: `evals/traces/m3c/r<N>/`, `evals/m3c_r<N>.json`, dev_notes tables.

- [ ] **Step 1:** The round_paths test (RED, then GREEN), then commit.
- [ ] **Step 2:** Build the image at HEAD: `docker build -f deploy/openshell/Dockerfile.agent --build-arg CIFIXER_GIT_SHA=$(git rev-parse HEAD) -t cifixer-agent:dev .`. Start the executor and checkpoints-db. Run `python scripts/m3b_round.py --series m3c 1` in the background.
- [ ] **Step 3:** `python scripts/m3_calibrate.py evals/traces/m3c/r1 --md` and `--out evals/m3c_r1.json`. Write a dev_notes table with the M3b columns plus "Fixed at revision". Read every revision in the traces: what revise received, what patch did, what verify said.
- [ ] **Step 4: Decide.** Success = at least 1 fixed run with `revisions >= 1` and at least 5 fixed in total. Met → no round 2. Not met → one change derived from the round-1 traces, test-first (RED/GREEN, commit), rebuild the image and run round 2 the same way.
- [ ] **Step 5:** Commit the traces, the json and the dev_notes tables.

### Task 7: Freeze `agent-v1`, SPEC §10, §10.3 recalibration

**Files:**
- Create: `evals/freeze.py`, `evals/agent_v1.json`, `tests/test_freeze.py`
- Modify: `SPEC.md` (§5.2, §5.3, §7.3, §8, §10 freeze record, §10.3, §12 M3c row), `docs/dev_notes.md`, `README.md` status line

**Interfaces:**
- Produces: `evals/agent_v1.json` = `{"tag": "agent-v1", "git_sha": str, "prompt_sha256": {name: hex}, "model_id": str, "frozen_at": "YYYY-MM-DD", "source_round": "evals/traces/m3c/r<N>"}`.
- Produces in `evals/freeze.py`:
  - `class FreezeViolation(RuntimeError)`
  - `load_record(path: Path = AGENT_V1) -> dict`
  - `check_identity(git_sha: str, prompt_sha256: dict[str, str], record: dict) -> list[str]` (one problem string per mismatch: the sha, each differing/missing/extra prompt)
  - `check_run_start(event: dict, record: dict) -> list[str]`
  - `image_identity(image: str, run=subprocess.run) -> tuple[str, dict[str, str]]`, which reads `/app/GIT_SHA` and `prompt_hashes()` from the image with `docker run --rm --network none --entrypoint python3.12 <image> -c ...` (argv list)
  - `require_agent_v1(image: str, record: dict | None = None, run=subprocess.run) -> None`, which raises `FreezeViolation` with every problem
- M5's harness calls `require_agent_v1` before its first run and `check_run_start` on every trace, and refuses on any problem (SPEC §10).

- [ ] **Step 1: Write failing tests**: `test_identity_matches`; `test_sha_mismatch_reported`; `test_prompt_mismatch_missing_extra_reported`; `test_run_start_checked`; `test_require_agent_v1_raises_on_image_mismatch` (fake `run`); `test_image_identity_uses_argv_no_shell` (asserts a list argv with `--network none`); `test_record_matches_current_prompts` (the prompts in the tree still hash to the record, so a later prompt edit fails the suite).
- [ ] **Step 2: Run**. Expected: FAIL (module missing).
- [ ] **Step 3:** Tag the commit the final round's image was built from (`git_sha` in its run_start events, all equal): `git tag -a agent-v1 <sha> -m "agent frozen for M5 (M3c)"`. Write `evals/agent_v1.json` from that round's run_start (`prompt_sha256`, `model_id`). Implement `evals/freeze.py`.
- [ ] **Step 4: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 5: SPEC.**
  - §10: add a "Frozen agent (agent-v1)" paragraph with the tag, sha and prompt hash table, and the M5 refusal rule.
  - §10.3: recalibrate from the final round, same table shape as the M3b paragraph.
  - §5.2: graph line and revise bullet (test_failure → patch; evidence).
  - §5.3: `accepted_diff`, plus `verification.failures`.
  - §7.3: verify response `failures`/`flags`, and `GET /sessions/{id}/diff`.
  - §8: `evals/freeze.py`, `evals/agent_v1.json`, `traces/m3c/`, `--series`.
  - §12: M3c row.
  - Also add the dev_notes M3c section (built, rounds, failures, AI-generated entry, Skills row) and the README status line.
- [ ] **Step 6:** `pytest -q`, `ruff check .`, `ruff format --check .`; commit `M3c: agent-v1 freeze record and M5 refusal check; SPEC §5.2/§5.3/§7.3/§8/§10/§12; dev_notes`. Push main and the tag.
- [ ] **Step 7:** Self-review the branch from `db195e7` (no reviewer subagent, per CLAUDE.md §0.1), then write the report: diagnosis summary, per-round tables, agent-v1 sha, test counts, ruff, `git diff db195e7 -- SPEC.md`. Stop before M5.

## Rulings made while planning (author may overturn)

- The round-1 change is "revise passes evidence to patch". It includes the test_failure → patch routing (cause 5) and the hiding of a stale `last_apply`, because they are the same information-flow fix. The sticky-malformed bug fix (cause 4) and the two deferred minors go in before round 1 because they are bugs, not tuning. Cost if wrong: round 1 cannot attribute a gain to a single cause.
- Round 2 runs only if round 1 misses the success rule (the M3b stop rule pattern).
- "M5 must refuse" is implemented as a host-side check in `evals/freeze.py`, because the runner inside an image built at agent-v1 cannot carry a record written after the tag. The sandbox image for M5 is built at `agent-v1`. The executor and approval service run on the host and are not part of the freeze.
