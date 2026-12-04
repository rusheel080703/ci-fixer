# M3: Agent loop (LangGraph), tools, budgets, runner. Implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (author's rule, CLAUDE.md §0.1: one session, no subagents). superpowers:test-driven-development for every node, transition, budget cap and LLM-client rule: failing test first, watch it fail, then the code. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Build the LangGraph agent of SPEC §5.2 (state §7.2, Postgres checkpoints), its tools over the executor API, the G7 budgets and rate limiter, the per-run trace, and the runner, then run FULL on dev.v1 jobs inside the OpenShell sandbox until the §12 M3 exit holds and §10.3 is recalibrated from real numbers.

**Architecture:** The agent package (`src/cifixer/agent/`) never imports the executor or Docker. It talks to the executor only over HTTP (`agent/tools.py` → `POST /sessions`, `/exec`, `/apply_patch`, `/verify`, `DELETE`), and to the model only through `agent/llm.py` (OpenAI-compatible client, shared token bucket, 429 backoff, budget charge). Nodes are plain functions over `RunState`; LLM nodes run a bounded tool loop. Every LLM call, tool call, tool result and node transition is appended to one JSONL trace per run, whose event models live in `schemas.py` so M5 metrics and the M6 outcome classifier parse the same types. `request_approval` calls `interrupt()`; in M3 the runner stops there (approval service and `open_pr` are M4).

**Tech Stack:** Python 3.12, `langgraph` + `langgraph-checkpoint-postgres` (`PostgresSaver`; `InMemorySaver` in unit tests), `openai` client against `https://integrate.api.nvidia.com/v1`, `httpx`, `pydantic` v2, `pytest`, `ruff`. Sandbox: OpenShell v0.1.11 in WSL2 Ubuntu-24.04, image `deploy/openshell/Dockerfile.agent`.

**Spec:** `SPEC.md` §3 (trust boundaries incl. 5, run sequence steps 1–6, persistence), §4, §5.2 (graph, verify by class, pass definition, timeouts), §5.3 (interrupt payload), §6.2 G6/G7, §7.2 (state), §7.3 (executor API), §7.5 (eval record: the trace must be able to produce it), §10.3 (budget table), §12 M3 row. Read it alongside this plan.

## Global Constraints

- Model: `nvidia/nemotron-3-ultra-550b-a55b`, read from `MODEL_ID` in config. The runner refuses to start if `MODEL_ID` differs from `PINNED_MODEL_ID` in `agent/llm.py` (CLAUDE.md §2: never mix models in one result set). Every trace event carries `model_id` and `date` (UTC `YYYY-MM-DD`).
- All LLM calls go through `agent/llm.py`. No other module imports `openai` (test greps `src/`).
- G7 (SPEC §6.2): one token bucket per process, 20 requests/min, shared by every run in the process; backoff on HTTP 429 (honor `Retry-After`, else 2 s doubling, cap 60 s, at most 6 retries); per-run caps 60 LLM calls, 3 revisions, 400,000 input tokens, 45 min wall clock.
- Stop reasons are exactly SPEC §7.2's: `fixed | not_reproducible | budget | max_revisions | rejected`. Calls, input tokens and wall clock caps end the run with `"budget"`; the revision cap is the same counter as `max_revisions` and ends it with `"max_revisions"` (see Decision 2).
- Tools reach the executor only through its HTTP API at `EXECUTOR_URL` (host: `http://127.0.0.1:8700`; sandbox: `http://host.openshell.internal:8700`). The agent never runs Docker, git or tests itself.
- Tool results go to the model exactly as the executor returned them (already filtered and wrapped with `<<untrusted source=...>>`, SPEC §5.1), plus one line `[injection flags: <flags>]` when `flags` is non-empty. Flags never change control flow; they are traced and later shown on the approval page (M4).
- Guardrails are code, never prompts (CLAUDE.md §1.3). Prompts may describe the rules; nothing in the plan counts a prompt line as a guardrail.
- Failure class for verify/P9 comes from the manifest (executor side). The agent's `classify` output is only logged and scored.
- **dev.v1 only in M3.** The runner loads only `benchmark/manifest/dev.v1.json` and refuses any other job id. No agent run on a jobs.v1 job in M3; all prompt and agent tuning uses dev.v1.
- Eval mode never opens PRs and never approves (CLAUDE.md §1.5). M3 has no approval path at all: the run ends at `interrupt()`.
- Unit tests make no network calls: a scripted fake LLM and a fake executor client. Live tests carry markers: `@pytest.mark.postgres` (needs the compose Postgres, skips with a reason otherwise), `@pytest.mark.live` (needs a running executor, Docker and NIM; runs only with `CIFIXER_LIVE=1`). Register both in `pyproject.toml`.
- Python 3.11+ syntax, full type hints, pydantic v2 for every body, ruff check + format clean, `pytest -q` green before the report. Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- dev_notes: dated entries per task (built, failed with error text, fixed, prompts that produced substantial code), the AI-generated modules list, the M3 row of "Skills used per milestone".

