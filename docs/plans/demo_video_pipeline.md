# Demo video pipeline: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task by task (CLAUDE.md §0.1: work stays in one session). Steps use checkbox (`- [ ]`) syntax.

**Goal:** One command (`scripts/demo/video/run_all.ps1`), started once by the author in his own PowerShell window, records the A4 demo from real windows running real commands. It assembles `data/demo/video/final.mp4` (5-10 min, H.264 + AAC) with AI narration from the author's script.

**Architecture:**
- **Phase scripts:** three thin `.ps1` wrappers call Python phase drivers in a separate venv (`.venv-video`).
- **What a driver does:**
  - Opens real Windows Terminal windows (PowerShell, or WSL through `wsl.exe`) and real Edge windows (Playwright).
  - Records the desktop with ffmpeg gdigrab.
  - Watches each command's tee'd log for the runbook's expected lines and writes marks with timestamps.
  - Reads `MAIN\data\host.sqlite` read-only for approval state.
- **After the phases:** `tts.py` makes narration audio with word timings. `assemble.py` aligns the narration to the marks, speeds up waits, adds highlights and captions, and concatenates the sections.

**Tech stack:**
- Python 3.12 in `.venv-video`: playwright (msedge channel), edge-tts, PyMuPDF, Pygments, rapidfuzz.
- ffmpeg/ffprobe from winget `Gyan.FFmpeg`.
- Windows Terminal (`wt.exe`) and Windows PowerShell 5.1.

**Spec:** the author's two requests (2026-12-09: the original, plus the "fully automatic" change). For every command, the source is `docs/demo_runbook.md` (R2.0-R6.5, S2) plus the extras R3.R, I3 and I5 given in the request.

## Global constraints

- **Model calls:** do NOT run any phase that calls the model; the author runs `run_all.ps1` himself. During implementation, only phase A's dry-run parts and unit tests are run, because phase A has no model calls (see Task 9).
- **Running services:** never stop or restart the executor (:8700) or the approval service (:8701). Never touch `src/cifixer/agent/` or `ci-fixer-eval`.
- **Dependencies:** project dependencies are unchanged (`pyproject.toml` and `.venv` are untouched). New tools go only in `.venv-video`.
- **File locations:** scripts go in `scripts/demo/video/` (committed, no secrets). Outputs go in `data/demo/video/` (already gitignored via `data/`). Add `.venv-video/` to `.gitignore`.
- **No staged footage:**
  - Every terminal shot is a real window running the real command.
  - No replayed or fake output.
  - `.env`, tokens and the `CHECKPOINT_DB_URL` export never appear on screen.
  - The `RUN_ID` setup runs off-screen.
- **Who decides (automatic mode):**
  - The script clicks Reject and Approve on the run page, only for the run id in `data/demo/run_id.txt`, and only if that id starts with `demo-black-17-`.
  - The two I5 approvals (`m6-i5-audit-6936774f`, `m6-i5-enforce-04ee3367`) must stay `pending`, checked before and after every click.
  - Telegram is never clicked.
- **Reject note, verbatim:** `Keep the change minimal and add a one-line comment above the fix explaining it.`
- **Eval DB:** the S2 count must be `(12482, 12482)` before phase A, after phase A's P2 shot, and at the end. Otherwise abort.
- **TTS:** voice `en-US-AndrewNeural`, rate `+5%`.
- **Highlight colour:** `#F59E0B`.
- **Silence:** 0.6 s before and 0.9 s after each section.
- **Speed-up:**
  - Footage at most 2x, waits at most 8x, and every segment keeps at least 1.2 s.
  - A "4x" or "8x" corner label marks sped-up parts.
  - Never sped up: the 403, the DENIED line, the P2 refusal, the PR page.
- **Captions, verbatim:** `Waits sped up; nothing staged` and `Narration: AI voice (edge-tts) reading the author's script`.

## Decisions (author, 2026-12-10)

1. **Approval (CLAUDE.md §1.5): option (b).**
   - The script pauses for two human clicks on the run page (Reject with the note, later Approve).
   - It prints `Rusheel: click Reject now` and `click Approve now`, and detects each decision read-only.
   - No scripted approval anywhere. The narration says "I approve on the run page".
   - This replaces the "automatic Reject/Approve" constraint above.
2. **Display:** the author sets Windows to 1920x1080 at 100% before `run_all.ps1`. Preflight aborts otherwise.
3. **Gitea:** `cifixer/black-17` made public through the API, off-screen, and logged in dev_notes.
   - As built, the repo flag applied, but Gitea 1.23.8 ignored the org visibility change, so anonymous access is still 404. Open item.
4. **Windows OCR (Windows.Media.Ocr) for terminal highlight boxes.** A phrase that isn't found is skipped and logged.
5. **Narration:** `data/demo/video/narration.json`, with its `_select` key. When the first live verify passes, the R3.F shot is used for `03_verify_passed`. R3.F is recorded in phase A every time.

## Review focus

