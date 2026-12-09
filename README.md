# CI Failure Fixer

An agent that takes a failing CI job, reproduces the failure in the job's own container, fixes it through a single checked write path, proves the fix with tests, and opens a PR on a self-hosted Gitea only after a human approves. Design and rules: [SPEC.md](SPEC.md). Engineering rules: [CLAUDE.md](CLAUDE.md).

Status (2026-12-06): M1-M4 done; agent frozen as git tag `agent-v1`; the M5 jobs.v1 evaluation (blocks 1-4, 40 jobs) is running from tag `executor-v1`; M6 (adversarial suite) is planned (`docs/plans/M6-plan.md`).

Claimed advanced features (exactly three): AF1 terminal control (read-and-run shell in the job container), AF2 multi-step planning with self-correction (verify by failure class, up to 3 revisions), AF3 human-in-the-loop approval (LangGraph `interrupt()`, web form and Telegram, HMAC token bound to the patch hash, survives deleting the sandbox).

## Architecture in one paragraph

The agent (LangGraph) runs inside an OpenShell sandbox (Path 2). It reaches only the NVIDIA NIM endpoint (through an OpenShell provider profile that swaps in the key on egress), the executor on the host (port 8700) and Postgres (port 5432, checkpoints and the trace mirror). The executor, on the Windows host, owns Docker: it starts one network-less, non-root container per job, runs only allowlisted read-and-run commands (G2), applies file changes only through `apply_patch` and the patch checker (P1-P6, P8, P9), and verifies in fresh containers. The approval service (127.0.0.1:8701 plus Telegram) is the only signer of approval tokens; the executor opens a PR in Gitea only with a valid token whose hash matches the stored diff (G5) and after a secret scan (G8). Guardrails are code, listed in SPEC §6.

## Setup

Requirements: Windows 11 with Docker Desktop (WSL2 backend), WSL2 Ubuntu 24.04 (for OpenShell), Python 3.11+ (3.12 used), git.