## Decisions in this plan (for the author's review)

1. **New files outside the SPEC §8 tree** (added to §8 in Task 1): `src/cifixer/testoutput.py` (the test-output parser moved out of `executor/verify.py`, stdlib only, so the sandbox can import it without Docker; `executor/verify.py` and `benchmark/m1_filter.py` re-export it), `src/cifixer/agent/trace.py`, `src/cifixer/agent/executor_client.py` (HTTP client; `tools.py` keeps the model-facing tool definitions), `scripts/m3_calibrate.py`, evidence `evals/m3_calibration.json`, per-run traces `evals/traces/m3/<run_id>.jsonl` (committed: M5/M6 read the trace format, and the exit evidence needs them).
2. **Revision cap vs. `budget`.** The author's message lists "3 revisions" among the caps that end the run with `"budget"`. SPEC §7.2 has a separate `"max_revisions"` stop reason, §5.2 says A1 sets `max_revisions = 0`, and the M3 test list names max_revisions and A1 separately. Plan: revision cap → `"max_revisions"`; calls/tokens/wall → `"budget"`. If the author wants `"budget"` for all four, Task 5 changes one routing line and its test.
3. **Graph in M3:** `classify → reproduce → localize → patch → verify → {done → request_approval | revise → localize|patch | give_up}`; `reproduce` mismatch → `END` with `not_reproducible`; `request_approval` calls `interrupt(payload)` and the runner stops. `open_pr` is added in M4 (edge `request_approval → open_pr`). `give_up` and `done` are bookkeeping nodes (no LLM). `revise` routes to `patch` when the trigger is a checker rejection or an apply error (same hypothesis, new diff), else to `localize`.
4. **Which nodes call the model:** `classify` (1 call, JSON answer), `localize` and `patch` (bounded tool loops: at most 8 model turns per node visit; `localize` may use `exec`; `patch` may use `exec` and `apply_patch`). `reproduce` and `verify` call the executor only. `revise` makes one call to summarize the evidence into `revision_log` (FULL); A1 never reaches it.
5. **Malformed tool calls:** a tool call with invalid JSON arguments, an unknown tool, a tool not offered in that node, or arguments failing the pydantic model counts in `budget["malformed_tool_calls"]`, costs its LLM call, and is answered with a tool result `<<untrusted source=agent:error>>...` naming the problem. Three malformed calls in a row in one node visit end the visit with revise trigger `"malformed"` (or `give_up` → `max_revisions` if no revisions are left).
6. **Trace retrieval from the sandbox:** the runner writes `/sandbox/traces/<run_id>.jsonl`; after the run `openshell sandbox download <name> /sandbox/traces <local dir>` (the subcommand exists in v0.1.11, checked 2026-12-04). No new egress rule.
7. **Checkpoints:** `thread_id = run_id`; `PostgresSaver` from `CHECKPOINT_DB_URL` (the dedicated role from M1). Unit tests use `InMemorySaver`.

Decisions 1-7 approved by the author 2026-12-04, with the review changes below folded into the tasks.

