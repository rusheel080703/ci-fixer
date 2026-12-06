# CI Failure Fixer

An agent that takes a failing CI job, reproduces the failure in the job's own container, fixes it through a single checked write path, proves the fix with tests, and opens a PR on a self-hosted Gitea only after a human approves. Design: [SPEC.md](SPEC.md).

Status: Milestone 4 (approval and PR) done 2026-12-05; M3c (last agent change) done 2026-12-06, agent frozen as git tag `agent-v1`; M5 (evaluation) next.

## Setup

Requires Python 3.11+, Docker Desktop (WSL2 backend), and WSL2 Ubuntu 24.04 for OpenShell.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env   # then fill in the values
```

## Run

### Human approval and PRs (M4)

Host services (Windows host; the sandbox reaches only the executor on 8700 and Postgres on 5432):

```powershell
docker compose up -d checkpoints-db gitea
copy .env.approval.example .env.approval   # TELEGRAM_BOT_TOKEN, TELEGRAM_APPROVER_CHAT_ID
python -m cifixer.approval.telegram --whoami   # prints chat ids of recent senders (needs only the token)
python deploy/gitea/setup_gitea.py --seed-job bugsinpy:thefuck-10   # needs GITEA_ADMIN_TOKEN in .env
python -m cifixer.executor.app          # 127.0.0.1:8700
python -m cifixer.approval.service      # 127.0.0.1:8701 + Telegram polling
```

A live run (dev.v1 jobs only) pauses at approval; resume it, possibly in a new sandbox:

```powershell
python -m cifixer.agent.runner --job bugsinpy:thefuck-10 --approval live
python -m cifixer.agent.resume --run-id <run_id>     # waits for Approve / Reject on Telegram or the web form
python scripts/export_trace.py --run-id <run_id> --out evals/traces/m4/<run_id>.jsonl
```

The M4 exit test (sandbox deleted and recreated mid-approval, human approves on Telegram, PR appears,
tamper checks) is `python scripts/m4_durability.py --job bugsinpy:thefuck-10`.

### Evaluation (M5)

The evaluation runs from a separate plain clone checked out at the eval tag, so work on `main` can continue and an executor restart still loads frozen code (SPEC §10 M5 freeze). The pilot uses tag `m5-pilot-<n>`; the jobs.v1 run uses `executor-v1`.

```powershell
git clone <path to this repo> ..\ci-fixer-eval
cd ..\ci-fixer-eval; git checkout <tag>
python -m venv .venv; .venv\Scripts\python -m pip install -e ".[dev]"   # imports come from the clone
copy ..\ci-fixer\.env .env                                            # gitignored; never committed
docker build -f deploy/openshell/Dockerfile.agent --build-arg CIFIXER_GIT_SHA=<sha of the tag> -t cifixer-agent:<tag> .
$env:CIFIXER_EVAL_TAG = "<tag>"; .venv\Scripts\python -m cifixer.executor.app   # refuses a dirty, untagged or worktree checkout
.venv\Scripts\python scripts/m5_run.py --tag <tag> --schedule evals/m5/pilot_schedule.json --blocks 1 --workers 1 --series m5p --results-root ..\ci-fixer
.venv\Scripts\python -m evals.report_tables --results ..\ci-fixer\evals
esults\m5p --schedule evals/m5/pilot_schedule.json --out <md> --json <json>
```

The clone has its own host DB (`data/host.sqlite`). While the evaluation runs, port 8700 belongs to the eval executor (`python -m cifixer.executor.app` has no port option), so development on `main` runs unit tests only: no executor, no Docker tests, no NIM calls.

## Deployment

To be written in M7 (OpenShell, Path 2).

## Capability-to-Code Map

Filled in M7 by `scripts/c2c_lines.py`.