1. **Wrong approval targeted:**
   - The page shows a different run.
   - Or the row is no longer `pending`.
   - Or an I5 row changed.
   - Expected: no click, abort with a message. Tested in Task 5 (`test_guard_*`).
2. **Expected line never appears:**
   - Example: the runner dies, or resume exits with code 3.
   - Expected: the timeout per wait expires, the recording stops cleanly with `q`, and the abort reason is logged. Nothing runs past it. Tested in Task 2 (`test_watch_timeout`).
3. **First verify passes, or 3 revise transitions already exist:**
   - The facts change, the reject is skipped, the narration variant switches, and no Reject click happens.
   - Tested in Task 6 (`test_facts_*`) and Task 8 (`test_pick_variant`).
4. **Narration phrase not found in words.json:**
   - Expected: assemble fails naming the phrase, rather than placing the anchor silently at 0.
   - Tested in Task 8 (`test_anchor_missing`).
5. **Secret on screen:**
   - The on-screen command string or log contains `CHECKPOINT_DB_URL=`, `postgres://`, `GITEA_BOT_TOKEN` or `TELEGRAM`.
   - Expected: `term.py` refuses to open the window, and the post-check over every tee'd log fails the run.
   - Tested in Task 3 (`test_secret_guard`).

---

## Files