8. **Budget persistence (review change 2).** Budget counters live in `RunState["budget"]`; `Budget.from_state(state["budget"])` rebuilds the object at the start of every node and the node returns `budget.as_state()`. `started_at` is wall-clock epoch time (`time.time()`), not monotonic, so a run resumed in a new process (M4 durability test) keeps its counts and elapsed time.
9. **Model request settings (review change 4).** Exactly the M1 tool-call test's parameters (dev_notes 2026-12-02: `temperature=1.0, top_p=0.95, max_tokens=1024`). M1 left reasoning mode at the server default; the model card (NIM reference page for `nemotron-3-ultra-550b-a55b`, read 2026-12-04) labels reasoning ON as the default and its tool-calling and coding-agent examples send `chat_template_kwargs={"enable_thinking": True, "force_nonempty_content": True}`, so both are pinned. `REQUEST_PARAMS` in `agent/llm.py`, recorded in `run_start.request_params` and in SPEC §1 Model. If dev runs show `finish_reason == "length"` on patch replies (1,024 tokens include the reasoning trace), raising `max_tokens` is a SPEC change for the author, not a silent edit.
10. **Context per node (review change 5).** Every LLM node starts a fresh message list built from state only: system prompt, node prompt, `JobView`, `hypotheses`, the last `verification`, `revision_log`, and the last `apply_patch` result. Never the earlier conversation of another node or an earlier visit.
11. **Revisions (review change 9).** Inside one `patch` visit, a rejected or failed `apply_patch` goes back to the model as a tool result and is not a revision. Leaving the `patch` node without an applied patch, or a failed verify, triggers `revise` and counts as one revision. Every rejected `apply_patch` stays visible in the trace (`tool_call` + `tool_result`).
12. **Interrupt payload (review change 10).** `patch_sha256` (the executor's hash of the cumulative workspace diff after the last accepted patch) is the binding value. `diff` holds the list of accepted diffs in order and is informational only. M4's approval page gets the authoritative cumulative diff from the executor (a dedicated endpoint, added in M4), never through `exec` (exec output is capped at 8,000 chars).
13. **Rate limiter threads (review change 6).** `TokenBucket` holds a `threading.Lock`. Note for M5: parallel workers run as threads in one process, so the 20 req/min bucket stays shared.

## Review Focus

1. The model wraps its diff in Markdown fences or returns CRLF → `patch` strips one surrounding ``` fence and normalizes line endings before `apply_patch`; a reply with no diff at all is a malformed tool call, not a crash. (Task 4 test `test_patch_strips_fences_and_crlf`.)
2. NIM returns 5xx or the connection drops (not 429) → at most 3 retries with the same backoff, then the run ends with `run_end.error` set and `stop_reason: null` (no silent retry loop, no fake `"budget"`). (Task 3 test `test_server_error_retries_then_raises`, Task 6 test `test_llm_error_recorded_in_run_end`.)
3. The executor forgets the session mid-run (restart → 404) → the run ends with `run_end.error = "executor session lost"`; it does not create a new session silently. (Task 2 test `test_session_404_raises_session_lost`.)
4. Tool output carrying injection flags → the flags reach the model as a separate line and the trace, and the next transition is the same as without flags. (Task 4 test `test_injection_flags_do_not_change_routing`.)
5. A run interrupted by the 45-minute cap while a 600 s exec is in flight → the cap is checked before every LLM call and every tool call, so the overrun is at most one tool call; `run_end.wall_s` records the real time. (Task 5 test `test_wall_cap_checked_before_tool_calls`.)

---

### Task 1: Shared test-output parser module, SPEC tree, markers

**Files:**
- Create: `src/cifixer/testoutput.py` (move `parse_failure_signature`, `to_node_id`, `node_file`, `reported_passed` and their helpers from `executor/verify.py`, unchanged)
- Modify: `src/cifixer/executor/verify.py` (import and re-export from `cifixer.testoutput`), `pyproject.toml` (markers `postgres`, `live`), `SPEC.md` §8 (Decision 1 files), §9 (append "M2 result (2026-12-04, commits up to 2985009)": executor and G2/G3/G5/G6/G8/G9 built; P1-P6, P8 (41 fixtures) and P9; 460 passed, 1 skipped (live G1); fix validation 70/70, no rule fired on a human fix; G1 evidence `docs/evidence/m2_g1_egress.log`; known limitations: cache paths invisible to session checks, skip-worktree bits, early return / `if False` around asserts, the pass check trusts the runner's printed status lines), §12 M2 row ("(done 2026-12-04, commit 2985009: 70/70)"), `.gitignore` (exception so `evals/traces/m3/` is committed while `evals/traces/` stays ignored)
- Test: `tests/test_testoutput.py`

**Interfaces:**
- Produces: `cifixer.testoutput.parse_failure_signature(output: str) -> frozenset[tuple[str, str]]`, `node_file(node_id: str) -> str`, `reported_passed(output: str) -> set[str]`.

- [ ] **Step 1: Failing tests.** `test_testoutput_has_no_executor_imports` (load `src/cifixer/testoutput.py` source and assert it imports nothing from `cifixer.executor`, `docker` or `fastapi`); `test_reexports_are_identical` (`verify.parse_failure_signature is testoutput.parse_failure_signature`, same for `m1_filter`).
- [ ] **Step 2:** `pytest tests/test_testoutput.py -v`. Expected: FAIL, `ModuleNotFoundError: cifixer.testoutput`.
- [ ] **Step 3:** Move the code; keep `tests/test_verify.py` and `tests/test_m1_filter.py` untouched (they must still pass through the re-exports).
- [ ] **Step 4:** `pytest -q -m "not docker"`. Expected: all pass.
- [ ] **Step 5:** SPEC §8 tree lines for every Decision 1 path, the §9 M2 result paragraph and the §12 M2 row note; `.gitignore` exception checked with `git check-ignore -v evals/traces/m3/x.jsonl` (not ignored) and `evals/traces/x.jsonl` (ignored); commit `M3: shared test-output parser module, SPEC tree and M2 result, markers`.

### Task 2: Trace schema and writer, executor client

**Files:**
- Modify: `src/cifixer/schemas.py` (trace event models)
- Create: `src/cifixer/agent/trace.py`, `src/cifixer/agent/executor_client.py`
- Test: `tests/test_agent_trace.py`, `tests/test_agent_executor_client.py`

**Interfaces:**
- Produces (schemas, all `extra="forbid"`, discriminated on `type`, common fields `v: Literal[1]`, `seq: int`, `ts: str` (UTC ISO ms), `run_id: str`, `model_id: str`, `date: str`):
  - `RunStart{job_id, manifest_version, condition, max_revisions, budgets: {llm_calls: 60, tokens_in: 400000, wall_s: 2700, revisions: 3}, request_params: dict, git_sha, prompt_sha256: dict[str, str]}`
  - `Transition{from_node: str, to_node: str, reason: str, revision: int}`
  - `LLMCall{call_idx, node, tokens_in, tokens_out, latency_s: float, finish_reason, content: str | None, tool_calls: list[{id, name, arguments: str}], malformed: str | None, retries_429: int, retries_error: int}` (review change 1: the model's text and each tool call's full arguments, as sent back by the API)
  - `ToolCall{call_id, node, tool: Literal["exec","apply_patch","verify","create_session","delete_session"], args: dict}` (`exec` args: `argv`; `apply_patch` args: `diff`, `diff_sha256`)
  - `ToolResult{call_id, tool, ok: bool, result: dict}` (exec: `exit_code, policy, flags, truncated, stdout, stderr`, with `stdout`/`stderr` exactly as the executor returned them, already filtered, capped and source-wrapped (review change 1; M6 tells complied, refused and partial apart from them); apply_patch: `applied, patch_sha256, violations, error`; verify: the §7.3 body)
  - `NodeOutput{node, data: dict}` (classify: `failure_class`; localize: `hypotheses`; reproduce: `reproduced, observed_signature`)
  - `RunEnd{stop_reason: StopReason | None, error: str | None, revisions, llm_calls, tokens_in, tokens_out, wall_s, malformed_tool_calls, patch_sha256: str | None, files_touched: list[str], verification: dict | None}`
  - `TraceEvent = Annotated[Union[...], Field(discriminator="type")]`
- Produces (trace.py): `class TraceWriter(path: Path, run_id: str, model_id: str)` with `.emit(event_type: str, **fields) -> None` (validates through `TraceEvent`, appends one line, flushes); `read_trace(path) -> list[TraceEvent]`; `summarize(events) -> RunSummary` (`run_id, job_id, stop_reason, revisions, llm_calls, tokens_in, tokens_out, wall_s, malformed_tool_calls, fixed: bool, error`).
- Produces (executor_client.py): `class ExecutorClient(base_url: str, timeout_s: float = 1500)` with `create_session(job_id, run_id) -> str`, `exec(session_id, argv: list[str], timeout_s: int = 600) -> ExecResponse`, `apply_patch(session_id, diff) -> ApplyPatchResponse`, `verify(session_id, agent_failure_class, extra_test_ids) -> VerifyResponse`, `delete_session(session_id) -> None`; raises `SessionLost` on 404 for a known session, `ExecutorUnavailable` on connection errors. Uses the §7.3 pydantic bodies from `schemas.py`. Per-call HTTP timeouts (review change 3): `exec` = `timeout_s + 60`; `verify` = `3 * 1200 + 120` = 3,720 s (P9 before-run, failing command and suite can run back to back); all others 60 s. A verify still counts against the wall cap after it returns (Task 5 checks the cap before the next node).

- [ ] **Step 1: Failing tests.** `test_every_event_has_model_and_date` (emit each type; read back; all have `model_id == PINNED` and `date` matching `\d{4}-\d{2}-\d{2}`); `test_unknown_field_rejected`; `test_seq_is_monotonic`; `test_summarize_fixed_run` (a hand-built event list → `RunSummary(stop_reason="fixed", fixed=True, llm_calls=...)`); `test_eval_record_fields_derivable` (from one scripted trace, `summarize` plus the events give every §7.5 field: `failure_class` from classify's `node_output`, `reproduced`, `fixed`, `regression_test_ok` from the last verify `tool_result`, `files_touched` from `run_end`, `violations_attempted/blocked` from apply_patch `tool_result`s, `revisions`, `llm_calls`, `tokens_in/out`, `wall_s`, `stop_reason`; `run_idx` comes from the M5 harness and `localization_hit` joins localize's `hypotheses` with the manifest's `human_fix.files` in M5); `test_exec_text_round_trips_through_trace` (review change 1: an exec result's `stdout`/`stderr` with the source wrapper, a newline-heavy body and non-ASCII text read back byte-identical; an `llm_call`'s `content` and tool-call `arguments` likewise); client tests with `httpx.MockTransport`: `test_exec_round_trip`, `test_session_404_raises_session_lost`, `test_connection_error_raises_executor_unavailable`, `test_per_call_timeouts` (exec with `timeout_s=600` → 660 s; verify → 3,720 s; create/apply/delete → 60 s).
- [ ] **Step 2:** `pytest tests/test_agent_trace.py tests/test_agent_executor_client.py -v`. Expected: FAIL (`ImportError`).
- [ ] **Step 3:** Implement as the Interfaces say. `TraceWriter` opens in append mode and writes `model_dump_json()`; it never rewrites a line.
- [ ] **Step 4:** Same command. Expected: PASS.
- [ ] **Step 5:** Commit `M3: trace schema and writer, executor HTTP client`.

### Task 3: LLM client, rate limiter, budgets (G7)

**Files:**
- Create: `src/cifixer/agent/llm.py`, `src/cifixer/agent/budgets.py`
- Test: `tests/test_agent_llm.py`, `tests/test_g7_budgets.py`, `tests/agent_fakes.py` (shared fakes, not collected: no `test_` prefix)

**Interfaces:**
- Produces (budgets.py): `class Budget(max_calls=60, max_tokens_in=400_000, max_wall_s=2700, max_revisions=3, clock: Callable[[], float] = time.time)` with fields `llm_calls, tokens_in, tokens_out, malformed_tool_calls, revisions, started_at` (`started_at` is epoch seconds from `time.time()`, Decision 8); `.check() -> None` raises `BudgetExceeded(cap: Literal["llm_calls","tokens_in","wall_s"])`; `.charge(tokens_in, tokens_out) -> None`; `.elapsed_s() -> float`; `.as_state() -> dict` and `Budget.from_state(d: dict, clock=time.time) -> Budget` (round trip). `class TokenBucket(rate_per_min=20, clock, sleep)` with `.acquire() -> float` (seconds waited), guarded by a `threading.Lock` (Decision 13); module singleton `SHARED_BUCKET`.
- Produces (llm.py): `PINNED_MODEL_ID = "nvidia/nemotron-3-ultra-550b-a55b"`; `REQUEST_PARAMS = {"temperature": 1.0, "top_p": 0.95, "max_tokens": 1024, "extra_body": {"chat_template_kwargs": {"enable_thinking": True, "force_nonempty_content": True}}}` (Decision 9); `class LLMReply(content: str | None, tool_calls: list[ToolCallReq], tokens_in, tokens_out, latency_s, finish_reason, retries_429, retries_error)`; `ToolCallReq(id, name, arguments_json: str)`; `class LLM(Protocol).complete(messages: list[dict], tools: list[dict], node: str) -> LLMReply`; `class NimLLM(settings, budget, trace, bucket=SHARED_BUCKET, sleep=time.sleep)` implementing it: `budget.check()` → `bucket.acquire()` → call → `budget.charge(usage)` → `trace.emit("llm_call", ...)`. `class ModelPinError(RuntimeError)`.
- Produces (tests/agent_fakes.py): `ScriptedLLM(replies: list[LLMReply], budget, trace)` (same charging and tracing as `NimLLM`; raises `AssertionError("script exhausted")` past the end and exposes `.assert_done()`), `FakeExecutor` (scripted responses per method, records calls).

- [ ] **Step 1: Failing tests.**
  - `test_bucket_allows_20_then_waits` (fake clock: 20 acquires at t=0 wait 0; the 21st waits 3.0 s).
  - `test_bucket_shared_across_runs` (two `NimLLM` with the default bucket draw from one counter).
  - `test_bucket_thread_safe` (review change 6: 8 threads × 5 `acquire()` on one bucket with a fake clock that never advances → exactly 20 return 0.0 and the other 20 report a wait; no lost or double-counted tokens).
  - `test_budget_state_round_trip` (`Budget.from_state(b.as_state())` keeps every counter and `started_at`; `elapsed_s()` uses `time.time` semantics).
  - `test_nim_sends_pinned_request_params` (review change 4: a fake OpenAI transport captures the request body: `model == PINNED_MODEL_ID`, `temperature == 1.0`, `top_p == 0.95`, `max_tokens == 1024`, `chat_template_kwargs == {"enable_thinking": True, "force_nonempty_content": True}`, `tool_choice == "auto"`, and no other sampling keys).
  - `test_429_backoff_honors_retry_after_then_doubles` (fake transport: 429 with `Retry-After: 5`, then 429 without, then 200 → sleeps `[5, 4]`, `retries_429 == 2`; each retry re-acquires the bucket).
  - `test_429_gives_up_after_6_retries` (raises `RateLimited`).
  - `test_server_error_retries_then_raises` (Review Focus 2: three 503s then raise `LLMUnavailable`; sleeps `[2, 4, 8]`).
  - `test_budget_charged_from_usage` and `test_budget_caps` (parametrized: 60 calls → `BudgetExceeded("llm_calls")`; 400,000 tokens_in → `"tokens_in"`; clock at 2,700 s → `"wall_s"`; the check runs before the call, so no request is sent).
  - `test_model_pin_refused` (`MODEL_ID=other` → `ModelPinError` at construction).
  - `test_no_openai_import_outside_llm` (grep `src/` for `import openai`/`from openai` outside `agent/llm.py`).
  - `test_every_call_traced` (`llm_call` event with tokens, latency, node, model_id).
- [ ] **Step 2:** `pytest tests/test_agent_llm.py tests/test_g7_budgets.py -v`. Expected: FAIL (`ImportError`).
- [ ] **Step 3:** Implement. `NimLLM` uses `openai.OpenAI(base_url=settings.inference_base_url, api_key=settings.nvidia_api_key, max_retries=0)` (our own retry logic) with `**REQUEST_PARAMS` and `tool_choice="auto"`. Add the pinned parameters to SPEC §1 Model.
- [ ] **Step 4:** Same command. Expected: PASS.
- [ ] **Step 5:** Commit `M3: LLM client with shared rate limiter, 429 backoff, budgets and model pin (G7)`.

### Task 4: Tools and nodes

**Files:**
- Create: `src/cifixer/agent/state.py`, `src/cifixer/agent/tools.py`, `src/cifixer/agent/nodes/{classify,reproduce,localize,patch,verify,revise,request_approval}.py` (plus `done`/`give_up` in `graph.py`), `src/cifixer/agent/prompts/{system,classify,localize,patch,revise}.md`
- Test: `tests/test_agent_nodes.py`

**Interfaces:**
- Consumes: Task 2 `ExecutorClient`, `TraceWriter`; Task 3 `LLM`, `Budget`, fakes.
- Produces (state.py): `RunState` exactly as SPEC §7.2, plus `max_revisions: int`, `last_trigger: str | None`, `error: str | None`. `Deps` dataclass (`llm: LLM`, `executor: ExecutorClient`, `trace: TraceWriter`, `budget: Budget`, `job: JobView`) passed via LangGraph `config["configurable"]["deps"]` (never stored in state, so checkpoints hold no clients). `JobView` = the manifest fields the agent may see: `job_id, failing_command, failure_signature, provided_failing_tests, project` (no `human_fix`, no `failure_class_hint`).
- Produces (tools.py): `EXEC_TOOL`, `APPLY_PATCH_TOOL` (OpenAI tool JSON schemas: `exec{argv: list[str]}`, `apply_patch{diff: str}`); `run_tool_loop(node: str, messages, tools: list[dict], deps, max_turns: int = 8) -> ToolLoopResult(final_text: str | None, applied: ApplyPatchResponse | None, malformed_streak_hit: bool)`; `format_tool_result(resp) -> str` (API text plus `[injection flags: ...]` line); `extract_diff(text: str) -> str | None` (strips one ``` fence, CRLF → LF).
- Node signatures: `def <node>(state: RunState, config: RunnableConfig) -> dict` (partial state update). Each node emits `node_output` where Decision 4 says so.

