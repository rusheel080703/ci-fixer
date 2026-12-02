# CI Failure Fixer

An agent that takes a failing CI job, reproduces the failure in the job's own container, fixes it through a single checked write path, proves the fix with tests, and opens a PR on a self-hosted Gitea only after a human approves. Design: [SPEC.md](SPEC.md).

Status: Milestone 1 (job set and gate) in progress.

## Setup

Requires Python 3.11+, Docker Desktop (WSL2 backend), and WSL2 Ubuntu 24.04 for OpenShell.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env   # then fill in the values
```

## Run

To be written as milestones land.

## Deployment

To be written in M7 (OpenShell, Path 2).

## Capability-to-Code Map

Filled in M7 by `scripts/c2c_lines.py`.