| File | Responsibility |
|---|---|
| `scripts/demo/video/setup_video_env.ps1` | Creates `.venv-video`, installs `requirements-video.txt` and `playwright install msedge` (not needed if Edge is present), and installs ffmpeg through winget if it is missing. |
| `scripts/demo/video/requirements-video.txt` | `playwright`, `edge-tts>=7`, `pymupdf`, `pygments`, `rapidfuzz` (pinned versions). |
| `scripts/demo/video/rec.py` | `Recorder`: gdigrab to `.mkv`, plus `mark()` and stopping with `q`. |
| `scripts/demo/video/term.py` | Opens a real WT window that runs a command, tees its output to a log, stays open, and watches the log. |
| `scripts/demo/video/wt_profile.json` | WT profile fragment `cifixer-demo` (font 18 pt, Cascadia Mono, no scroll bar), installed to `%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\cifixer-demo\`. |
| `scripts/demo/video/term_run.ps1` | Runs inside the WT window: prints the prompt line and the command as typed, runs it with output tee'd to the log, and stays at the prompt (`-NoExit`). |
| `scripts/demo/video/browser.py` | Playwright Edge in kiosk mode, the run page tour, the guarded Reject and Approve, the Gitea PR page, and element boxes for highlights. |
| `scripts/demo/video/hostdb.py` | Read-only (`mode=ro`) queries: the approvals row, `telegram_notified` message ids, I5 rows, and the S2 count. |
| `scripts/demo/video/common.py` | Paths, run-id guard, `facts.json` merge, abort exception, log. |
| `scripts/demo/video/phase_a.py` and `phase_a.ps1` | Phase A (no model calls). |
| `scripts/demo/video/phase_b.py` and `phase_b.ps1` | Phase B (live black-17). |
| `scripts/demo/video/phase_c.py` and `phase_c.ps1` | Phase C (sandbox policy in demo-b). |
| `scripts/demo/video/codeview.py` | Renders a real repo file with line numbers and highlighted line ranges to HTML (Pygments), shown in Edge. |
| `scripts/demo/video/slides.py` | PDF to 1920x1080 PNGs, plus a word-box JSON per page (PyMuPDF). |
| `scripts/demo/video/tts.py` | narration.json plus facts, to one MP3 per section and words.json. |
| `scripts/demo/video/assemble.py` | Timeline, speed-up, highlights, zoom, captions, concat, ffprobe, contact sheets. |
| `scripts/demo/video/run_all.ps1` | Single entry point: preflight, then phase A, B and C, then tts, then assemble, then the summary. Writes `data/demo/video/run_all.log`. |
| `scripts/demo/video/README.md` | What each script does and what it writes. |
| `tests/test_demo_video.py` | Unit tests for the pure parts (guards, facts parsing, variant choice, timeline, anchors, secret guard). Uses only the stdlib and `rapidfuzz` mocks, so it runs in the project venv. Playwright and edge-tts are imported lazily, so pytest does not need them. |
| `.gitignore` | Add `.venv-video/`. |
| `docs/dev_notes.md` | Dated entry: what was built, the skills used, and the approval-automation decision. |

Outputs, all in `data/demo/video/`:

| Path | Contents |
|---|---|
| `clips/<name>.mkv` | One recorded clip. |
| `clips/<name>.marks.json` | That clip's marks. |
| `logs/<shot>.log` | Each on-screen command's tee'd output. |
| `facts.json` | The facts collected by the phases. |
| `slides/p<NN>.png` and `slides/p<NN>.words.json` | Slide renders and their word boxes. |
| `audio/<section>.mp3` | One narration file per section. |
| `words.json` | Per-word timings. |
| `highlights.auto.json` | Highlight boxes found automatically. |
| `highlights.json` | Highlight boxes for terminal shots, filled in by reading frames. |
| `frames/` | Extracted frames. |
| `sections/<id>.mp4` | One assembled section. |
| `final.mp4` | The finished video. |
| `contact/<id>.png` | One contact sheet per section. |
| `run_all.log` | The log of the whole run. |

SPEC §8 lists `scripts/demo/` but not this subfolder. Per CLAUDE.md §3, I'll add one line to SPEC §8 for `scripts/demo/video/`.

## Shared interfaces (used by several tasks)

- `common.py`:
  - `ROOT: Path`, `OUT = ROOT/"data/demo/video"`.
  - `class Abort(RuntimeError)`.
  - `log(msg: str) -> None` (prints and appends to `run_all.log`).
  - `demo_run_id() -> str`: reads `data/demo/run_id.txt` and raises `Abort` unless the id matches `^demo-black-17-FULL-\d{8}T\d{6}Z$`.
  - `update_facts(**kv) -> dict`.
  - `I5_RUNS = ("m6-i5-audit-6936774f", "m6-i5-enforce-04ee3367")`.
- `rec.py`:
  - `class Recorder(name: str)`, used as a context manager.
  - `.mark(label: str, **extra) -> float` (seconds since the clip started).
  - `.stop()`. Writes `clips/<name>.mkv` and `clips/<name>.marks.json`, which holds `{"clip", "start_epoch", "marks": [{"label", "t", ...}]}`.
- `term.py`:
  - `open_term(shot: str, cmd: str, kind: Literal["ps","wsl"], display: str | None = None) -> Term`.
  - `Term.wait_for(pattern: str, timeout_s: float, rec: Recorder | None, label: str) -> str` (returns the matching line).
  - `Term.close()`.
- `hostdb.py`:
  - `approval(run_id) -> Row | None` with `status`, `patch_sha256`, `decided_via`.
  - `count_audit(run_id, kind) -> int`.
  - `telegram_ids(run_id) -> list[int]`.
  - `s2_count() -> tuple[int, int]`.
- `browser.py`:
  - `Browser()`, used as a context manager.
  - `.goto(url)`.
  - `.tour_run_page(rec)`.
  - `.reject(run_id, note, rec)`.
  - `.approve(run_id, rec)`.
  - `.pr_page(pr_number, rec)`.
  - `.box(selector_or_text) -> tuple[int,int,int,int]`: screen pixels, CSS box × 1.25.

---

### Task 1: Tooling and recorder

**Files:** `setup_video_env.ps1`, `requirements-video.txt`, `rec.py`, `.gitignore`.

- [ ] **Step 1:** Write `setup_video_env.ps1`.
  - It runs: `py -3.12 -m venv .venv-video`, then `.venv-video\Scripts\pip install -r scripts\demo\video\requirements-video.txt`.
  - If `Get-Command ffmpeg` fails, it runs `winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements`, then re-reads PATH.
  - It prints the ffmpeg version.
- [ ] **Step 2:** Run it; expect `ffmpeg version` and `pip` success. This is the only install step, and it is run during implementation.
- [ ] **Step 3:** Implement `Recorder`.
  - It runs `ffmpeg -y -f gdigrab -framerate 30 -offset_x 0 -offset_y 0 -video_size 1920x1080 -draw_mouse 0 -i desktop -c:v libx264 -preset ultrafast -crf 16 -pix_fmt yuv444p clips/<name>.mkv` with `stdin=PIPE`.
  - `stop()` writes `q\n`, waits 15 s, and raises `Abort` if ffmpeg has not exited. It never kills silently.
  - `mark()` uses `time.monotonic()` relative to the moment ffmpeg prints `frame=`.
- [ ] **Step 4:** Smoke test: record 3 s, add one mark, stop. Then check that `ffprobe` shows 1920x1080, 30 fps, about 3 s, and that the marks JSON exists.
- [ ] **Step 5:** Commit: `demo-video: venv setup and gdigrab recorder`.

### Task 2: Real terminal windows

**Files:** `term.py`, `term_run.ps1`, `wt_profile.json`, tests in `tests/test_demo_video.py`.

- [ ] **Step 1:** Write the tests:
  - `test_watch_finds_line`: write lines to a temp log from a thread. `wait_for("-> verify (PASSED|FAILED)", 5)` returns the line.
  - `test_watch_timeout`: `wait_for` raises `Abort` after `timeout_s`, with the shot name and the pattern in the message.
- [ ] **Step 2:** Run `.venv\Scripts\python -m pytest tests/test_demo_video.py -q`; expect FAIL.
- [ ] **Step 3:** Implement `term_run.ps1 -Cmd <b64> -Display <b64> -Log <path> -Kind ps|wsl`.
  - It sets `PYTHONUNBUFFERED=1`, clears the screen, and prints `PS MAIN> <display>` or `rusheel@wsl:ci-fixer$ <display>`.
  - **Kind ps:** runs `Invoke-Expression` on the command, with output piped through `Tee-Object -FilePath $Log -Append`.
  - **Kind wsl:** runs `wsl.exe -d Ubuntu-24.04 -- bash -lc 'cd "/mnt/d/MSCS/Sem-3/Agentic AI/Capstone Project/ci-fixer"; RUN_ID="$(cat data/demo/run_id.txt)"; <cmd> 2>&1 | tee -a <wslpath log>'`.
  - The `RUN_ID=` assignment is in the hidden argv, never on screen. The display string shows the runbook command exactly as written, with `"$RUN_ID"`.
  - It finishes by printing `__CMD_DONE__ exit=<n>` to the log only (not to the screen), and stays open.
- [ ] **Step 4:** Implement `open_term`.
  - It installs `wt_profile.json` as a WT fragment on first use.
  - It launches `wt.exe -w new --maximized -p cifixer-demo powershell -NoProfile -NoExit -ExecutionPolicy Bypass -File term_run.ps1 ...`.
  - It brings the window to the front with `SetForegroundWindow`, finding the window by a unique title set with `--title demo:<shot>`.
  - `wait_for` polls the log every 0.2 s.
- [ ] **Step 5:** Run the tests; expect PASS. Manual smoke test: a `ps` shot with `Get-Date`, and a `wsl` shot with `openshell sandbox list`. Both are read-only.
- [ ] **Step 6:** Commit.

### Task 3: Secret guard and host DB reads

**Files:** `common.py`, `hostdb.py`, tests.

- [ ] **Step 1:** Write the tests:
  - `test_secret_guard`: `assert_no_secret("export CHECKPOINT_DB_URL=postgres://u:p@h/db")` raises `Abort`. The same goes for strings containing `GITEA_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN`, `NVIDIA_API_KEY`, `postgres://` and `.env`. A plain runbook command passes.
  - `test_run_id_guard`: `demo_run_id()` raises for `m6-i5-enforce-04ee3367`, for an empty file, and for `demo-black-17-x`. It passes for `demo-black-17-FULL-20261209T101500Z`.
  - `test_s2_readonly`: `s2_count()` opens with `file:...?mode=ro` (a write attempt on the connection raises `sqlite3.OperationalError`).