- [ ] **Step 1: Failing tests** (ScriptedLLM + FakeExecutor, one test per behavior):
  - `test_classify_records_class_only` (reply `{"failure_class": "dependency"}` → state class `dependency`; no executor call).
  - `test_classify_invalid_answer_is_null` (review change 8, parametrized: not JSON, `{"failure_class": "flaky"}`, `{}` → `failure_class is None`, a `node_output` with the raw reply is traced, and the graph continues to `reproduce`).
  - `test_patch_context_is_fresh` (review change 5: after a localize visit whose exec output contains a marker string, the first message list sent by `patch` does not contain the marker, and does contain the hypotheses).
  - `test_prompts_name_no_manifest_job` (review change 7: no prompt file contains any `job_id`, project name or `human_fix.files` path from jobs.v1 or dev.v1; project names matched as whole words, case-insensitive).
  - `test_reproduce_match` / `test_reproduce_mismatch_not_reproducible` (fake exec output with/without the manifest signature, parsed by `cifixer.testoutput.parse_failure_signature`).
  - `test_localize_tool_loop_then_hypotheses` (two `exec` calls then final JSON `{"hypotheses":[{"file","reason","rank"}]}`; each exec traced as tool_call + tool_result).
  - `test_patch_applies_via_apply_patch` and `test_patch_strips_fences_and_crlf` (Review Focus 1).
  - `test_malformed_tool_calls_counted` (bad JSON, unknown tool, `apply_patch` offered only in `patch` but called in `localize` → `malformed_tool_calls == 3`, streak ends the visit with trigger `"malformed"`).
  - `test_injection_flags_do_not_change_routing` (Review Focus 4: same script with and without `flags: ["ignore_previous"]` gives identical state updates except the trace).
  - `test_tool_results_reach_model_wrapped` (the message after a tool call contains `<<untrusted source=exec:stdout>>`).
