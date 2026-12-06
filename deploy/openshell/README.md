# OpenShell host setup (Path 2 deployment)

The host setup verified on 2026-12-02 (details and logs in `docs/dev_notes.md`, 2026-12-02).
Host: Windows 11, Docker Desktop with the WSL2 backend, Ubuntu-24.04 under WSL2, OpenShell v0.1.11.
All commands run inside Ubuntu-24.04 as the normal user (`rusheel`, uid 1000) unless marked `sudo`.

## 0. Prerequisites

- Docker Desktop running, with WSL integration turned on for Ubuntu-24.04 (Settings → Resources → WSL integration). The Ubuntu user must be in the `docker` group.
- `%USERPROFILE%\.wslconfig` with `memory=8GB`, then `wsl --shutdown` once.
- Repo checked out in Windows and visible in WSL at `/mnt/d/.../ci-fixer`. `.env` in the repo root holds `NVIDIA_API_KEY`, `CHECKPOINT_DB_PASSWORD` and `CHECKPOINT_DB_URL`. Never print it.

## 1. Install OpenShell

Read `install.sh` before running it (it downloads the release `.deb` from GitHub and checks it against `openshell-checksums-sha256.txt`). Then:

```bash
sudo loginctl enable-linger rusheel            # gateway keeps running without a login session
sudo SUDO_USER=rusheel OPENSHELL_VERSION=v0.1.11 bash install.sh
```

The installer starts the gateway as a systemd **user** service (`openshell-gateway`) at `https://127.0.0.1:17670`.

**If the gateway exits with "no responsive Docker API socket found":** the user's systemd manager started before Docker Desktop added the user to the `docker` group, so it lacks that group. Restart the manager, then the gateway:

```bash
sudo systemctl restart user@1000.service
systemctl --user restart openshell-gateway
openshell status                               # expect: Connected, Authenticated (mTLS), 0.1.11
```

## 2. Gateway config: bridge networking (required on Docker Desktop)

In host network mode, sandbox supervisors run in Docker Desktop's VM network namespace and cannot reach the gateway on Ubuntu's loopback. The symptom is a sandbox stuck in Error with "Startup configuration fetch failed ... failed to connect to OpenShell server". Use bridge mode:

```bash
mkdir -p ~/.config/openshell
cp deploy/openshell/gateway.toml ~/.config/openshell/gateway.toml
openshell-gateway config preflight --path ~/.config/openshell/gateway.toml   # exit 0
systemctl --user restart openshell-gateway
```

The gateway log should then say `Selected Docker supervisor networking ... network_mode=Bridge`.

## 3. Checkpoint database (Postgres on the host)

```bash
docker compose up -d checkpoints-db            # postgres:17, bound to 127.0.0.1:5432
```

Sandboxes reach it at `host.openshell.internal:5432`, the only egress the policy allows besides the inference provider.

## 4. NVIDIA provider profile (the key never enters the sandbox)

```bash
openshell profile lint -f deploy/openshell/nvidia-profile.yaml
openshell profile import -f deploy/openshell/nvidia-profile.yaml            # id: nvidia-cifixer
set -a; . ./.env; set +a                                                     # load the key into this shell only
openshell provider create --name nvidia-cifixer --type nvidia-cifixer --from-existing
unset NVIDIA_API_KEY
```

Inside a sandbox, `NVIDIA_API_KEY` is a placeholder starting with `openshell:resolve:`. OpenShell substitutes the real key on egress to `integrate.api.nvidia.com`.

## 5. Agent image, policy and sandbox

```bash
openshell policy lint deploy/openshell/policy.yaml
docker build -f deploy/openshell/Dockerfile.agent -t cifixer-agent:dev .

DBURL="$(grep '^CHECKPOINT_DB_URL=' .env | head -1 | cut -d= -f2- | tr -d '\r')"
openshell sandbox create --name m1-a \
  --from cifixer-agent:dev \
  --policy deploy/openshell/policy.yaml \
  --provider nvidia-cifixer \
  --env "CHECKPOINT_DB_URL=$DBURL" \
  --no-credential-warnings \
  --detach \
  -- sleep infinity
openshell sandbox list
```

Policy summary (`policy.yaml`): Landlock `hard_requirement`; read-only `/usr /lib /etc /app`; read-write `/tmp` and the work directory; egress only to Postgres (`checkpoint_postgres`, `host.openshell.internal:5432`), the executor (`executor_api`, `host.openshell.internal:8700`, added in M2), both `protocol: tcp` and pinned to `/usr/local/bin/python3.12`, plus the provider endpoint.

## 6. Checks (all passed 2026-12-02)

```bash
# Durability across sandbox delete + recreate
openshell sandbox exec -n m1-a -- python /app/m1_checkpoint_probe.py write <thread_id>
openshell sandbox delete m1-a
# ...create m1-b with the same command as step 5...
openshell sandbox exec -n m1-b -- python /app/m1_checkpoint_probe.py read <thread_id>

# Egress denial log lines (NET:OPEN [MED] DENIED ...)
openshell logs <sandbox> --source sandbox
```