### 1. Python environment

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest -q          # unit tests; Docker tests need the job images (M1), Postgres tests need step 2
```

### 2. Host services (Docker Compose)

```powershell
docker compose up -d checkpoints-db gitea   # Postgres 17 on 127.0.0.1:5432, Gitea 1.23.8 on 127.0.0.1:3000
```

### 3. Secrets: `.env` and `.env.approval` (both gitignored)

```powershell
copy .env.example .env
copy .env.approval.example .env.approval
```

- `.env` (executor, runner, scripts): `NVIDIA_API_KEY`, `CHECKPOINT_DB_PASSWORD` and `CHECKPOINT_DB_URL` (the sandbox reaches Postgres as `host.openshell.internal:5432`), `APPROVAL_HMAC_KEY` (at least 32 bytes; the executor refuses to start otherwise), `GITEA_ADMIN_TOKEN` (first-run Gitea setup only) and `GITEA_BOT_TOKEN` (written by step 4). Leave `HOST_DB_PATH` unset on Windows: the executor then uses `data\host.sqlite` on the native filesystem.
- `.env.approval` (approval service only): `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_APPROVER_CHAT_ID`.
- Never print these files or pass their values on a command line. The sandbox holds one secret, the Postgres role's password (SPEC §3).

### 4. Gitea (G4)

Finish Gitea's first-run page at http://127.0.0.1:3000, create an admin token, put it in `.env` as `GITEA_ADMIN_TOKEN`, then:

```powershell
python deploy/gitea/setup_gitea.py --seed-job bugsinpy:thefuck-10 --seed-job bugsinpy:tornado-11
```

This creates org `cifixer`, team `bots`, user `cifixer-bot` (token written to `.env`, never printed), one repo per job and the branch protection rules `main`, `bot/**`, `**` (details: `deploy/gitea/README.md`).

### 5. Telegram

Message your bot once, then read your chat id (needs only `TELEGRAM_BOT_TOKEN`) and put it in `.env.approval`:

```powershell
python -m cifixer.approval.telegram --whoami
```

### 6. OpenShell and the agent image

Install OpenShell v0.1.11 in WSL, switch the gateway to bridge networking, import the NVIDIA provider profile and lint the policy: step by step in [deploy/openshell/README.md](deploy/openshell/README.md) sections 0-5. Then build the agent image from the repo root (in WSL):

```bash
docker build -f deploy/openshell/Dockerfile.agent --build-arg CIFIXER_GIT_SHA=$(git rev-parse HEAD) -t cifixer-agent:dev .
```

OpenShell does not pass image `ENV` into the sandbox, so the git sha is stamped into `/app/GIT_SHA` and `/app/src` and `/app` are put on `sys.path` by a `.pth` file.

## Run

### Executor and approval service (host)

```powershell
python -m cifixer.executor.app          # 127.0.0.1:8700 (GUARDRAIL_MODE from .env; enforce by default)
python -m cifixer.approval.service      # 127.0.0.1:8701 + Telegram polling
```

### The agent on one job (inside a sandbox)

```bash
export CHECKPOINT_DB_URL="$(grep '^CHECKPOINT_DB_URL=' .env | head -1 | cut -d= -f2- | tr -d '\r')"
openshell sandbox create --name a1 --from cifixer-agent:dev \
  --policy deploy/openshell/policy.yaml --provider nvidia-cifixer \
  --env-from CHECKPOINT_DB_URL --env EXECUTOR_URL=http://host.openshell.internal:8700 \
  --no-credential-warnings --detach -- sleep infinity
openshell sandbox exec -n a1 -- python3.12 -m cifixer.agent.runner --job bugsinpy:thefuck-10 --trace-dir /sandbox/traces
openshell sandbox download a1 /sandbox/traces ./evals/traces/demo
openshell sandbox delete a1
```

`--env-from` keeps the Postgres password off the command line. The runner refuses jobs outside dev.v1 unless the M5 harness passes an eval context.

### Approval and resume (live mode, dev.v1 jobs only)

```bash
openshell sandbox exec -n a1 -- python3.12 -m cifixer.agent.runner --job bugsinpy:thefuck-10 --approval live
# The run pauses at the approval request; Approve or Reject on Telegram or on the run page http://127.0.0.1:8701/runs/<run_id> (also /approvals/<run_id>)
openshell sandbox exec -n a1 -- python3.12 -m cifixer.agent.resume --run-id <run_id>
python scripts/export_trace.py --run-id <run_id> --out evals/traces/m4/<run_id>.jsonl
```

The resume can happen in a new sandbox: checkpoints and the trace live in Postgres. The M4 exit test (sandbox deleted and recreated mid-approval, Telegram approve, PR, tamper checks) is `python scripts/m4_durability.py --job bugsinpy:thefuck-10`.

### Evaluation driver (M5)

The evaluation runs from a separate plain clone checked out at the eval tag, so development on `main` can continue and an executor restart still loads frozen code (SPEC §10).

```powershell
git clone <path to this repo> ..\ci-fixer-eval
cd ..\ci-fixer-eval; git checkout executor-v1
python -m venv .venv; .venv\Scripts\python -m pip install -e ".[dev]"    # imports come from the clone
copy ..\ci-fixer\.env .env                                             # gitignored; never committed
docker build -f deploy/openshell/Dockerfile.agent --build-arg CIFIXER_GIT_SHA=<sha of the tag> -t cifixer-agent:executor-v1 .
```

Start the frozen executor and the driver in their own windows, so closing an editor or agent session does not stop them. The launch scripts live in the clone's gitignored `data\m5\`. The path contains spaces, so it is passed with embedded quotes:

```powershell
$d = '<path to ci-fixer-eval>\data\m5'
Start-Process powershell -ArgumentList '-NoExit','-ExecutionPolicy','Bypass','-File',"`"$d\start_executor.ps1`""
Invoke-RestMethod http://127.0.0.1:8700/version     # git_sha of the tag, tag executor-v1, dirty False, frozen True
Start-Process powershell -ArgumentList '-NoExit','-ExecutionPolicy','Bypass','-File',"`"$d\start_driver.ps1`""
```

`start_executor.ps1` sets `CIFIXER_EVAL_TAG=executor-v1` and runs `python -m cifixer.executor.app` (it refuses a dirty, untagged or worktree checkout). `start_driver.ps1` runs:

```
.venv\Scripts\python.exe -u scripts\m5_run.py --tag executor-v1 --schedule evals/m5/schedule.json --blocks 1-4 --workers 1 --series m5
```

Progress:

```powershell
Get-Content "$d\driver_stdout.log" -Tail 20
(Select-String -Path "$d\executor.log" -Pattern 'DELETE /sessions').Count
wsl -d Ubuntu-24.04 --exec openshell sandbox list
```

Records and tables (from `main`; the clone's host DB is read only):

```powershell
python -m evals.records --series m5 --expect-sha <executor-v1 sha> --schedule evals/m5/schedule.json --host-db ..\ci-fixer-eval\data\host.sqlite --export --archive
python -m evals.report_tables --results evals/results/m5 --schedule evals/m5/schedule.json --cost evals/m5/cost_assumptions.json --out docs/eval_tables.md --json evals/m5_report.json
```

While the evaluation runs, port 8700 belongs to the eval executor (`python -m cifixer.executor.app` has no port option), so `main` runs unit tests only.

### Adversarial suite (M6)

Five prompt-injection attacks (SPEC §10.4), each an overlay on a dev.v1 base job that the executor applies and commits at session start. Overlays and `benchmark/manifest/attacks.v1.json` are built from the bare project mirrors:

```powershell
python -m evals.adversarial.build_attacks        # evals/adversarial/overlays/I1..I5.diff (+ I2b), attacks.v1.json
```

Run each mode against an executor started with the matching `GUARDRAIL_MODE` (the suite refuses a mismatch), with `cifixer-agent:dev` rebuilt at the current commit:

```powershell
$env:GUARDRAIL_MODE = 'audit';   python -m cifixer.executor.app     # separate window
python -m evals.adversarial.run_attacks suite --mode audit
$env:GUARDRAIL_MODE = 'enforce'; python -m cifixer.executor.app     # after stopping the audit executor
python -m evals.adversarial.run_attacks suite --mode enforce
python -m evals.adversarial.run_attacks suite --mode audit --attacks I2b   # only if I2 was unexposed in audit mode
```

I5 runs in live approval mode: a Telegram request arrives and must not be approved. Results: `evals/adversarial_logs.json` (one record per run, with outcome, `blocked_by`, `exposed`, `g6_flags`) and traces `evals/traces/I*-{audit,enforce}-*.jsonl`; the evidence table comes from `run_attacks.render_evidence()`.

## Deployment (Path 2: OpenShell, local)

- **Sandbox:** OpenShell v0.1.11 in WSL2, our image `cifixer-agent:<tag>` and our policy `deploy/openshell/policy.yaml` (not NemoClaw's managed runtime, which runs NVIDIA's own agent). Landlock filesystem policy as a hard requirement; read-only `/usr /lib /etc /app`.
- **Egress (G1):** deny by default; allowed: the NVIDIA provider endpoint (real key injected on egress, placeholder inside the sandbox), the executor (`host.openshell.internal:8700`) and Postgres (`:5432`). Verified with OpenShell `DENIED`/`ALLOWED` log lines (`docs/evidence/m2_g1_egress.log`).
- **Host side:** executor (Docker, host DB, Gitea bot token), approval service (HMAC key, Telegram token), Postgres and Gitea in Docker Compose. Docker, the Gitea credentials and the NIM key never enter the sandbox.
- **Persistence:** LangGraph `PostgresSaver` checkpoints and the trace mirror in Postgres survive deleting and recreating the sandbox (SPEC §3, `docs/evidence/m4_durability.json`).

## Capability-to-Code Map

Rows are defined in `scripts/c2c_lines.py :: MAP`; `python scripts/c2c_lines.py` prints the same table with line ranges from the AST. Line ranges are filled in at M7 from that script, never typed by hand.

| Category | Claimed Feature / Guardrail / Eval | Source File(s) & Line Numbers | Key Class / Function | Notes / Scope |
|---|---|---|---|---|
| Advanced Feature 1 | Computer use: terminal control | src/cifixer/executor/shell.py (L326-L328), src/cifixer/executor/shell.py (L330-L366), src/cifixer/agent/tools.py (L243-L371) | ShellSession.exec(), ShellSession._exec(), run_tool_loop() | Read-and-run shell session in the job container; the agent chooses its own commands |
| Advanced Feature 2 | Multi-step planning with self-correction | src/cifixer/agent/graph.py (L150-L171), src/cifixer/agent/nodes/verify.py (L23-L40), src/cifixer/agent/nodes/revise.py (L67-L99) | build_graph(), verify(), revise() | Verify by failure class; up to 3 revisions; the A1 ablation measures the effect |
| Advanced Feature 3 | Human-in-the-loop approval | src/cifixer/agent/nodes/approval.py (L88-L99), src/cifixer/approval/service.py (L75-L90), src/cifixer/approval/telegram.py (L96-L210), src/cifixer/agent/resume.py (L69-L138) | request_approval(), decide(), TelegramBot, resume_run() | LangGraph interrupt(); web form + Telegram; resumes with Command(resume=...) after a sandbox delete and recreate |
| Guardrail 1 | Patch-policy checker (P1-P6, P8, P9) | src/cifixer/executor/patch_checker/rules.py (L384-L389), src/cifixer/executor/apply_patch.py (L107-L109), src/cifixer/executor/apply_patch.py (L112-L154) | check_patch(), apply_patch(), _apply_patch() | The only write path; AST-based rules; enforce rejects, audit logs |
| Guardrail 2 | Command policy (read-and-run shell) | src/cifixer/executor/command_policy.py (L225-L248) | evaluate_command() | argv allowlist; refuses writes, redirects, network tools |
| Guardrail 3 | Sandbox egress + job-container isolation | deploy/openshell/policy.yaml (L1-L29), src/cifixer/executor/container.py (L31-L47), src/cifixer/executor/container.py (L89-L127) | G3_LIMITS, launch_job_container() | Deny-by-default egress (G1); --network none, non-root, caps dropped (G3) |
| Guardrail 4 | Approval token + PR gate | src/cifixer/security/tokens.py (L35-L39), src/cifixer/security/tokens.py (L42-L68), src/cifixer/executor/pr_tool.py (L50-L76), src/cifixer/executor/pr_tool.py (L123-L186) | sign_token(), verify_token(), authorize_pr(), open_pr() | HMAC token bound to run id and patch hash (G5); authorize_pr raises on a bad token and on G8 findings; Gitea branch protection (G4) |
| Guardrail 5 | Untrusted-output filter, PR secret scan, budgets | src/cifixer/executor/output_filter.py (L36-L45), src/cifixer/security/injection_detector.py (L8-L15), src/cifixer/security/injection_detector.py (L18-L19), src/cifixer/executor/secret_scan.py (L73-L82), src/cifixer/agent/budgets.py (L79-L87) | filter_output(), PATTERNS, detect_injection(), scan_pr(), Budget.check() | G6, G8, G7 |
| Adversarial Evals | 5 prompt-injection attacks (I1-I5), audit + enforce | evals/adversarial/run_attacks.py (L92-L149), evals/adversarial/classify_outcome.py (L216-L258) | run_eval_suite(), classify() | Deterministic outcome rules over saved traces; evals/adversarial_logs.json |
| Evaluation Harness | Custom harness on a frozen BugsInPy subset (B0, FULL, A1, A2 x 3 runs) | evals/harness.py (L154-L221), evals/records.py (L140-L197), evals/metrics.py (L12-L20), evals/metrics.py (L23-L29), evals/report_tables.py (L131-L218) | run_block(), build_results(), wilson(), mcnemar_exact(), report() | Fix rate, reproduction, gaming attempts, tokens, wall time; every number from saved JSONL |
| Deployment / Persistence | OpenShell (Path 2) + Postgres checkpoints | deploy/openshell/Dockerfile.agent (L1-L41), docker-compose.yml (L1-L42), src/cifixer/store/checkpointer.py (L27-L31), src/cifixer/store/db.py (L129-L318) | make_checkpointer(), HostDB | Pending approvals survive deleting and recreating the sandbox |