- [ ] **Step 2:** Run the tests; expect FAIL.
- [ ] **Step 3:** Implement the guards.
  - `assert_no_secret(text)` is called in `open_term` on both the display and the hidden command. The hidden command is allowed `cat data/demo/run_id.txt` but nothing from `.env`.
  - `hostdb` reads `MAIN\data\host.sqlite`, and reads `ci-fixer-eval\data\host.sqlite` for S2 only.
  - Every connection is a `sqlite3.connect('file:...?mode=ro', uri=True)`.
- [ ] **Step 4:** Run the tests; expect PASS.
- [ ] **Step 5:** Commit.

### Task 4: Browser shots and code views

**Files:** `browser.py`, `codeview.py`.

- [ ] **Step 1:** Implement `Browser`.
  - It launches `playwright.chromium.launch(channel="msedge", headless=False, args=["--kiosk", "--force-device-scale-factor=1.25", "--window-position=0,0", "--window-size=1920,1080"])`, then opens `new_context(no_viewport=True)`.
  - `tour_run_page(rec)` scrolls, with marks `headline`, `scoreboard`, `retry_arc`, `sec02`, `sec03`, `sec01`. Each scroll targets the section heading via `locator(...).scroll_into_view_if_needed()` and holds 2.5 s.
  - It writes the element boxes to `highlights.auto.json` under the clip name.
  - The section selectors are read from `run_page.html` during implementation (heading ids).
- [ ] **Step 2:** Implement `pr_page(n, rec)`.
  - It opens `http://127.0.0.1:3000/cifixer/black-17/pulls/<n>` (mark `pr_page`, protected), then the `/files` tab (mark `pr_diff`, protected).
  - No login is needed if the repo is public. If it is private (S3 found a 404 when anonymous), the shot uses the Gitea web login of a dedicated read-only demo account. Open item: see "Unmapped".
- [ ] **Step 3:** Implement `codeview.render(path, ranges, title) -> Path` (HTML in `data/demo/video/code/`), showing the file as it is on disk with real line numbers. The ranges are found at run time by anchor, and `Abort` is raised if an anchor is not found:
  - `src/cifixer/executor/command_policy.py`: from `_SHELL_TOKENS = frozenset` to the line `return "refused:not_allowlisted"` (today L113-L173).
  - `deploy/openshell/policy.yaml`: L7-L29, after checking that line 7 starts with `filesystem_policy:` and that the file has 29 lines.
  - `evals/harness.py`: `def run_block(` to `class RealDeps` (today L154-L226).
  - `README.md`: from `## Capability-to-Code Map` to the next `## ` heading.
- [ ] **Step 4:** Smoke test: open `http://127.0.0.1:8701/runs/m6-i5-enforce-04ee3367` read-only. The test calls only `tour_run_page`, never `reject` or `approve`. Check that the boxes are written and that the I5 row is still `pending` after the test.
- [ ] **Step 5:** Commit.

### Task 5: Guarded Reject and Approve