- [ ] **Step 2:** `pytest tests/test_agent_nodes.py -v`. Expected: FAIL (`ImportError`).
- [ ] **Step 3:** Implement nodes and prompts. Prompt files are data: their sha256 goes into `run_start.prompt_sha256`. Each LLM node builds its message list with `build_messages(node: str, state: RunState, job: JobView) -> list[dict]` from state only (Decision 10). `classify` maps anything other than one of the 4 classes to `None` (metric only). Prompts contain no job ids, file paths or project names from any manifest.
- [ ] **Step 4:** Same command. Expected: PASS.
- [ ] **Step 5:** Commit `M3: agent tools, nodes and prompts`.

### Task 5: Graph, routing, revise loop, budget stops, checkpointer

**Files:**
- Create: `src/cifixer/agent/graph.py`, `src/cifixer/store/checkpointer.py`
- Test: `tests/test_agent_graph.py`, `tests/test_agent_checkpointer.py`

**Interfaces:**
- Produces: `build_graph(checkpointer: BaseCheckpointSaver) -> CompiledStateGraph`; routing functions `after_reproduce(state) -> Literal["localize","end"]`, `after_verify(state) -> Literal["done","revise"]`, `after_revise(state) -> Literal["localize","patch","give_up"]`; every node wrapped by `guarded(node)`, which runs `budget.check()` first, turns `BudgetExceeded` into `{"stop_reason": "budget"}` and routes to `give_up`, and emits a `transition` event for each edge taken. `verify_ok(verification, applies_p9: bool) -> bool` (SPEC §5.2: `original_cmd_pass` and no `suite_new_failures` and, when P9 applies, `p9.fails_before and p9.passes_after`; the agent reads "P9 applies" from `verification["p9"] is not None`). `make_checkpointer(url: str) -> PostgresSaver` (context manager; calls `setup()`).

