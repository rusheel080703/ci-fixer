# M4 Approval + PR Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (CLAUDE.md §0.1: work stays in one session; no subagents in M4). Steps use checkbox (`- [ ]`) syntax for tracking. TDD for every step that adds behavior.

**Goal:** A run that reaches `request_approval` pauses durably, a human approves or rejects it on Telegram or a 127.0.0.1 web form, and only after approval does the executor push `bot/<run_id>` to a protected Gitea repo and open a PR. The approval wait survives deleting and recreating the sandbox and restarting the executor.

**Architecture:**
- The executor owns the approval record. At `approval_request` it reads the session's accepted cumulative diff itself, checks the agent's `patch_sha256` against it, and stores the diff, its hash, its own verify result and its own injection flags in `data/host.sqlite`. Everything after that comes from that row: the approval page, the Telegram summary, the token check and the PR branch. None of it comes from the agent or from exec output.
- The approval service (:8701, host only) signs tokens and serves the web form. It also polls Telegram with `getUpdates`.
- The runner resumes from the Postgres checkpoint. It learns the decision by long-polling the executor (:8700). G1 is unchanged: the sandbox reaches only 5432 and 8700.
- Traces are written to Postgres as well as the local file, so a deleted sandbox loses nothing.

**Tech Stack:**
- Python 3.12, LangGraph 1.2.25 (`interrupt`, `Command(resume=...)`), PostgresSaver, psycopg 3.
- FastAPI and uvicorn (executor and approval service), SQLite (host DB).
- httpx (Telegram Bot API and Gitea API; tests use `httpx.MockTransport`).
- Gitea in docker-compose, git CLI (argv lists only), OpenShell in WSL Ubuntu-24.04.

**Review (2026-12-05):** approved with two changes, applied below: (1) the PR branch is built on the job image's baseline commit (recorded at seeding), never `job.buggy_commit`; (2) one Gitea repo per job, `cifixer/<project>-<bug>`.

**Spec:** `SPEC.md` (§3, §5.3, §6.2 G1/G4/G5/G8, §7.2–§7.4, §12 M4 row). Author requirements 1–12 from the "M3b accepted" message (2026-12-05) are binding and are cited below as R1–R12.

## Global Constraints

- Approval is human-only. No LLM, script or harness may approve (CLAUDE.md §1.5). Tests call the approval service's decision function directly. No exit-test script presses the button: the durability script waits for a real Telegram press.
- Eval mode never opens PRs and never auto-approves. Metrics stop at the approval point (SPEC §5.3). M4 adds `approval_mode: "eval" | "live"`. The default is `eval`, and `live` is accepted for dev.v1 jobs only (R12). No agent run touches jobs.v1.
- G5 token format: `base64url(json({run_id, patch_sha256, exp})) + "." + hex(HMAC_SHA256(key, payload))`, expiry 24 h. The existing `security/tokens.py` is unchanged.
- `GUARDRAIL_MODE=audit` never relaxes G1, G4, G5, G8 or G9.
- G1: the sandbox reaches only `host.openshell.internal:5432` and `:8700`. The approval service (:8701) and Gitea (:3000) are never in `deploy/openshell/policy.yaml`.
- Secrets live only in gitignored env files and are never printed or logged.
  - `GITEA_BOT_TOKEN`: executor only.
  - `TELEGRAM_BOT_TOKEN` and `TELEGRAM_APPROVER_CHAT_ID`: approval service only, in `.env.approval`.
  - `GITEA_ADMIN_TOKEN`: setup script only.
  - The sandbox's one secret is still `CHECKPOINT_DB_URL`.
- Never use `shell=True`. Git and docker calls are argv lists. The Gitea token goes to git through `GIT_CONFIG_COUNT/KEY_0/VALUE_0` (`http.extraHeader`), never in argv or a URL.
- `audit_events` stays append-only. `approvals` rows may be updated: approvals are state, and their history is in `audit_events`. The new Postgres `trace_events` table is insert-only, with no UPDATE or DELETE in code; a source check is added to the G9 test.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. `ruff check`, `ruff format --check` and `pytest -q` must pass before the report. Stop at the M4 exit report.
- Demo and durability runs use `bugsinpy:thefuck-10` (fixed by M3b in rounds 1 and 2). `bugsinpy:tornado-11` is the fallback.

## Design decisions (for the author's review)

D1. **The trace mirror writes to Postgres first, then the file (R1).**
- Table: `trace_events(run_id TEXT, seq INTEGER, type TEXT, ts TIMESTAMPTZ, event JSONB, PRIMARY KEY (run_id, seq))`, in the checkpoints database, written by the `cifixer_agent` role.
- `TraceWriter.emit` inserts the row, then appends the line. A Postgres error raises, so the run fails loudly and the event is not written to the file.
- On resume, the writer starts at `max(seq)+1` for the run. Before appending, the runner rebuilds the local file from Postgres (`export_trace`), so the new sandbox's local file is also complete.

D2. **Trace segments for resumed runs.**
- The paused run still ends with `transition → INTERRUPT` and `run_end`, exactly as in M3. M5 eval traces stop there.
- A resume writes a new `run_resume` event (decision status, decided_via, waited_s), the resumed nodes, and a second `run_end`.
- Rule (checked by `check_trace_complete`):
  - exactly one `run_start`;
  - `count(run_end) == count(run_resume) + 1`;
  - seq is contiguous from 1;
  - the last event is a `run_end`.
- `summarize` takes the last `run_end`. M3 traces still pass, because they have zero resumes and one end.

D3. **Two approval nodes.**
- `submit_approval` runs once. In live mode it calls `POST /runs/{run_id}/approval_request` and stores `approval_requested_at`. In eval mode it only stores the time.
- `request_approval` only calls `interrupt()`.
- LangGraph re-runs the interrupted node from its first line on resume, so nothing with side effects may come before `interrupt()`.
- The duplicate transition on resume (M3 deferred minor 3) is removed: `Deps.skip_transition_once = "request_approval"` makes `guarded` skip that one emit.

D4. **Warnings live in state (R2).**
- `RunState.warnings: Annotated[list[str], merge_warnings]` (sorted set union).
- Every node that calls `executor.exec` (reproduce, localize and patch through the tool loop, and the patch context reads) returns the flags it saw.
- The interrupt payload reads `state["warnings"]`. Reading flags from the trace file is removed.

D5. **The approval wait does not count against the 45-minute wall cap.**
- `Budget` gains `paused_s` (in state, default 0), and `elapsed_s()` is `clock() - started_at - paused_s`.
- After `interrupt()` returns, `request_approval` adds `clock() - approval_requested_at` to `paused_s`. Without this, every resumed run would stop with `budget`.