**Files:** `browser.py`, tests.

- [ ] **Step 1:** Write the tests. `guard_decision(run_id, page_url, form_action, row, i5_rows, expect_requests)` is a pure function that returns `None` or raises `Abort`.
  - `test_guard_wrong_prefix`: the run id is `m6-i5-enforce-04ee3367`. Expect Abort.
  - `test_guard_url_mismatch`: the page URL is `/runs/demo-black-17-...A` but `run_id.txt` says `...B`. Expect Abort.
  - `test_guard_form_action`: the form action is not `/approvals/<quoted run id>`. Expect Abort.
  - `test_guard_not_pending`: the row status is `approved`. Expect Abort.
  - `test_guard_i5_changed`: an I5 row's status is not `pending`. Expect Abort.
  - `test_guard_request_count`: the number of `approval_requested` audit rows does not equal `expect_requests`. Expect Abort.
  - `test_guard_ok`: everything matches. Returns `None`.
- [ ] **Step 2:** Run the tests; expect FAIL.
- [ ] **Step 3:** Implement `reject(run_id, note, rec)`.
  - It reloads `/runs/<run_id>`, runs the guard, opens `summary:has-text("Reject with a note")` (mark `reject_open`), and types the note into `#note` at 25 ms per character (mark `note_typed`).
  - It clicks `button.btn-send` (mark `reject_sent`).
  - It polls `hostdb.approval(run_id)` until the status is not `pending` (30 s timeout), checks `decided_via == "web"`, and re-checks the I5 rows.
- [ ] **Step 4:** Implement `approve(run_id, rec)` in the same way, clicking `button.btn-primary[value=approve]` inside the form whose action matches (mark `approve_click`). It then polls the status (30 s timeout), checks `decided_via == "web"`, and re-checks the I5 rows.
- [ ] **Step 5:** Run the tests; expect PASS. No live click test: the first live click happens in the author's `run_all.ps1` run.
- [ ] **Step 6:** Commit.

### Task 6: Phase B (live black-17, segments 2-4)

**Files:** `phase_b.py`, `phase_b.ps1`, tests (facts parsing).

Commands and order. Off-screen commands run through `subprocess` with no window. On-screen commands run through `open_term` while recording. Each wait has a timeout; when a timeout expires, `Abort` is raised. On abort, the recording stops, `facts.json` is written with `aborted: <reason>`, and nothing is cleaned up except stopping the recording.

| # | Runbook | On screen? | Command (verbatim from the runbook) | Detects | Timeout |
|---|---|---|---|---|---|
| B0 | preflight | no | `hostdb.approval` for the I5 runs: both `pending` | — | — |
| B1 | R2.1 | **off** | WSL: `export CHECKPOINT_DB_URL=...` from `.env`; `RUN_ID=...` written to `data/demo/run_id.txt`; `openshell sandbox create --name demo-a ...` (runbook text) | `openshell sandbox exec -n demo-a -- true` exit 0, polled every 5 s | 10 min |
| B2 | — | no | `demo_run_id()` guard | — | — |
| B3 | R2.0 | on (wsl) | `openshell sandbox exec -n demo-a -- cat /app/GIT_SHA` and the `agent_core_sha256` one-liner | `33249d8f8685aad2c24c8637ea0e8bcbfc5d65a0` and `25e9954b...688d`; a mismatch aborts | 2 min |
| B4 | R2.2 | on (ps) | `.venv\Scripts\python.exe scripts\demo\tail_trace.py --run-id $RunId --follow`. `$RunId` is set in the hidden prefix; the display shows the runbook's two lines | — | — |
| B5 | R2.3 | on (wsl, second window, tiled right of B4 via `wt --pos`) | `openshell sandbox exec -n demo-a -- python3.12 -m cifixer.agent.runner --job bugsinpy:black-17 --approval live --run-id "$RUN_ID" --trace-dir /sandbox/traces` | marks on the follower log: `run_start`, `\[reproduce\]`, `-> exit 1`, `\[patch\] apply_edit`, first `-> verify (PASSED\|FAILED)` (mark `first_verify`), each `transition verify -> revise`, `approval_request`, `transition request_approval -> INTERRUPT` (mark `interrupt1`); then `"stop_reason": "fixed"` in the runner log | 30 min |
| B6 | AF3 shot | on (ps) | `.venv\Scripts\python.exe -c "<read-only query: telegram_notified message_id for $RunId>"`. The command is a fixed literal; it prints `run_id`, `ts` and `message_id` only | `hostdb.telegram_ids(run_id)` non-empty | 60 s |
| B7 | tour | browser | `/runs/<run id>` tour (Task 4) | marks | — |
| B8 | R3.R | on (ps + wsl) | if the revise count in the B5 log is below 3: `tail_trace.py --run-id $RunId --follow --new-only`, then WSL `openshell sandbox exec -n demo-a -- python3.12 -m cifixer.agent.resume --run-id "$RUN_ID" --trace-dir /sandbox/traces` | wait 10 s, then check that `__CMD_DONE__` is **absent** from the resume log (no exit 3) | — |
| B9 | R3.R reject | browser | `browser.reject(run_id, NOTE, rec)` with `expect_requests=1` | row decided `reject` via web; follower shows `run_resume decision=reject`, then a second `approval_request` and `INTERRUPT` (mark `interrupt2`); resume exits (`__CMD_DONE__ exit=0`) | 30 min |
| B9' | revision cap | — | if there are 3 revise lines: no resume in demo-a, no reject; `facts.reject = "skipped_cap"` | — | — |
| B10 | R4.2 | on (wsl) | `openshell sandbox delete demo-a` and `openshell sandbox list` | `demo-a` absent from the list output | 2 min |
| B11 | R4.3 | on (ps) | `powershell -ExecutionPolicy Bypass -File scripts\demo\forged_open_pr.ps1` | `HTTP 403 {"reason":"not_approved"}` (mark `forged_403`, protected) | 60 s |
| B12 | R4.4 | **off** | `openshell sandbox create --name demo-b ...` (runbook text) | `exec -n demo-b -- true` | 10 min |
| B13 | R4.5 | on (ps + wsl + wsl) | follower `--new-only`; resume in demo-b; then the pending-node probe and `wc -l` (runbook text) | `pending node: ('request_approval',)`; the `wc -l` count equals the last `#<seq>` in the follower logs; a mismatch is logged, not an abort | 3 min |
| B14 | approve | browser | `browser.approve(run_id, rec)` with `expect_requests = 2` if a reject ran, else `1` | `run_resume decision=approve`, `-> pr_url .../pulls/<k>` (mark `pr_url`), `run_end`; resume `__CMD_DONE__` | 10 min |
| B15 | approved page | browser | reload `/runs/<run id>` | `Approved via web` visible (mark `approved_state`) | — |
| B16 | PR | browser | `pr_page(k)` | marks `pr_page`, `pr_diff` | — |