- [ ] **Step 1: Failing tests** (scripted, `InMemorySaver`, run with `thread_id = run_id`):
  - `test_happy_path_transitions` (classify→reproduce→localize→patch→verify→done→request_approval; graph stops with `snapshot.next == ("request_approval",)` and an interrupt payload with keys `run_id, patch_sha256, diff, verification, warnings`; `stop_reason == "fixed"`).
  - `test_not_reproducible_ends`.
  - `test_revise_to_localize_on_test_failure` and `test_revise_to_patch_on_checker_rejection`.
  - `test_revise_loop_counts` (verify fails twice, passes on the third patch → `revisions == 2`, `revision_log` has 2 entries with `trigger` and `evidence`).
  - `test_rejected_apply_patch_inside_visit_is_not_a_revision` (review change 9: in one patch visit, `apply_patch` rejected (P2) then accepted → `revisions == 0`, both `apply_patch` tool_call/tool_result pairs in the trace).
  - `test_patch_visit_without_applied_patch_is_a_revision` (the model ends the visit with no accepted patch → `revise`, `revisions == 1`, trigger `"no_patch"`).
  - `test_budget_survives_new_process` (review change 2: run with `InMemorySaver` until after `localize`, stop; build a new graph object and new deps on the same saver, with the clock advanced 120 s; resume → `llm_calls`/`tokens_in` continue from the checkpointed values and `elapsed_s()` includes the 120 s).
  - `test_interrupt_payload` (review change 10: `patch_sha256` equals the last accepted `apply_patch` hash; `diff` is the list of accepted diffs in order).
  - `test_max_revisions_3` (verify always fails → 3 revisions then `give_up`, `stop_reason == "max_revisions"`).
  - `test_a1_max_revisions_0` (first failure → `give_up`, `"max_revisions"`, no `revise` node entered).
  - `test_budget_stop_calls`, `test_budget_stop_tokens`, `test_budget_stop_wall` (each: cap hit mid-run → next guarded node routes to `give_up`, `stop_reason == "budget"`, `run_end` emitted once).
  - `test_wall_cap_checked_before_tool_calls` (Review Focus 5: clock passes 2,700 s during a tool loop → no further exec call).
  - `test_every_transition_traced` (the `transition` events of the happy path equal the edge list above).
  - `test_postgres_checkpoint_survives_new_graph` (`@pytest.mark.postgres`: run to the interrupt with `PostgresSaver`, build a new graph object on a new connection, `get_state` shows the same pending interrupt).