D6. **A reject means a fresh workspace.**
- After a reject with `revisions < max_revisions`, the graph goes `reopen_session → revise → patch`. `reopen_session` opens a new executor session, because the old one was deleted at the interrupt.
- The rejected patch is not reapplied. `revise` gets `last_trigger="rejected"` and evidence `{note, rejected_patch_sha256}`. `patch_sha256` and `verification` are cleared.
- At the cap, the run goes `give_up` with `stop_reason="rejected"`.
- R8 says the reject counts as a revision. `revise` increments `revisions` as it does today.

D7. **The approval row's history.**
- A rejected run that comes back with a new patch replaces its pending request on the same `run_id` row. Status, hash and diff are overwritten, and every request and decision is in `audit_events`.
- A request whose hash differs from a `pending` or `approve` row gets 409. A repeat request with the same hash while pending is accepted as a no-op.

D8. **Executor-side verification gate.**
- `approval_request` refuses with 409 `not_verified` unless the session's last `/verify` ran on the current accepted diff and passed. `verification_passed` uses the same rule as the agent's `verify_ok`, and a test checks that both agree.
- The stored `verification` is the executor's own result, never the agent's.

D9. **`open_pr` is keyed by run, not by session (R5).**
- The endpoint is `POST /runs/{run_id}/open_pr` `{token, title, body}`, and the session route is removed.
- Steps:
  1. the row status must be `approve`;
  2. `sha256(row.diff) == row.patch_sha256`;
  3. `verify_token(key, token, run_id, row.patch_sha256)`;
  4. G8 `scan_pr(title, body, row.diff)`;
  5. a fresh clone of `cifixer/<project>-<bug>` (one repo per job; review change 2) at the job's recorded baseline sha from `gitea_repos` (the image's HEAD, the "buggy version baseline" commit every stored diff is relative to; never `job.buggy_commit`; review change 1); `git apply --check`, then apply; commit as `cifixer-bot`, with author and committer dates set to the row's `decided_at`, so a retry produces the same commit sha;
  6. push `HEAD:refs/heads/bot/<run_id>`;
  7. the Gitea API opens the PR (base `main`);
  8. `pr_url` is stored in `approvals` and `runs`.
- A second call returns the stored `pr_url` without pushing again.
- PR title and body are built by code in the `open_pr` node from state (job id, failing test, run id, hash, verification), not by the LLM.