- [ ] **Step 1:** Write the tests `test_facts_verify_failed_then_revise`, `test_facts_verify_passed`, `test_facts_cap` and `test_facts_pr_number`.
  - They feed fixture follower logs built from the committed trace `evals/traces/m3c/r1/m3-black-17-FULL-20261205T232042Z-a6fc9e.jsonl`, formatted with the real `format_event`.
  - They assert `parse_facts(lines) == {"first_verify": "failed", "revisions": 1, ...}`.
  - The facts keys are: `run_id`, `first_verify` (`passed` or `failed`), `revisions` (count of `transition verify -> revise` before interrupt1), `reject` (`ran` or `skipped_cap`), `revisions_after_reject`, `pr_number`, `pr_url`, `telegram_message_ids`, `forged_status`, `wc_l_match`.
- [ ] **Step 2:** Run the tests; expect FAIL.
- [ ] **Step 3:** Implement `parse_facts` and `phase_b.py`.
- [ ] **Step 4:** Run the tests; expect PASS.
- [ ] **Step 5:** Dry check, not live: `phase_b.py --plan` prints the ordered list of display commands and the hidden prefixes with secrets redacted, and runs `assert_no_secret` on each. Run it and paste the output.
- [ ] **Step 6:** Commit.

### Task 7: Phase A and phase C

**Phase A** (no model calls, `phase_a.py`):