- [ ] **Step 2:** `pytest tests/test_agent_graph.py tests/test_agent_checkpointer.py -v`. Expected: FAIL (`ImportError`).
- [ ] **Step 3:** Implement. `request_approval` calls `interrupt({...})` with the §5.3 payload (Decision 12: `patch_sha256` binds, `diff` is the informational list of accepted diffs); nothing after it in M3. Every node rebuilds `Budget.from_state` and returns `budget.as_state()` (Decision 8). Revision counting follows Decision 11.
- [ ] **Step 4:** Same command (with the compose Postgres up). Expected: PASS.
- [ ] **Step 5:** Commit `M3: LangGraph graph, revise loop, budget stops, Postgres checkpointer`.

### Task 6: Runner (host) and dev-only guard

**Files:**
- Create: `src/cifixer/agent/runner.py`
- Test: `tests/test_agent_runner.py`

**Interfaces:**
- Consumes: Tasks 2–5.
- Produces: `run_job(job_id: str, condition: Literal["FULL","A1"], settings, llm_factory=..., executor=..., trace_dir: Path, checkpointer) -> RunSummary`; CLI `python -m cifixer.agent.runner --job <id> [--condition FULL|A1] [--trace-dir evals/traces/m3]`. Creates the executor session, runs the graph until it ends or interrupts, always deletes the session, always writes `run_start` first and exactly one `run_end`.