D10. **Telegram (R6).**
- Message: job, run id, files touched, a diff excerpt of at most 3,000 chars from the stored row, verification line, warnings, and the link `http://127.0.0.1:8701/approvals/<run_id>`. The link opens only on the host.
- Buttons: Approve and Reject, with callback data `"{a|r}:{run_id}:{mac12}"`. `mac12` is the first 12 hex characters of `HMAC_SHA256(APPROVAL_HMAC_KEY, "tg:{a|r}:{run_id}")`. This is at most 60 bytes for the longest dev.v1 run id (Telegram's limit is 64), and a test checks it.
- A Telegram reject carries `note=null`. A reject with a note uses the web form.
- The token comes from `.env.approval` (gitignored; `.env.approval.example` is committed). Only `cifixer/approval/` reads `TELEGRAM_*`, and a static test checks this.

D11. **Web form CSRF.**
- The form binds to 127.0.0.1, but a page on another site could still POST to `localhost:8701` from the approver's browser.
- POST requires a `form_token` equal to `HMAC_SHA256(key, "form:{run_id}:{patch_sha256}")`, embedded in the GET page.
- A POST with an `Origin` header other than `http://127.0.0.1:8701` or `http://localhost:8701` is refused with 403.

D12. **G4 on Gitea.**
- Gitea is pinned to `gitea/gitea:1.23` (the exact patch tag is pinned at Task 6 Step 1).
- Gitea tokens cannot be limited to one org. The org scope comes from membership: the bot belongs to team `bots` (write) in org `cifixer` only, owns no repos, and its token has scopes `write:repository,read:organization`.
- Protection on `main`: push allowlist `[admin]`, merge allowlist `[admin]`, 1 required approval.
- "bot pushes `bot/*` only": a rule matching every branch except `bot/*` comes first, with priority, if this Gitea version applies rule priority. Task 6 Step 1 probes that.
- If the probe fails, the fallback is protection on `main` only, the executor pushing only `refs/heads/bot/<run_id>`, and the limitation written in SPEC G4. The probe result decides, and it is recorded as a ruling.

## Review Focus

1. **A double press or a race between the two surfaces.**
   - Expected: the first decision wins, and the second gets "already decided" with no second token.
   - Test: `test_decide_twice_first_wins` (Task 4) and `test_telegram_second_press_already_decided` (Task 5).
2. **Approval wait longer than the wall cap.**
   - Expected: the resumed run is not stopped with `budget` because of time spent waiting.
   - Test: `test_resume_after_long_wait_not_budget` (Task 8).
3. **The executor crashes between the push and the PR creation, and `open_pr` is retried.**
   - Expected: the same commit sha is pushed again (no-op), the PR is created, and there is no duplicate branch or second PR.
   - Test: `test_open_pr_retry_after_push_is_idempotent` (Task 7).
4. **A cross-site POST from the approver's browser.**
   - Expected: 403, and the run stays pending.
   - Test: `test_form_post_without_form_token_403` and `test_form_post_foreign_origin_403` (Task 4).
5. **A Telegram update replayed after a restart** (getUpdates offset lost).
   - Expected: an old callback for an already-decided run changes nothing, and the offset is persisted.
   - Test: `test_offset_persisted_and_replay_ignored` (Task 5).

---

### Task 1: Trace mirror in Postgres (R1)

**Files:**
- Create: `src/cifixer/store/trace_store.py`
- Create: `scripts/export_trace.py`
- Modify: `src/cifixer/agent/trace.py` (`TraceWriter(sink=None, start_seq=0)`, `check_trace_complete`, `summarize` takes the last run_end)
- Modify: `src/cifixer/schemas.py` (`RunResume` event)
- Test: `tests/test_trace_store.py` (Postgres; skips without the compose DB, like `test_agent_checkpointer.py`)
- Test: `tests/test_agent_trace.py`

**Interfaces:**
- Produces:
  - `PgTraceSink(url: str)`, a context manager, with:
    - `.setup() -> None` (CREATE TABLE IF NOT EXISTS)
    - `.insert(run_id: str, seq: int, type: str, ts: datetime, event_json: str) -> None`
    - `.max_seq(run_id: str) -> int` (0 if none)
    - `.events(run_id: str) -> list[str]` (JSON lines, ordered by seq)
  - `TraceWriter(path, run_id, model_id, clock=..., sink: PgTraceSink | None = None, start_seq: int = 0)`
  - `export_trace(sink, run_id, out: Path) -> int` (lines written)
  - `check_trace_complete(events) -> list[str]` (problems; empty means complete)
  - `RunResume(type="run_resume", decision: Literal["approve","reject"], decided_via: str | None, waited_s: float)`

- [ ] **Step 1: Write the failing tests.**
  - `test_emit_writes_postgres_then_file`: both hold the same JSON, and seq is 1..3.
  - `test_postgres_error_writes_nothing_to_file`: a sink whose insert raises; `emit` raises, and the file is unchanged.
  - `test_duplicate_seq_rejected` (PK).
  - `test_resume_continues_seq`: writer A emits 3 events; writer B is built with `start_seq=sink.max_seq(run)` and emits seq 4.
  - `test_export_rebuilds_jsonl`: the export equals the original file byte for byte.
  - `test_trace_store_has_no_update_or_delete`: a source check over `store/trace_store.py`, added next to the G9 one.
  - `test_check_trace_complete`:
    - an M3 trace passes;
    - a trace with a gap in seq fails;
    - two `run_end` events and no `run_resume` fails;
    - `run_start, …, run_end, run_resume, …, run_end` passes.
  - `test_summarize_uses_last_run_end`.
- [ ] **Step 2: Run** `pytest tests/test_trace_store.py tests/test_agent_trace.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement.**
  - The sink uses one psycopg connection with autocommit, created from the checkpoint URL. Use `checkpoint_url(settings)` from the runner (move it to `store/checkpointer.py` so the scripts can import it).
  - `TraceWriter.emit` calls `sink.insert` before the file append, inside the existing lock.
- [ ] **Step 4: Implement `scripts/export_trace.py --run-id R --out PATH`.** It refuses to overwrite an existing file unless `--force` is given.
- [ ] **Step 5: Run the tests.** Expected: PASS. Then run the full suite. Expected: green, and the M3 and M3b calibration tests are unchanged.
- [ ] **Step 6: Commit** "M4 T1: trace events mirrored to Postgres, export script, resume seq".

### Task 2: Warnings in checkpointed state (R2) and the paused wall clock (D5)

**Files:**
- Modify: `src/cifixer/agent/state.py` (`warnings` field with reducer `merge_warnings`; `approval_requested_at: float | None`; `approval_mode`)
- Modify: `src/cifixer/agent/tools.py` (`ToolLoopResult.flags: set[str]`)
- Modify: `nodes/reproduce.py`, `nodes/localize.py`, `nodes/patch.py`, `agent/patch_context.py` (`load_code_context` returns `(text, flags)`)
- Modify: `nodes/request_approval.py` (payload reads `state["warnings"]`; the trace read is removed)
- Modify: `agent/budgets.py` (`paused_s`, `pause(seconds: float) -> None`)
- Test: `tests/test_agent_nodes.py`, `tests/test_g7_budgets.py`, `tests/test_agent_graph.py`

**Interfaces:**
- Produces:
  - `merge_warnings(a: list[str], b: list[str]) -> list[str]`
  - `RunState.warnings`
  - `RunState.approval_mode: Literal["eval","live"]`
  - `RunState.approval_requested_at`
  - `Budget.paused_s`
  - `Budget.pause()`

- [ ] **Step 1: Write the failing tests.**
  - `test_exec_flags_reach_state_warnings`: FakeExecutor returns `flags=["ignore_previous"]` on one localize exec. After the graph pauses, `snap.values["warnings"] == ["ignore_previous"]`.
  - `test_payload_warnings_from_state_not_trace`: delete the trace file before resume; the payload still holds the warning.
  - `test_merge_warnings_sorted_union`.
  - `test_budget_pause_excluded_from_elapsed`.
  - `test_paused_s_round_trips_state` (an old state without the key loads with 0).
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Nodes return `{"warnings": sorted(new_flags)}`, and the reducer merges.
- [ ] **Step 4: Run** `pytest -q`. Expected: green.
- [ ] **Step 5: Commit** "M4 T2: interrupt warnings from checkpointed state; approval wait paused in the wall budget".

### Task 3: Host DB approvals record and executor `approval_request` / `decision` (R4)

**Files:**
- Modify: `src/cifixer/store/db.py` (approvals columns and migration; `ApprovalRow`; methods)
- Modify: `src/cifixer/executor/shell.py` (`last_verify: tuple[str, VerifyResult] | None`)
- Modify: `src/cifixer/executor/verify.py` (`verification_passed(res) -> bool`; `verify()` records `session.last_verify`)
- Modify: `src/cifixer/executor/app.py`, `src/cifixer/schemas.py`
- Test: `tests/test_approval_store.py`, `tests/test_executor_api.py`

**Interfaces:**
- Produces:
  - approvals columns added with `ALTER TABLE ... ADD COLUMN` when missing (existing host.sqlite files keep working): `job_id, diff, summary, verification_json, warnings_json, notified_at, telegram_message_id, pr_url`.
  - `ApprovalRow` (dataclass: all columns, with `verification: dict` and `warnings: list[str]` decoded).
  - `HostDB.record_approval_request(run_id, job_id, patch_sha256, diff, verification: dict, warnings: list[str], summary: str) -> Literal["created","replaced","exists"]`. It raises `ApprovalConflict(reason)` for D7's 409 cases.
  - `HostDB.get_approval(run_id) -> ApprovalRow | None`
  - `HostDB.decide(run_id, decision: Literal["approve","reject"], note: str | None, token: str | None, via: Literal["web","telegram"]) -> bool` (False when not pending; `UPDATE ... WHERE status='pending'`)
  - `HostDB.mark_notified(run_id, message_id: int) -> None`
  - `HostDB.pending_unnotified() -> list[ApprovalRow]`
  - `HostDB.set_pr_url(run_id, url) -> None`
  - schemas:
    - `ApprovalRequestBody(session_id: str, patch_sha256: str /^[0-9a-f]{64}$/, summary: str max 2000)`
    - `DecisionResponse(status: Literal["pending","approve","reject"], note: str | None, token: str | None)`
  - `POST /runs/{run_id}/approval_request` → `{ok}`, or:
    - 404 if the session is unknown or belongs to another run;
    - 409 `{reason}` for `patch_mismatch`, `not_verified` or `conflict`;
    - 403 `live_mode_dev_only` for a job not in dev.v1.
  - `GET /runs/{run_id}/decision?wait_s=30` (wait_s 0..30) → `DecisionResponse`. It re-reads the row every 1 s, and returns 404 if there is no row.
  - `verification_passed(res: VerifyResult) -> bool`

- [ ] **Step 1: Write the failing tests.**
  - `test_approval_request_stores_executor_diff`: the session's `expected_diff` is D. The body's `summary` contains a different diff string. The stored `diff == D`, and `patch_sha256 == sha256(D)`.
  - `test_approval_request_hash_mismatch_409`.
  - `test_approval_request_unverified_409`.
  - `test_approval_request_verify_on_older_diff_409`: verify ran, then another patch was accepted.
  - `test_approval_request_wrong_run_404`.
  - `test_approval_request_jobs_v1_403`.
  - `test_repeat_request_same_hash_exists`.
  - `test_request_after_reject_replaces`.
  - `test_warnings_from_audit_injection_flags`: two `injection_flag` audit rows for the run mean the stored warnings are their sorted union.
  - `test_decision_long_poll_returns_on_decide`: a decide in another thread after 1.5 s; the poll returns `approve` within 3 s.
  - `test_decision_pending_after_wait`.
  - `test_migration_adds_columns_to_m2_db`: a DB file created with the M2 schema opens, and the new methods work.
  - `test_verification_passed_matches_verify_ok`: the same fixtures run through both functions.
  - `test_audit_append_only_source_check` still passes. No UPDATE on `audit_events` is added.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Under `session.lock`, the endpoint reads `session.expected_diff` (never workspace or exec output) and checks the hash and `last_verify`.
  - It collects warnings from `db.audit_events(run_id, kind="injection_flag")`, records the row, and audits `approval_requested` `{patch_sha256, result}`.
- [ ] **Step 4: Run** `pytest -q`. Expected: green.
- [ ] **Step 5: Commit** "M4 T3: executor approval_request (stored executor diff) and decision long-poll".

### Task 4: Approval service: decisions, tokens, web form (R7)

**Files:**
- Create: `src/cifixer/approval/service.py` (FastAPI app factory, `decide()`, `main()` binding 127.0.0.1:8701)
- Create: `src/cifixer/approval/config.py` (`ApprovalSettings`, `load_approval_settings()`, which reads `.env.approval` plus `APPROVAL_HMAC_KEY` and `HOST_DB_PATH` from `.env`)
- Create: `src/cifixer/approval/templates/approval.html` (stdlib `string.Template`; every inserted value goes through `html.escape`)
- Create: `.env.approval.example`
- Modify: `.gitignore` (`.env.approval`)
- Test: `tests/test_approval_service.py`

**Interfaces:**
- Consumes: `HostDB.get_approval`, `HostDB.decide`, `HostDB.audit_events` (Task 3); `sign_token` (G5).
- Produces:
  - `decide(db, key: bytes, run_id: str, decision: Literal["approve","reject"], note: str | None, via: Literal["web","telegram"]) -> Literal["decided","already_decided","unknown"]`. On approve it signs the token for the row's stored `patch_sha256`. It audits `approval_decided {decision, via, patch_sha256}` (never the token).
  - `form_token(key, run_id, patch_sha256) -> str`
  - `create_app(settings: ApprovalSettings, db: HostDB) -> FastAPI` with these routes:
    - `GET /approvals/{run_id}`: HTML showing the stored diff, verification, warnings, the summary labeled "agent summary (untrusted)", and the command stream.
    - `POST /approvals/{run_id}`: form fields `decision`, `note` (≤2000), `form_token`.
    - `GET /approvals/{run_id}/events?after=<id>`: JSON audit events for the run, ordered by id. The page polls it every 3 s.
  - The command stream shows the audit kinds the executor already writes: `session_created`, `command_run`, `command_refused`, `command_refused_audit`, `injection_flag`, `git_tampered`, `patch_applied`, `patch_rejected`, `patch_failed_to_apply`, `patch_violation_audit`, `verify_run`, `session_deleted`, plus the M4 kinds `approval_requested`, `approval_decided`, `telegram_refused` and `pr_opened`. Kinds are read from `audit_events`, never from the trace.

- [ ] **Step 1: Write the failing tests.**
  - `test_page_shows_stored_diff_escaped`: a diff containing `<script>` is rendered escaped.
  - `test_page_shows_verification_and_warnings`.
  - `test_events_endpoint_after_id`.
  - `test_approve_signs_token_for_stored_hash`: `verify_token` passes for the row's hash.
  - `test_reject_note_stored_no_token`.
  - `test_decide_twice_first_wins` (Review Focus 1).
  - `test_form_post_without_form_token_403` and `test_form_post_foreign_origin_403` (Review Focus 4).
  - `test_unknown_run_404`.
  - `test_service_binds_loopback`: `main()` passes `host="127.0.0.1"` to uvicorn (monkeypatched).
  - `test_no_llm_import_in_approval`: a source check; `cifixer.approval` imports neither `cifixer.agent` nor `openai`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q`. Expected: green.
- [ ] **Step 5: Commit** "M4 T4: approval service with token signing and 127.0.0.1 web form".

### Task 5: Telegram bot: notify and `getUpdates` polling (R6)

**Files:**
- Create: `src/cifixer/approval/telegram.py`
- Modify: `src/cifixer/approval/service.py` (`main()` starts the notifier/poller thread when `TELEGRAM_BOT_TOKEN` is set)
- Modify: `src/cifixer/store/db.py` (a `kv(key TEXT PRIMARY KEY, value TEXT)` table for the persisted `telegram_offset`)
- Test: `tests/test_telegram.py` (`httpx.MockTransport`; no network)

**Interfaces:**
- Consumes: `decide()` (Task 4); `HostDB.pending_unnotified`, `HostDB.mark_notified` (Task 3).
- Produces:
  - `callback_data(key, action: Literal["a","r"], run_id) -> str`
  - `parse_callback(key, data) -> tuple[Literal["approve","reject"], str] | None` (None for a bad format or a bad MAC; uses `hmac.compare_digest`)
  - `TelegramBot(token, approver_chat_id: int, key, db, client: httpx.Client)` with:
    - `.notify_pending() -> int` (messages sent)
    - `.poll_once(timeout_s: int = 25) -> int` (updates handled)
  - `summary_text(row: ApprovalRow) -> str` (≤4096 chars; diff excerpt ≤3000 from `row.diff`)
  - CLI `python -m cifixer.approval.telegram --whoami`: one `getUpdates` call, prints only sender chat ids and first names (manual step 3).

- [ ] **Step 1: Write the failing tests.**
  - `test_callback_data_fits_64_bytes_for_all_dev_runs`: for every dev.v1 job, build the live run id format `m4-<bug>-FULL-20261205T101010Z-abcdef` (Task 8's `new_run_id(job_id, condition, live=True)` must produce this format; Task 8's `test_live_run_id_format` pins it).
  - `test_wrong_chat_id_ignored`: a callback from chat 999 changes nothing, the row stays pending, and the audit holds `telegram_refused {reason: "chat"}`.
  - `test_forged_callback_data_refused`: a valid format with a bad MAC; and a MAC copied from run A onto run B. Both are refused with audit reason `mac`.
  - `test_valid_approve_press_decides_and_answers`: `answerCallbackQuery` is called and the message is edited to "Approved".
  - `test_telegram_second_press_already_decided`.
  - `test_reject_press_note_null`.
  - `test_notify_uses_stored_diff`: the row's diff excerpt is in the `sendMessage` text, and the message id is stored.
  - `test_offset_persisted_and_replay_ignored` (Review Focus 5).
  - `test_bot_token_only_read_in_approval_package`: a source check; `TELEGRAM_` appears only under `src/cifixer/approval/`, `.env.approval.example` and docs.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Long polling uses `getUpdates?offset&timeout=25&allowed_updates=["callback_query"]`.
  - Chat check: `update.callback_query.message.chat.id == approver_chat_id` and `from.id == approver_chat_id`. For a private chat with the approver, these are equal.
  - An HTTP error from Telegram is logged (without the token: httpx URLs contain it, so log only the method name and status) and retried on the next loop. It is never swallowed silently.
- [ ] **Step 4: Run** `pytest -q`. Expected: green.
- [ ] **Step 5: Commit** "M4 T5: Telegram approvals with chat allowlist and HMAC callback data".

### Task 6: Gitea + G4 (R10)

**Files:**
- Modify: `docker-compose.yml` (service `gitea`, image pinned, `127.0.0.1:3000:3000`, named volume `gitea-data`, `GITEA__security__INSTALL_LOCK=false` for the first-run screen)
- Create: `deploy/gitea/setup_gitea.py`
- Create: `deploy/gitea/README.md` (short; the manual steps are in this plan's last section and are moved to README §9 at M7)
- Modify: `src/cifixer/config.py` (`gitea_url`, `gitea_bot_token` (repr=False), `gitea_org="cifixer"`)
- Modify: `.env.example` (`GITEA_ADMIN_TOKEN`, `GITEA_ORG`; `TELEGRAM_*` lines move to `.env.approval.example`)
- Test: `tests/test_g4_gitea_setup.py`: unit tests with `MockTransport`, plus live tests marked `@pytest.mark.gitea` that skip unless `CIFIXER_GITEA=1`.

**Interfaces:**
- Produces:
  - `setup_gitea(admin: GiteaAdmin, org: str, bot_user: str = "cifixer-bot") -> SetupReport`. It is idempotent: it creates or confirms the org, the team `bots` (write on all org repos), and the bot user (random password, never printed). It writes the bot token into `.env` as `GITEA_BOT_TOKEN` (replacing the line; the value is never printed) and applies the protection rules from D12.
  - `seed_repo(admin, org, job: Job) -> str`:
    1. `docker create` the job image;
    2. `docker cp <c>:/work/repo` into a temp dir;
    3. check that `git diff HEAD` is empty (the image's HEAD is the single "buggy version baseline" commit: buggy code plus the fixed commit's test files; it is not `job.buggy_commit`);
    4. create repo `<org>/<project>-<bug>` (e.g. `cifixer/thefuck-10`; one repo per job, since jobs of one project have different baselines) and push `HEAD:refs/heads/main` with the admin token (via `GIT_CONFIG_*`);
    5. record `HostDB.record_gitea_repo(job_id, repo, baseline_sha)` (new host DB table `gitea_repos(job_id TEXT PRIMARY KEY, repo TEXT, baseline_sha TEXT, seeded_at TEXT)`; re-seeding the same job with a different baseline raises);
    6. `docker rm` (in `finally`).
    It returns the repo URL.
  - `repo_name(job: Job) -> str` (`thefuck-10` for `bugsinpy:thefuck-10`), `HostDB.gitea_repo(job_id) -> GiteaRepo | None`.
  - CLI: `python deploy/gitea/setup_gitea.py [--seed-job bugsinpy:thefuck-10 ...]`. It prints only names, URLs and booleans.

- [ ] **Step 1: Probe and pin.**
  - Start the compose `gitea` service and pin the newest 1.23.x tag in compose.
  - On a scratch org, check by hand with the API whether:
    - (a) a protection rule `*` (`priority` 1, push allowlist admin) plus a rule `bot/**` (priority 0, bot allowed) lets the bot push `bot/x` and refuses `feature/x`;
    - (b) the bot token gets 403 creating a repo outside the org.
  - Record the result as a ledger `Ruling:`. If (a) fails, use D12's fallback and add the limitation to SPEC G4.
- [ ] **Step 2: Write the failing unit tests.**
  - `test_setup_creates_protection_payload`: the `main` rule has `enable_push_whitelist: true`, `push_whitelist_usernames: [admin]`, `enable_merge_whitelist: true` and `merge_whitelist_usernames: [admin]`, and the bot is in neither list.
  - `test_setup_idempotent`: the second run sends no create calls.
  - `test_bot_token_not_printed` (capsys).
  - `test_token_never_in_argv`: the git calls recorded by a fake runner contain no token, and the env holds `GIT_CONFIG_VALUE_0`.
  - Live tests:
    - `test_live_bot_push_to_main_refused`: the bot clones `cifixer/thefuck-10`, commits, and `git push origin HEAD:main` exits non-zero with Gitea's protected-branch message.
    - `test_live_bot_push_bot_branch_allowed`.
    - `test_live_bot_cannot_merge`: the bot merging a PR gets 403 or 405.
    - `test_live_bot_push_other_branch_refused`: only if the probe passed.
- [ ] **Step 3: Run the unit tests.** Expected: FAIL.
- [ ] **Step 4: Implement** `setup_gitea.py` (httpx Gitea API v1; git and docker through `subprocess.run([...])` argv lists).
- [ ] **Step 5: Run the unit tests and** `CIFIXER_GITEA=1 pytest tests/test_g4_gitea_setup.py -q` after the manual first-run steps. Expected: all pass. Save the push-refusal output excerpt to `docs/evidence/m4_g4_gitea.log`.
- [ ] **Step 6: Commit** "M4 T6: Gitea in compose, setup_gitea (org, bot, branch protection) and G4 tests".

### Task 7: PR tool: `open_pr` from the stored diff, no live session (R5)

**Files:**
- Modify: `src/cifixer/executor/pr_tool.py` (`open_pr`; `authorize_pr` is kept and now takes the stored row)
- Create: `src/cifixer/executor/gitea.py` (`GiteaClient`)
- Modify: `src/cifixer/executor/app.py` (`POST /runs/{run_id}/open_pr`; the session route is not added)
- Modify: `src/cifixer/schemas.py` (`OpenPRRequest(token, title ≤200, body ≤8000)`, `OpenPRResponse(pr_url)`)
- Test: `tests/test_pr_tool.py`. It uses a local bare repo as the Gitea git remote (`file://` URL injected through `GiteaClient.clone_url`) and a `MockTransport` for the PR API. It needs no Docker and no network.

**Interfaces:**
- Consumes: `HostDB.get_approval`, `HostDB.set_pr_url` (Task 3); `verify_token`, `scan_pr`.
- Produces:
  - `GiteaClient(base_url, org, token, client: httpx.Client)` with:
    - `.clone_url(job: Job) -> str`
    - `.find_pull(job: Job, head) -> str | None`
    - `.create_pull(job: Job, head, base, title, body) -> str` (html_url)
    (all map the job to `<org>/<project>-<bug>` with `repo_name`)
  - `open_pr(db, key, gitea: GiteaClient, jobs: Mapping[str, Job], run_id, token, title, body, url_allowlist, git: GitRunner = run_git) -> str`. It raises `PRRefused(reason)`, with reason one of `not_approved`, `repo_not_seeded`, `diff_hash_mismatch`, `token:<reason>`, `secret_scan` or `apply_failed`.
  - The route maps `PRRefused` → 403 `{reason}`. An unknown run gives 404.

- [ ] **Step 1: Write the failing tests.**
  - `test_open_pr_pending_refused_not_approved` (exit test b, unit level).
  - `test_open_pr_rejected_refused`.
  - `test_open_pr_pushes_bot_branch_from_stored_diff`:
    - the bare repo gains `refs/heads/bot/<run_id>`;
    - its tree equals the recorded baseline sha with the stored diff applied;
    - the parent is the recorded baseline sha (and differs from `job.buggy_commit` in the fixture);
    - the author is `cifixer-bot`.
  - `test_open_pr_works_after_executor_restart`: request and approve against app instance 1 over a temp DB file; build app instance 2 on the same file, with no sessions; `POST /runs/{id}/open_pr` gives 200 and a `pr_url`.
  - Tamper tests (exit test c):
    - `test_tampered_stored_hash_403`: approve, then UPDATE the approvals hash; the result is 403 `token:patch_mismatch`.
    - `test_tampered_stored_diff_403`: UPDATE the diff; the result is 403 `diff_hash_mismatch`.
    - `test_token_for_other_hash_403`.
    - `test_token_for_other_run_403`.
    - `test_expired_token_403`.
    - Each refusal is audited, and the bare repo has no `bot/` ref afterwards.
  - `test_secret_in_body_403_no_push` (G8).
  - `test_open_pr_retry_after_push_is_idempotent` (Review Focus 3): the first call has the PR API fail after the push; on retry the pushed sha is identical and exactly one PR is created.
  - `test_second_call_returns_stored_url_no_push`.
  - `test_open_pr_never_uses_session_or_exec`: the manager fake raises on any access.
  - `test_open_pr_unseeded_job_refused`: no `gitea_repos` row means 403 `repo_not_seeded`, no push.
  - `test_real_apply_edit_diff_applies_to_seeded_baseline` (review change 1; docker, skips without the thefuck-10 image): open a real executor session on `bugsinpy:thefuck-10`, make one accepted `apply_edit` (a harmless edit to a non-test source line), take `session.expected_diff`; seed a local bare repo from the same image exactly as `seed_repo` does; `git apply --check` of that diff on a checkout of the recorded baseline sha exits 0.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Use a temp dir under `tempfile.mkdtemp()`, removed in `finally`.
  - Commands, in order:
    1. `git clone --no-checkout <url> repo`
    2. `git -C repo checkout --detach <baseline_sha>` (from `HostDB.gitea_repo(job_id)`)
    3. `git -C repo apply --check -` (stdin = row.diff)
    4. `git -C repo apply -`
    5. `git -C repo add -A`
    6. `git -C repo commit -m <title>`, with `GIT_AUTHOR_*` and `GIT_COMMITTER_*` (name `cifixer-bot`, email `cifixer-bot@localhost`, date `decided_at`) in env
    7. `git -C repo push origin HEAD:refs/heads/bot/<run_id>`
  - Then `find_pull` or `create_pull`, then `set_pr_url` and the `runs.pr_url` update. Audit `pr_opened {pr_url, commit}`.
- [ ] **Step 4: Run** `pytest -q`. Expected: green.
- [ ] **Step 5: Commit** "M4 T7: open_pr from the stored approved diff, restart-safe, tamper tests".

### Task 8: Graph: submit, reject routing, open_pr node; runner resume CLI (R3, R8, R9)

**Files:**
- Create: `src/cifixer/agent/nodes/approval.py` (`submit_approval`, `reopen_session`, `open_pr_node`; `request_approval` moves here from `nodes/request_approval.py`, which is deleted)
- Modify: `src/cifixer/agent/graph.py` (D3, D6 routing; `guarded` honors `deps.skip_transition_once`)
- Modify: `src/cifixer/agent/nodes/revise.py` (trigger `rejected`, evidence `{note, rejected_patch_sha256}`)
- Modify: `src/cifixer/agent/state.py` (`Deps.skip_transition_once: str | None`; `Executor` protocol gains `create_session`, `approval_request`, `decision`, `open_pr`)
- Modify: `src/cifixer/agent/executor_client.py` (the four methods; decision timeout 40 s)
- Modify: `src/cifixer/agent/runner.py` (`--approval eval|live`, live allowed for dev.v1 only; run id prefix `m4-` in live mode; `PgTraceSink` wired; at the end it deletes `values["session_id"]` as well as the first session if they differ)
- Create: `src/cifixer/agent/resume.py` (CLI)
- Modify: `tests/agent_fakes.py` (FakeExecutor approval methods)
- Test: `tests/test_agent_graph.py`, `tests/test_agent_resume.py`, `tests/test_g1_policy.py`

**Interfaces:**
- Consumes: Task 1 (`PgTraceSink`, `TraceWriter(start_seq)`, `export_trace`, `RunResume`); Task 2 (`warnings`, `Budget.pause`); Task 3 endpoints; Task 7 endpoint.
- Produces:
  - Graph: `done → submit_approval → request_approval → {approve: open_pr → END | reject: reopen_session → revise → patch | reject at cap: give_up}`.
  - `after_request_approval(state) -> Literal["open_pr","reopen_session","give_up"]`
  - `resume_run(run_id, *, settings, trace_dir, executor, llm_factory, checkpointer, sink, max_wait_s: float = 86400, poll=...) -> RunSummary`
  - CLI: `python -m cifixer.agent.resume --run-id R [--trace-dir] [--executor-url] [--max-wait-h 24]`
  - Exit codes: 0 when the run ended; 3 with "no pending approval for R" when `snap.next != ("request_approval",)`; 4 when the wait timed out.

- [ ] **Step 1: Write the failing graph tests** (in-memory saver, FakeExecutor).
  - `test_live_submit_calls_approval_request_once`: after the pause and a resume, FakeExecutor saw exactly 1 `approval_request`.
  - `test_eval_mode_never_calls_approval_request_or_open_pr`.
  - `test_resume_approve_opens_pr`: `pr_url` is in state, and `stop_reason == "fixed"`.
  - `test_reject_note_becomes_revision_hint` (R8): resume with `{"decision":"reject","note":"use the helper"}`. Then:
    - `revisions` grows by 1;
    - the revise prompt messages contain "use the helper";
    - a new session was opened;
    - `patch_sha256` was cleared before patch.
  - `test_reject_at_cap_stops_rejected`: `max_revisions` reached means `stop_reason == "rejected"`, with no new session.
  - `test_no_duplicate_transition_on_resume` (R3): the full trace has exactly one transition with `to_node == "request_approval"`.
  - `test_resume_after_long_wait_not_budget` (Review Focus 2): the clock advances 3 h between the pause and the resume, and the run reaches `open_pr`.
- [ ] **Step 2: Write the failing resume tests.**
  - `test_resume_finds_pending_interrupt_in_postgres` (Postgres; skips without the DB): run to the interrupt with TraceWriter A, then drop all Python objects. `resume_run` with fresh objects:
    - rebuilds the local file from Postgres, then appends;
    - the final file equals `export_trace` output;
    - `check_trace_complete` gives `[]`;
    - the trace holds one `run_resume`.
  - `test_resume_long_polls_until_decided`: FakeExecutor returns `pending` twice, then `approve`.
  - `test_resume_without_pending_exit_3`.
  - `test_resume_refuses_eval_mode_run`.
  - `test_runner_live_mode_dev_only`.
  - `test_live_run_id_format`: `new_run_id(job_id, "FULL", live=True)` matches `^m4-<bug>-FULL-\d{8}T\d{6}Z-[0-9a-f]{6}$`.
  - `test_policy_never_allows_approval_or_gitea`: the policy's endpoint ports are exactly `{5432, 8700}`, and no endpoint names port 8701 or 3000 (R9, a static G1 test).
  - `test_sandbox_env_only_checkpoint_url`: `scripts/m4_durability.py` and `scripts/m3b_round.py` pass `--env-from` only for `CHECKPOINT_DB_URL`, and `Dockerfile.agent` copies no `.env*`.
- [ ] **Step 3: Run them.** Expected: FAIL.
- [ ] **Step 4: Implement.**
  - `resume_run`:
    1. get the state;
    2. check that it is pending and in live mode;
    3. export the trace from Postgres to the local file;
    4. `TraceWriter(start_seq=sink.max_seq)`;
    5. long-poll `decision(run_id, wait_s=30)` until it is not pending or `max_wait_s` passes;
    6. emit `run_resume`;
    7. set `deps.skip_transition_once = "request_approval"`;
    8. `graph.invoke(Command(resume=decision), config)`;
    9. write the final transition and `run_end` exactly as `run_job` does (share one helper: `_finish(graph, config, trace, ...)`).
- [ ] **Step 5: Run** `pytest -q`. Expected: green.
- [ ] **Step 6: Commit** "M4 T8: approval nodes, reject-as-revision, runner resume CLI, static G1 check".

### Task 9: Exit tests, evidence, SPEC and docs (R11, R12)

**Files:**
- Create: `scripts/m4_durability.py`
- Create: `docs/evidence/m4_durability.json` and `evals/traces/m4/<run_id>.jsonl` (outputs)
- Modify: `.gitignore` (`!evals/traces/m4/`)
- Modify: `SPEC.md` (see "SPEC changes" below), `docs/dev_notes.md`, `README.md` (§ approval service and Gitea run commands), `deploy/openshell/Dockerfile.agent` (adds nothing; the test from Task 8 pins this)
- Test: `tests/test_m4_durability.py` (unit tests of the script's checks with fakes; the live run is the script itself)

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `scripts/m4_durability.py --job bugsinpy:thefuck-10` prints each step with a UTC timestamp and writes the evidence JSON: `{run_id, job_id, image_sha, sandbox_a, sandbox_b, interrupt_at, sandbox_deleted_at, sandbox_b_ready_at, pr_count_before_approval, decided_via, decided_at, pr_url, pr_head, trace_events, trace_complete, problems}`.

- [ ] **Step 1: Write the failing unit tests** for the script's pure checks.
  - `check_evidence(e) -> list[str]`. It fails unless:
    - `pr_count_before_approval == 0`;
    - `decided_via == "telegram"`;
    - `pr_head == f"bot/{run_id}"`;
    - `trace_complete`;
    - `sandbox_a != sandbox_b`;
    - `sandbox_deleted_at < sandbox_b_ready_at < decided_at`.
- [ ] **Step 2: Run them.** Expected: FAIL. **Step 3:** Implement. **Step 4:** Run them. Expected: PASS.
- [ ] **Step 5: Live durability run** (R11a, exactly as in SPEC §3). The preconditions are compose (`checkpoints-db`, `gitea`), the executor, the approval service with Telegram, `setup_gitea.py --seed-job bugsinpy:thefuck-10`, and the image rebuilt at HEAD. The script:
  1. creates sandbox `m4-a` and runs `python3.12 -m cifixer.agent.runner --job bugsinpy:thefuck-10 --approval live --trace-dir /sandbox/traces`, waiting for run_end with transition → INTERRUPT;
  2. checks that the approvals row is `pending` with the stored hash equal to run_end's `patch_sha256`, and that the Gitea `find_pull(head=bot/<run_id>)` count is 0;
  3. deletes `m4-a` and checks that `openshell sandbox list` no longer shows it;
  4. creates sandbox `m4-b` (a new name) and starts `python3.12 -m cifixer.agent.resume --run-id <run_id>` in it;
  5. prints "Approve run <run_id> on Telegram now" and waits; **the author presses Approve**;
  6. checks that the resume exits 0, that the Gitea PR exists with head `bot/<run_id>`, and that the PR diff equals the stored diff;
  7. exports the trace from Postgres to `evals/traces/m4/<run_id>.jsonl` and runs `check_trace_complete`;
  8. writes the evidence and deletes `m4-b`.
  - If thefuck-10 does not reach the interrupt on this run, it is retried once, then `bugsinpy:tornado-11` is used. Every attempt is logged in dev_notes.
- [ ] **Step 6: Exit test (b).** A PR never appears before approval:
  - unit level: `test_open_pr_pending_refused_not_approved` (Task 7);
  - live: `pr_count_before_approval == 0`;
  - plus `test_eval_mode_never_calls_approval_request_or_open_pr` (Task 8).
- [ ] **Step 7: Exit test (c).** Tampered patch gives 403, at the Task 7 unit level. Live: after the durability run, on a second approved dev run (or the same row, copied to a test run id in a scratch DB copy), change the stored hash and send the real token. The expected response is 403 `token:patch_mismatch`, with the excerpt saved to `docs/evidence/m4_tamper.log`.
- [ ] **Step 8: Update SPEC** as listed below, the dev_notes M4 section (built, failures and fixes, rulings, the skills row) and README. Run `ruff check`, `ruff format --check`, `pytest -q` and `git diff 2985009 -- SPEC.md`. Commit "M4: durability exit evidence, SPEC §3/§5.3/§7.3/§7.4", push, and stop with the M4 report.

---

## Manual steps for Rusheel

Do these before Task 5's live check and Task 6 Step 5. No secret goes in chat or in a commit.

1. **Create the Telegram bot.**
   1. In Telegram, open `@BotFather` and send `/newbot`.
   2. Pick a display name (e.g. "cifixer approvals") and a username ending in `bot`.
   3. BotFather replies with a token like `123456:ABC...`.
2. **Store the token.**
   1. Copy `.env.approval.example` to `.env.approval` in the repo root. It is gitignored; check with `git check-ignore .env.approval`.
   2. Set `TELEGRAM_BOT_TOKEN=<token>`.
   3. Do not put it in `.env`, the sandbox, or any command line.
3. **Get your chat id.**
   1. Send any message (e.g. `/start`) to your new bot from your phone.
   2. On the host, run `python -m cifixer.approval.telegram --whoami`. Task 5 adds this command. It calls `getUpdates` once and prints only the chat ids and first names of recent senders, never the token.
   3. Set `TELEGRAM_APPROVER_CHAT_ID=<your numeric id>` in `.env.approval`. Callbacks from any other chat are refused and audited.
4. **Gitea first-run admin setup.**
   1. `docker compose up -d gitea`, then open `http://127.0.0.1:3000`.
   2. On the install page: database SQLite3, site URL `http://localhost:3000/`, and disable self-registration.
   3. Create the admin account (e.g. `cifixer-admin`) with a password kept in your password manager. It is not stored in the repo.
   4. Log in, then go to Settings → Applications → Generate token. Name it `setup` with all scopes.
   5. Put it in `.env` as `GITEA_ADMIN_TOKEN=...`.
   6. Run `python deploy/gitea/setup_gitea.py --seed-job bugsinpy:thefuck-10 --seed-job bugsinpy:tornado-11`. It creates org `cifixer`, team `bots`, user `cifixer-bot`, the repos `cifixer/thefuck-10` and `cifixer/tornado-11` (one per job, each seeded with that job image's baseline commit) and the branch protection, and writes `GITEA_BOT_TOKEN` into `.env` without printing it.
   7. After setup you may revoke the `setup` token; rerunning the script needs a new one.
5. **Durability run (Task 9 Step 5).**
   1. Keep your phone ready.
   2. When the script prints "Approve run … on Telegram now", press **Approve** on the message for that run id. The page link works only in a browser on this PC.
   3. The demo uses `thefuck-10` (or `tornado-11`); never a jobs.v1 job.

## SPEC changes this plan makes (applied in Task 9; listed here for review)

- **§3 diagram and trust boundaries.**
  - The approval service box gets "reads/writes host DB" (it already points at it).
  - Boundary 1 adds: the sandbox's Postgres role also writes `trace_events` (insert-only in code).
  - Boundary 4 adds: Telegram callbacks are accepted only from `TELEGRAM_APPROVER_CHAT_ID` with an HMAC on the callback data, and the web form needs a form token (D11).
- **§3 run sequence.**
  - Step 6: `submit_approval` calls `POST /runs/{run_id}/approval_request` `{session_id, patch_sha256, summary}`. The executor reads the session's accepted cumulative diff, refuses a hash mismatch (409) or an unverified diff (409), and stores the diff, hash, its own verification and its warnings. Then `interrupt()`. The approval service notifies Telegram from the host DB.
  - Step 8: `python -m cifixer.agent.resume --run-id R` finds the pending interrupt in Postgres (possibly in a new sandbox), long-polls `GET /runs/{run_id}/decision`, and resumes with `Command(resume=decision)`.
  - Step 9: approve leads to `POST /runs/{run_id}/open_pr` `{token, title, body}`. There is no session: the executor checks the token against the stored hash, runs G8 on the stored diff, builds `bot/<run_id>` from a fresh clone of the buggy commit, and opens the PR.
  - New step 10: reject leads to a new session, then `revise` (one revision) with the note as a hint, or `stop_reason="rejected"` at the cap.
  - Persistence adds the `trace_events` table and the export script.
  - The durability test text is unchanged.
- **§5.2** (follows from R8 and D3): the graph line gains `done → submit_approval → request_approval → open_pr | reopen_session → revise | give_up`.
- **§5.3.**
  - Interrupt payload `warnings` comes from checkpointed state (`RunState.warnings`).
  - Approval surfaces: the web form binds 127.0.0.1:8701, shows the stored diff and the command stream from `audit_events`, and needs a form token.
  - Telegram: `getUpdates` polling, approver chat allowlist, `{a|r}:{run_id}:{mac12}` callback data. A Telegram reject has no note.
  - A reject note counts as a revision.
  - `approval_mode` is `eval` (default; no approval request, no PR) or `live` (dev.v1 only in M4).
- **§6.2 G4**: one repo per job, `cifixer/<project>-<bug>`, seeded with the image's baseline commit (recorded in host DB `gitea_repos`); the Gitea version, the membership-based org scope (tokens cannot be org-limited), and the `bot/*` enforcement the Task 6 probe establishes or its stated limitation.
- **§6.2 G5**: the PR tool verifies against the stored approved hash, and also checks `sha256(stored diff) == stored hash`.
- **§7.2**: `warnings`, `approval_mode`, `approval_requested_at`; `budget.paused_s`.
- **§7.3.**
  - `approval_request` body gains `session_id`, with responses 404, 409 `{reason}` and 403 `live_mode_dev_only`.
  - `decision` takes `wait_s` (≤30) and returns 404 for an unknown run.
  - `open_pr` moves from `/sessions/{id}/open_pr` to `/runs/{run_id}/open_pr`, with 403 reasons `not_approved | diff_hash_mismatch | token:<reason> | secret_scan | apply_failed`.
- **§7.4**:
  - `approvals` gains `job_id, diff, summary, verification_json, warnings_json, notified_at, telegram_message_id, pr_url` (added by migration).
  - New table `kv(key PRIMARY KEY, value)` for the Telegram offset.
  - New table `gitea_repos(job_id PRIMARY KEY, repo, baseline_sha, seeded_at)`: the baseline commit each job's Gitea repo was seeded with; `open_pr` checks it out.
  - New Postgres table (checkpoints DB, not host DB) `trace_events(run_id, seq, type, ts, event JSONB, PRIMARY KEY(run_id, seq))`.
- **§8 tree**:
  - add `approval/config.py`, `approval/telegram.py`, `approval/templates/approval.html`, `executor/gitea.py`, `store/trace_store.py`, `agent/resume.py`, `agent/nodes/approval.py`, `deploy/gitea/setup_gitea.py`, `scripts/export_trace.py`, `scripts/m4_durability.py`, `.env.approval.example`;
  - remove `agent/nodes/request_approval.py`.
- **§12 M4 row**: the done note with the evidence paths.