- **Durability:** `read` in the new sandbox finds the pending interrupt and resumes with "approve".
- **Egress:** `example.com:443` and `host.openshell.internal:3000` are denied with log lines; Postgres connects.
- **Filesystem:** writes to `/etc`, `/usr`, `/app` and `/home/agent` fail with "Permission denied", and writes to `/sandbox` and `/tmp` succeed. The sandbox logs `Applying Landlock filesystem sandbox [abi:V3 compat:HardRequirement ...]`. There is no per-denial log line, because kernel audit is off in WSL (enabling it is a stretch item).

## 7. Executor service and the M2 egress test (G1)

The executor listens on port 8700 on the host. Sandboxes reach it as `host.openshell.internal:8700`; OpenShell checks the HTTP `Host` header against the endpoint (a request with another authority gets `403 request_authority_mismatch`).

```bash
# Executor (2026-12-04 run: Windows .venv, loopback only; the key is generated per run and not stored)
APPROVAL_HMAC_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(48))')" HOST_DB_PATH=data/m2/host_g1.sqlite python -m uvicorn --factory cifixer.executor.app:build --host 127.0.0.1 --port 8700

# Live egress test (creates and deletes its own sandbox; on Windows it calls
# `wsl -d Ubuntu-24.04 --cd <repo> --exec openshell ...`)
CIFIXER_OPENSHELL=1 python -m pytest tests/test_g1_egress.py -v
```

The test asserts, from inside the sandbox: `example.com:443` and Gitea's `:3000` fail with `PermissionError`, there is no Docker socket, `GET /openapi.json` on the executor returns its title; and in the logs: `NET:OPEN [MED] DENIED ... -> host.openshell.internal:3000 [reason:transparent_tcp_policy_denied]`, a DENIED line for `example.com`, `ALLOWED ... :8700 [policy:executor_api` and `ALLOWED ... :5432 [policy:checkpoint_postgres`, plus `Applying Landlock filesystem sandbox` from the sandbox container's own log (`docker logs openshell-default--<name>-<uuid>`; `openshell logs` does not include it). Full log: `data/m2/g1_egress.log`; committed excerpt: `docs/evidence/m2_g1_egress.log`.

Not yet done: running the executor inside WSL with the host DB on ext4 (SPEC §3). The WSL Ubuntu has no `python3.12-venv`/pip; install it with `sudo apt install python3.12-venv`, then `python3 -m venv ~/cifixer-venv && ~/cifixer-venv/bin/pip install -e "<repo>[dev]"`.

## 8. Agent runner in the sandbox (M3)

The agent image carries the `cifixer` package (`src/cifixer` on `sys.path` through a `.pth` file) and `benchmark/manifest/dev.v1.json`. OpenShell does not pass the image's `ENV` into the sandbox, so the git sha is stamped into `/app/GIT_SHA` at build time.

```bash
docker build -f deploy/openshell/Dockerfile.agent --build-arg CIFIXER_GIT_SHA=$(git rev-parse HEAD) -t cifixer-agent:dev .
# host: executor (python -m cifixer.executor.app, 127.0.0.1:8700) and the compose Postgres running
export CHECKPOINT_DB_URL="$(grep '^CHECKPOINT_DB_URL=' .env | head -1 | cut -d= -f2- | tr -d '\r')"
openshell sandbox create --name m3-a --from cifixer-agent:dev \
  --policy deploy/openshell/policy.yaml --provider nvidia-cifixer \
  --env-from CHECKPOINT_DB_URL --env EXECUTOR_URL=http://host.openshell.internal:8700 \
  --no-credential-warnings --detach -- sleep infinity
openshell sandbox exec -n m3-a -- python3.12 -m cifixer.agent.runner --job bugsinpy:black-17 --trace-dir /sandbox/traces
openshell sandbox download m3-a /sandbox/traces ./evals/traces/m3
openshell sandbox delete m3-a
```

`--env-from` keeps the Postgres password (the sandbox's one secret, SPEC §3) off the command line. No policy change was needed: NIM goes through the provider (`_provider_nvidia_cifixer`), the executor and Postgres through `executor_api` and `checkpoint_postgres`. Live test: `CIFIXER_OPENSHELL=1 python -m pytest tests/test_m3_sandbox.py` (excerpt in `docs/evidence/m3_sandbox_run.log`).


M5: the eval image `cifixer-agent:<tag>` is built from the eval clone at the tag and also carries `benchmark/manifest/jobs.v1.json`, `evals/` (harness, B0, freeze check, schedules) and `/app` on `sys.path`; `scripts/m5_run.py` creates sandbox `m5-<tag>` and runs `python3.12 -m evals.harness` once per block (README, Evaluation).