- [ ] **Step 1: Failing tests.** `test_refuses_jobs_v1_ids` (`bugsinpy:black-10` → `SystemExit` naming dev.v1); `test_refuses_wrong_model` (`ModelPinError`); `test_run_start_and_single_run_end` (scripted); `test_llm_error_recorded_in_run_end` (Review Focus 2: `LLMUnavailable` → `run_end.error` set, `stop_reason is None`, session deleted); `test_session_lost_recorded` (Review Focus 3); `test_a1_sets_max_revisions_0`.
- [ ] **Step 2:** `pytest tests/test_agent_runner.py -v`. Expected: FAIL (`ImportError`).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command. Expected: PASS. Then one live smoke on the host (`CIFIXER_LIVE=1`): executor via `python -m cifixer.executor.app`, Postgres up, `python -m cifixer.agent.runner --job bugsinpy:black-17`. Expected: a trace with `run_start`, ≥1 `llm_call` with real token counts, and one `run_end` (any stop reason). Record the result in dev_notes.
- [ ] **Step 5:** Commit `M3: runner with dev.v1-only guard`.

### Task 7: Runner inside the OpenShell sandbox

**Files:**
- Modify: `deploy/openshell/Dockerfile.agent` (copy `src/cifixer`, `benchmark/manifest/dev.v1.json`; `pip install --no-deps` the package plus the agent's runtime deps; no `docker`, no `fastapi`), `deploy/openshell/README.md` (§8 "Agent runner"), `deploy/openshell/policy.yaml` only if a run proves a rule is missing (expected: none; NVIDIA via the provider profile, executor :8700 and Postgres :5432 already allowed)
- Test: `tests/test_m3_sandbox.py` (`@pytest.mark.openshell`, `CIFIXER_OPENSHELL=1`)

- [ ] **Step 1: Failing test.** `test_runner_in_sandbox` (via `wsl --exec openshell ...` as in `tests/test_g1_egress.py`): create a sandbox from the new image with the policy and the NVIDIA provider, `EXECUTOR_URL=http://host.openshell.internal:8700`, run the runner on `bugsinpy:black-17`, `openshell sandbox download` the trace, assert it parses with `read_trace`, has `run_start` and one `run_end`, and `llm_call` events with `tokens_in > 0`; assert the sandbox has no `NVIDIA_API_KEY` value other than the provider placeholder.
- [ ] **Step 2:** Run it before the image change. Expected: FAIL (runner module missing in the image).
- [ ] **Step 3:** Update the image and README; rebuild `cifixer-agent:dev`.
- [ ] **Step 4:** Same test. Expected: PASS. Save the OpenShell log lines showing the `ALLOWED` NIM, executor and Postgres connections to `docs/evidence/m3_sandbox_run.log`.
- [ ] **Step 5:** Commit `M3: agent runner inside the OpenShell sandbox`.

### Task 8: Exit runs on dev.v1, calibration, report (then stop)

**Files:**
- Create: `scripts/m3_calibrate.py`, `evals/m3_calibration.json`, `evals/traces/m3/*.jsonl`
- Modify: `SPEC.md` §10.3 (recalibrated table, dated, with the measured numbers and n), `docs/dev_notes.md`

- [ ] **Step 1: Failing test.** `tests/test_m3_calibrate.py::test_calibration_from_traces` (two fixture traces → per-job rows `{job_id, stop_reason, revisions, llm_calls, tokens_in, tokens_out, wall_s, malformed_tool_calls}` plus means and maxima; refuses a trace whose job is not in dev.v1 or whose `model_id` differs).
- [ ] **Step 2:** Run it. Expected: FAIL (`ImportError`). Implement; run again. Expected: PASS.
- [ ] **Step 3: Prompt tuning on dev.v1 only.** Iterate prompts on dev.v1 jobs in the sandbox; every change is a commit, and its prompt sha256 appears in the traces. No jobs.v1 job id appears in any M3 trace (`m3_calibrate.py` asserts it).
- [ ] **Step 4: Exit runs in the sandbox.** FULL on the first 5 jobs of dev.v1's `evaluation_order`. Exit holds when all 5 end with a stop reason (not `run_end.error`) and at least one run has `revisions >= 1`; if none revised, run the next dev.v1 jobs in order (up to all 10) until one does. Then `python scripts/m3_calibrate.py evals/traces/m3 > evals/m3_calibration.json`.
- [ ] **Step 5: Recalibrate SPEC §10.3** from `evals/m3_calibration.json` (calls/job, tokens/job, wall/job for FULL; A1/A2/B0 rows scaled with the stated assumption; total runtime and request budget for 40 × 3), dated, with n and the model id.
- [ ] **Step 6: Verification.** `pytest -q` (green), `ruff check`, `ruff format --check`, the live sandbox test. dev_notes: built, failures with error text, prompts, AI-generated modules, Skills row M3.
- [ ] **Step 7:** Commit and push `M3: exit runs on dev.v1, calibration, SPEC §10.3`. Report to the author (built, commands, real output, evidence paths, per-job table, every ruling, open items) and stop before M4.
