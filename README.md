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

## Deployment

To be written in M7 (OpenShell, Path 2).

## Capability-to-Code Map

Filled in M7 by `scripts/c2c_lines.py`.