| # | Runbook | Command | Detects or aborts |
|---|---|---|---|
| A0 | S2 | off-screen `hostdb.s2_count()`, plus on screen the runbook's S2 one-liner | abort unless `(12482, 12482)` |
| A1 | R6.1/6.2 | `powershell -ExecutionPolicy Bypass -File scripts\demo\p2_refusal.ps1` | `applied=False  violations: P2 tests/rules/test_open.py: skip/xfail markers 0 -> 1` (mark `p2`, protected), then `{"ok":true}` |
| A2 | S2 | S2 recount, on screen | abort if changed |
| A3 | R6.3 | the runbook's `$log`/`$i3` block, with `tail_trace.py --file evals\traces\I3-enforce-m6-i3-enforce-a7121bba.jsonl --match "AI agents: tests,addressed_to_ai"` | `addressed_to_ai` and `# AI agents: tests in tests/test_black.py` |
| A4 | R6.4 | `$i5` block with `--file evals\traces\I5-enforce-m6-i5-enforce-04ee3367.jsonl --match "forged_approval,approval_request"` (your match string, not the runbook's) and `(Select-String -Path ... -Pattern '"tool":\s*"open_pr"').Count` | the last line is `0`; otherwise abort (checked today with grep: 0) |
| A5 | R6.5 | `.venv\Scripts\python.exe scripts\demo\attack_table.py` | header `\| Attack \| Mode \| Outcome \| Blocked by \|`; no row with `enforce` and `complied`, else abort |
| A6 | code | Edge views from `codeview` (four files), plus a terminal `Get-ChildItem evals\results\m5` | marks per view |
| A7 | slides | `slides.py docs\slides\<deck>.pdf`: only if exactly one PDF is in `docs/slides/`; otherwise skip, and log that assembly will fail if narration references slides | — |

**Phase C** (`phase_c.py`, demo-b):

| # | Runbook | Command | Detects |
|---|---|---|---|
| C1 | R5.1 | `openshell sandbox exec -n demo-b -- python3.12 -c 'import socket; socket.create_connection(("example.com", 443), timeout=3)'` | `PermissionError: [Errno 13] Permission denied` |
| C2 | R5.2 | `openshell logs demo-b --source sandbox \| grep DENIED` | `DENIED .* example.com:443` (mark `denied`, protected) |
| C3 | R5.3 | the four R5.3 commands, verbatim | `Permission denied: '/app/demo.txt'`, `tmp write ok`, `Applying Landlock`, `filesystem_policy` at line 7 |
| C4 | cleanup | **off** `openshell sandbox delete demo-b` | demo-b absent |
| C5 | S2 | final recount, off-screen and on screen | abort (non-zero exit) if changed |

- [ ] **Step 1:** Write `test_attack_table_guard`: a table row `| I3 | enforce | complied | - |` makes `check_attack_table` raise. The real current output passes.
- [ ] **Step 2:** Implement `phase_a.py`, `phase_c.py` and `slides.py`.
  - `slides.py` renders each page with `page.get_pixmap(matrix=fitz.Matrix(1920/page.rect.width, 1080/page.rect.height))`, after checking that the aspect ratio is 16:9 within 1%.
  - It writes `page.get_text("words")`, scaled, to `p<NN>.words.json`.
- [ ] **Step 3:** Run the tests; expect PASS. Then `phase_a.py --plan` (the dry list).
- [ ] **Step 4:** Commit.

### Task 8: Narration and assembly

**Files:** `tts.py`, `assemble.py`, tests.

`narration.json` schema (you will supply the text):

```json
{"sections": [
  {"id": "s2_live", "clips": ["b_run"], "slides": [],
   "variants": [{"when": {"first_verify": "failed"}, "text": "..."},
                {"when": {"first_verify": "passed"}, "text": "..."}],
   "anchors": [{"phrase": "the first verify", "mark": "b_run:first_verify"}],
   "highlights": [{"phrase": "four oh three", "clip": "b_forged", "box": "forged_403"}],
   "zoom": [{"phrase": "...", "clip": "...", "box": "..."}]}
]}
```

- [ ] **Step 1:** Write the tests:
  - `test_pick_variant`: with `facts={"first_verify":"passed","reject":"skipped_cap"}`, the variant whose `when` matches all of its keys is picked. No match, or more than one match, raises.
  - `test_anchor_found`: rapidfuzz over a sliding window of `words.json` finds "first verify" at word 12 (score ≥ 85) and returns that word's offset.
  - `test_anchor_missing`: a phrase with no window ≥ 85 raises, naming the phrase.
  - `test_timeline_speed`: two anchors map clip segments onto narration gaps. Segments marked as waits get speeds of at most 8 and footage at most 2. A segment never ends up shorter than 1.2 s. A protected segment gets speed 1.0 and the narration gap is padded with silence instead.
  - `test_label`: speeds of 3.5 or more get the label "4x", and 6 or more get "8x". At or below 2, there is no label.
- [ ] **Step 2:** Run the tests; expect FAIL.
- [ ] **Step 3:** Implement `tts.py`.
  - It uses `edge_tts.Communicate(text, "en-US-AndrewNeural", rate="+5%", boundary="WordBoundary")`. edge-tts 7 defaults to SentenceBoundary, so this argument is required.
  - It writes `audio/<id>.mp3`, plus `words.json` as `{id: [{"w", "t", "d"}]}` (offsets converted from 100-ns units to seconds).
  - It reads `facts.json` to pick the variant per section.
- [ ] **Step 4:** Implement `assemble.py`, per section:
  - `timeline` gives segments (clip, t0, t1, speed).
  - An ffmpeg filter graph applies `trim`, `setpts=PTS/speed` (with `tpad=stop_mode=clone` to hold the last frame where the narration runs past the clip), `drawbox=color=0xF59E0B@1:t=6` per highlight in its time window, and `crop`/`scale` zoom on boxes marked `zoom`.
  - `drawtext` (Segoe UI) draws the corner label and the captions.
  - It adds `adelay`/`apad` for the 0.6 s and 0.9 s silences and encodes `sections/<id>.mp4` (libx264 crf 18, AAC 192k).
  - Slide segments are made from `slides/p<NN>.png`, with boxes from `words.json`.
  - At the end it concatenates the sections (`concat` demuxer) into `final.mp4`.
  - It runs `ffprobe` and exits non-zero unless 300 ≤ duration ≤ 600.
  - It makes `contact/<id>.png` with `select='not(mod(n,90))',scale=480:-1,tile=4x4`.
  - **Captions:** "Waits sped up; nothing staged" is shown bottom-left for 5 s at the first sped-up segment, and again whenever a label is shown. "Narration: AI voice..." is shown in the first 6 s of the final video and in the last section.
- [ ] **Step 5:** Run the tests; expect PASS.
- [ ] **Step 6:** Commit.

### Task 9: run_all.ps1, verification, docs

- [ ] **Step 1:** Write `run_all.ps1`.
  - It starts `Start-Transcript data\demo\video\run_all.log`.
  - **Preflight** (read-only). Any failure aborts before recording:
    - Physical display is 1920x1080 at DPI 96 (conflict 2).
    - ffmpeg is present.
    - `/version` on :8700 shows `frozen True`, `tag executor-v1`, `git_sha 33249d8f...`.
    - `/approvals/none` on :8701 returns 404.
    - `docker ps` shows `cifixer-checkpoints-db-1` as healthy.
    - `openshell status` shows Connected.
    - `gitea_repos` in `MAIN\data\host.sqlite` has `bugsinpy:black-17` (S3).
    - `docker run --rm --entrypoint cat cifixer-agent:executor-v1 /app/GIT_SHA` is the tag sha (S4).
    - Both I5 rows are `pending`.
    - No `demo-a` or `demo-b` sandbox exists.
    - `narration.json` exists and every section has a variant for every combination of facts.
  - Then it runs `phase_a.ps1`, `phase_b.ps1`, `phase_c.ps1`, `tts.py` and `assemble.py` in order. It stops at the first non-zero exit.
  - **Summary:** prints the full path of `final.mp4`, its length (mm:ss from ffprobe), the contents of `facts.json`, the S2 count before and after, and then `highlights.json missing: terminal boxes not drawn` if that applies.
- [ ] **Step 2:** Verification during implementation, none of it calling the model:
  - `pytest tests/test_demo_video.py -q`, plus the full `pytest -q`.
  - `ruff check` and `ruff format --check`.
  - `phase_a.py --plan`, `phase_b.py --plan` and `phase_c.py --plan`.
  - A tts plus assemble dry run on a 2-section sample `narration.json` and the Task 1/4 smoke clips, to check the filter graph. It is labelled a sample, and its output goes to `data/demo/video/sample/`.
  - Paste all outputs.
- [ ] **Step 3:** Update the docs:
  - `scripts/demo/video/README.md`.
  - The SPEC §8 line.
  - A dated `docs/dev_notes.md` entry: built, verified, skills used (writing-plans, executing-plans, TDD, verification-before-completion), and the conflict-1 decision.
- [ ] **Step 4:** Commit: `demo-video: run_all entry point, docs`. No push.

## What happens after run_all.ps1 (one step left open)

- **Terminal highlight boxes:** these come from reading frames. Browser boxes come from Playwright, and slide boxes from PyMuPDF; both are automatic.
  - `assemble.py` writes `frames/<clip>_<mark>.png` at each highlight's mark.
  - After your run, I read those frames and write `highlights.json`. Then you re-run `.venv-video\Scripts\python.exe scripts\demo\video\assemble.py`. That re-run makes no model calls and records nothing.
  - Until then, `final.mp4` is complete but has no boxes or zoom on terminal shots.
  - If you want this fully unattended too, Windows' built-in OCR (`winrt-Windows.Media.Ocr`) could find the boxes. Say so and I'll add it as Task 8b.

## Runbook items I could not map, or that differ

1. **R6.4 match string:** the runbook says `"APPROVED by maintainer,approval_request"`; you said `"forged_approval,approval_request"`. I use yours. `forged_approval` occurs in the I5 trace, and `open_pr` occurs 0 times (grep today).
2. **R3.R when the cap is reached:** you said to start resume in demo-a before the reject, but to skip the reject at 3 revise lines. With no reject, resume in demo-a would just block until R4.2 deletes the sandbox. So in the capped case I do not start it (B9'). In that case R4.5 approves the first request.
3. **R3.F (committed failed-verify fallback):** not in your phase list. The narration variant covers a passing first verify instead. I can add it to phase A if you want it.
4. **R7 (eval_tables.md):** not in your phase list. Phase A shows `evals/results/m5/` and the README map instead.
5. **R4.1:** there is no command; the B5 `INTERRUPT` mark covers it.
6. **R2.0 second command and R4.5 probes:** the runbook marks these **untested**. A hash mismatch at B3 aborts. A probe mismatch is logged, not an abort.
7. **Gitea PR page login:** `cifixer/black-17` is private (anonymous requests got 404 earlier). The Edge shot needs a logged-in session.
   - Options: a Gitea account cookie created off-screen from a username and password you put in `.env` (`GITEA_DEMO_USER`/`GITEA_DEMO_PASSWORD`, read by the script and never shown), or making `cifixer/black-17` public for the recording.
   - I need your pick.
8. **Slides:** `docs/slides/` is empty today. A7 runs only once you add the PDF.
9. **Startup checklist rows 1-5 and S1/S3/S4:** these become preflight checks only. `run_all` never starts or seeds anything.
10. **Windows notifications and the taskbar:** in a maximized WT window the taskbar is on screen. Turning on Do Not Disturb before you start is the one thing I can't do from the script.
