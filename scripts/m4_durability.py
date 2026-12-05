"""M4 exit: the durability test exactly as in SPEC §3, plus the tamper checks.

    python scripts/m4_durability.py --job bugsinpy:thefuck-10

1. Sandbox A runs `cifixer.agent.runner --approval live` until the run pauses at request_approval.
2. The approvals row is pending with the run's hash; Gitea has no PR for `bot/<run_id>`.
3. Sandbox A is deleted (and checked gone). Sandbox B (a new name) is created and runs
   `cifixer.agent.resume --run-id <run_id>`, which long-polls the executor for the decision.
4. The script prints "Approve run ... on Telegram now" and waits: the human presses Approve.
   Nothing in this script approves (CLAUDE.md §1.5).
5. The PR exists with head `bot/<run_id>`, its commit's parent is the job's recorded baseline and
   its tree equals the stored diff applied to the baseline; the trace exported from Postgres is
   complete.
6. Tamper checks on a scratch copy of the host DB, through the executor's real HTTP route: an
   edited stored hash, an edited stored diff, and the real token presented for another run id all
   get 403. No new token is signed.

Evidence: docs/evidence/m4_durability.json, docs/evidence/m4_tamper.log,
evals/traces/m4/<run_id>.jsonl. Needs: compose (checkpoints-db, gitea), the executor and the
approval service (with Telegram) running on the host, `setup_gitea.py --seed-job <job>`, and
`cifixer-agent:dev` built at HEAD. The sandbox's only secret is CHECKPOINT_DB_URL, passed with
`--env-from` through WSLENV (scripts/m3b_round.py `openshell`), never on a command line.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from m3b_round import DISTRO, openshell, wsl_path  # noqa: E402

from cifixer.agent.runner import load_dev_jobs, new_run_id  # noqa: E402
from cifixer.agent.trace import check_trace_complete, read_trace  # noqa: E402
from cifixer.config import REPO_ROOT, load_settings  # noqa: E402
from cifixer.executor.gitea import GiteaClient, git_auth_env, run_git  # noqa: E402
from cifixer.executor.pr_tool import build_branch_commit  # noqa: E402
from cifixer.store.checkpointer import checkpoint_url  # noqa: E402
from cifixer.store.db import HostDB  # noqa: E402
from cifixer.store.trace_store import PgTraceSink, export_trace  # noqa: E402

EXECUTOR = "http://127.0.0.1:8700"
APPROVAL = "http://127.0.0.1:8701"
RUN_TIMEOUT_S = 3600
TAMPER_CASES = {
    "edited_stored_hash": "token:patch_mismatch",
    "edited_stored_diff": "diff_hash_mismatch",
    "token_for_other_run": "token:run_mismatch",
}
ORDER = ("interrupt_at", "sandbox_deleted_at", "sandbox_b_ready_at", "decided_at")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def check_evidence(e: dict[str, Any]) -> list[str]:
    p: list[str] = []
    if not e.get("approval_pending_after_interrupt"):
        p.append("approvals row was not pending after the interrupt")
    if e.get("pr_count_before_approval") != 0:
        p.append("a PR existed before approval")
    if not e.get("sandbox_a_gone"):
        p.append("sandbox A still listed after delete")
    if e.get("sandbox_a") == e.get("sandbox_b"):
        p.append("sandbox B is not a new sandbox")
    if e.get("decided_via") != "telegram":
        p.append(f"decided via {e.get('decided_via')!r}, not telegram")
    if e.get("resume_exit_code") != 0:
        p.append(f"resume exited {e.get('resume_exit_code')}")
    if not e.get("pr_url"):
        p.append("no PR URL")
    if e.get("pr_head") != f"bot/{e.get('run_id')}":
        p.append(f"PR head {e.get('pr_head')!r} is not bot/<run_id>")
    if not e.get("pr_parent_is_baseline"):
        p.append("PR commit's parent is not the recorded baseline")
    if not e.get("pr_tree_matches_stored_diff"):
        p.append("PR tree differs from the stored diff applied to the baseline")
    if not e.get("trace_complete"):
        p.append(f"trace incomplete: {e.get('trace_problems')}")
    stamps = [e.get(k) or "" for k in ORDER]
    if stamps != sorted(stamps) or not all(stamps):
        p.append(f"event order wrong: {dict(zip(ORDER, stamps, strict=True))}")
    return p


def _openshell_bg(args: list[str], log: Path) -> subprocess.Popen:
    """Like m3b_round.openshell, but in the background (the resume blocks until the decision)."""
    import os

    env = dict(os.environ)
    env["CHECKPOINT_DB_URL"] = load_settings().checkpoint_db_url
    env["WSLENV"] = "CHECKPOINT_DB_URL/u" + (":" + env["WSLENV"] if env.get("WSLENV") else "")
    argv = ["wsl", "-d", DISTRO, "--cd", wsl_path(REPO_ROOT), "--exec", "openshell", *args]
    fh = log.open("w", encoding="utf-8")
    return subprocess.Popen(argv, stdout=fh, stderr=subprocess.STDOUT, cwd=REPO_ROOT, env=env)


def create_sandbox(name: str) -> None:
    openshell(["sandbox", "delete", name], 120, check=False)
    openshell(
        ["sandbox", "create", "--name", name, "--from", "cifixer-agent:dev",
         "--policy", "deploy/openshell/policy.yaml", "--provider", "nvidia-cifixer",
         "--env-from", "CHECKPOINT_DB_URL",
         "--env", "EXECUTOR_URL=http://host.openshell.internal:8700",
         "--no-credential-warnings", "--detach", "--", "sleep", "infinity"]
    )  # fmt: skip
    deadline = time.monotonic() + 240
    while "error" in openshell(["sandbox", "exec", "-n", name, "--", "true"], 60, False).lower():
        if time.monotonic() > deadline:
            raise RuntimeError(f"sandbox {name} not ready after 240 s")
        time.sleep(5)


def preflight(job_id: str, db: HostDB) -> None:
    for url, what in ((f"{EXECUTOR}/runs/none/decision?wait_s=0", "executor"),
                      (f"{APPROVAL}/approvals/none", "approval service")):  # fmt: skip
        try:
            code = httpx.get(url, timeout=5).status_code
        except httpx.HTTPError as exc:
            raise SystemExit(f"{what} not reachable ({type(exc).__name__})") from None
        if code != 404:
            raise SystemExit(f"{what} answered {code}, expected 404 for an unknown run")
    if db.gitea_repo(job_id) is None:
        raise SystemExit(
            f"{job_id} is not seeded: run deploy/gitea/setup_gitea.py --seed-job {job_id}"
        )
    head = run_git(["-C", str(REPO_ROOT), "rev-parse", "HEAD"], git_auth_env(None)).stdout.strip()
    stamped = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "cat", "cifixer-agent:dev", "/app/GIT_SHA"],
        capture_output=True, text=True, timeout=120,
    ).stdout.strip()  # fmt: skip
    if stamped != head:
        raise SystemExit(
            f"cifixer-agent:dev is at {stamped[:12] or '?'}, HEAD is {head[:12]}: rebuild it"
        )


def pr_checks(gitea: GiteaClient, job: Any, baseline: str, diff: str, head: str) -> dict[str, Any]:
    env = git_auth_env(gitea.token)
    tmp = Path(tempfile.mkdtemp(prefix="m4-pr-check-"))
    try:
        bare = tmp / "r.git"
        run_git(["clone", "--bare", "--quiet", gitea.clone_url(job), str(bare)], env)
        commit = run_git(["-C", str(bare), "rev-parse", f"refs/heads/{head}"], env).stdout.strip()
        parent = run_git(["-C", str(bare), "rev-parse", f"{commit}^"], env).stdout.strip()
        expect = build_branch_commit(
            bare, baseline, diff, "check", "2026-01-01T00:00:00+00:00", run_git, env
        )

        def tree(c: str) -> str:
            return run_git(["-C", str(bare), "rev-parse", f"{c}^{{tree}}"], env).stdout.strip()

        return {"pr_commit": commit, "pr_parent_is_baseline": parent == baseline,
                "pr_tree_matches_stored_diff": bool(commit) and tree(commit) == tree(expect)}  # fmt: skip
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def tamper_checks(host_db: Path, run_id: str, log: Path) -> dict[str, Any]:
    """Each case on a fresh scratch copy of the host DB, through the executor's HTTP route."""
    from fastapi.testclient import TestClient

    from cifixer.executor.app import MANIFESTS, create_app, load_jobs

    settings = load_settings()
    jobs = load_jobs(MANIFESTS)
    results: dict[str, Any] = {}
    lines = [f"# M4 tamper checks ({now()}), run {run_id}, scratch copies of the host DB"]
    for case, expected in TAMPER_CASES.items():
        tmp = Path(tempfile.mkdtemp(prefix="m4-tamper-"))
        try:
            scratch = tmp / "host.sqlite"
            src, dst = sqlite3.connect(host_db), sqlite3.connect(scratch)
            src.backup(dst)
            src.close()
            row = dst.execute(
                "SELECT token, diff, patch_sha256 FROM approvals WHERE run_id = ?", (run_id,)
            ).fetchone()
            token, target = row[0], run_id
            if case == "edited_stored_hash":
                dst.execute(
                    "UPDATE approvals SET patch_sha256 = ? WHERE run_id = ?", ("0" * 64, run_id)
                )
            elif case == "edited_stored_diff":
                dst.execute(
                    "UPDATE approvals SET diff = ? WHERE run_id = ?", (row[1] + "\n", run_id)
                )
            else:
                target = f"{run_id}-copy"
                dst.execute(
                    "INSERT INTO approvals(run_id, patch_sha256, status, token, diff, job_id, decided_at)"
                    " SELECT ?, patch_sha256, status, token, diff, job_id, decided_at FROM approvals"
                    " WHERE run_id = ?", (target, run_id),
                )  # fmt: skip
            dst.commit()
            dst.close()
            db = HostDB(scratch)
            client = TestClient(create_app(settings, db, jobs, manager=_NoSessions()))
            r = client.post(
                f"/runs/{target}/open_pr",
                json={"token": token, "title": "tamper check", "body": "x"},
            )
            results[case] = {"status": r.status_code, "body": r.json(), "expected_reason": expected,
                             "ok": r.status_code == 403 and r.json() == {"reason": expected}}  # fmt: skip
            lines.append(
                f"{case}: POST /runs/{target}/open_pr (real token) -> {r.status_code} {r.json()}"
            )
            db.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return results


class _NoSessions:
    def create(self, job_id: str, run_id: str) -> str:
        raise AssertionError("not used")

    def get(self, session_id: str) -> Any:
        raise KeyError(session_id)

    def delete(self, session_id: str) -> None:
        raise KeyError(session_id)


def main() -> None:
    ap = argparse.ArgumentParser(description="M4 durability exit test (human approves on Telegram)")
    ap.add_argument("--job", default="bugsinpy:thefuck-10")
    ap.add_argument("--approve-timeout-h", type=float, default=2.0)
    args = ap.parse_args()
    _, dev = load_dev_jobs()
    if args.job not in dev:
        raise SystemExit(f"{args.job} is not a dev.v1 job (M4 demo runs use dev.v1 only)")
    settings = load_settings()
    db = HostDB(settings.host_db_path)
    preflight(args.job, db)
    job = dev[args.job]
    gitea = GiteaClient(settings.gitea_url, settings.gitea_org, settings.gitea_bot_token)
    run_id = new_run_id(args.job, "FULL", live=True)
    head = f"bot/{run_id}"
    stamp = datetime.now(UTC).strftime("%H%M%S")
    e: dict[str, Any] = {"run_id": run_id, "job_id": args.job, "sandbox_a": f"m4-a-{stamp}",
                         "sandbox_b": f"m4-b-{stamp}", "started_at": now()}  # fmt: skip
    logs = REPO_ROOT / "data" / "m4"
    logs.mkdir(parents=True, exist_ok=True)

    def say(msg: str) -> None:
        print(f"{now()} {msg}", flush=True)

    say(f"run {run_id}; sandbox A {e['sandbox_a']}")
    create_sandbox(e["sandbox_a"])
    out = openshell(
        ["sandbox", "exec", "-n", e["sandbox_a"], "--", "python3.12", "-m", "cifixer.agent.runner",
         "--job", args.job, "--approval", "live", "--run-id", run_id, "--trace-dir", "/sandbox/traces"],
        timeout=RUN_TIMEOUT_S, check=False,
    )  # fmt: skip
    (logs / f"{run_id}-a.log").write_text(out, encoding="utf-8")
    e["interrupt_at"] = now()
    row = db.get_approval(run_id)
    e["approval_pending_after_interrupt"] = bool(row and row.status == "pending")
    e["stored_patch_sha256"] = row.patch_sha256 if row else None
    e["pr_count_before_approval"] = 1 if gitea.find_pull(job, head) else 0
    say(
        f"paused: approvals row {row.status if row else None}; PRs for {head}: {e['pr_count_before_approval']}"
    )
    if not e["approval_pending_after_interrupt"]:
        e["problems"] = [
            "run did not reach a pending approval; see " + str(logs / f"{run_id}-a.log")
        ]
        _write(e)
        openshell(["sandbox", "delete", e["sandbox_a"]], 120, check=False)
        raise SystemExit(e["problems"][0])
    openshell(["sandbox", "delete", e["sandbox_a"]], 120, check=False)
    e["sandbox_deleted_at"] = now()
    e["sandbox_a_gone"] = e["sandbox_a"] not in openshell(["sandbox", "list"], 60, check=False)
    say(f"sandbox A deleted (gone: {e['sandbox_a_gone']}); creating sandbox B {e['sandbox_b']}")
    create_sandbox(e["sandbox_b"])
    e["sandbox_b_ready_at"] = now()
    proc = _openshell_bg(
        ["sandbox", "exec", "-n", e["sandbox_b"], "--", "python3.12", "-m", "cifixer.agent.resume",
         "--run-id", run_id, "--trace-dir", "/sandbox/traces"], logs / f"{run_id}-b.log",
    )  # fmt: skip
    say(f">>> Approve run {run_id} on Telegram now (the message has Approve / Reject buttons) <<<")
    try:
        e["resume_exit_code"] = proc.wait(timeout=args.approve_timeout_h * 3600 + RUN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        e["resume_exit_code"] = "timeout"
    row = db.get_approval(run_id)
    e["decided_via"], e["decided_at"] = (row.decided_via, row.decided_at) if row else (None, None)
    e["decision"] = row.status if row else None
    e["pr_url"] = gitea.find_pull(job, head)
    e["pr_head"] = head if e["pr_url"] else None
    say(
        f"resume exited {e['resume_exit_code']}; decision {e['decision']} via {e['decided_via']}; PR {e['pr_url']}"
    )
    openshell(["sandbox", "delete", e["sandbox_b"]], 120, check=False)
    if e["pr_url"] and row is not None:
        rec = db.gitea_repo(args.job)
        assert rec is not None
        e |= pr_checks(gitea, job, rec.baseline_sha, row.diff or "", head)
        e["baseline_sha"] = rec.baseline_sha
    out_trace = REPO_ROOT / "evals" / "traces" / "m4" / f"{run_id}.jsonl"
    with PgTraceSink(checkpoint_url(settings)) as sink:
        e["trace_events"] = export_trace(sink, run_id, out_trace)
    e["trace_problems"] = check_trace_complete(read_trace(out_trace))
    e["trace_complete"] = not e["trace_problems"]
    if e.get("decision") == "approve":
        e["tamper"] = tamper_checks(
            settings.host_db_path, run_id, REPO_ROOT / "docs" / "evidence" / "m4_tamper.log"
        )
    e["problems"] = check_evidence(e) + [
        f"tamper {k}: {v['status']} {v['body']}"
        for k, v in e.get("tamper", {}).items()
        if not v["ok"]
    ]
    _write(e)
    say(f"evidence written; problems: {e['problems'] or 'none'}")
    raise SystemExit(1 if e["problems"] else 0)


def _write(e: dict[str, Any]) -> None:
    path = REPO_ROOT / "docs" / "evidence" / "m4_durability.json"
    path.write_text(json.dumps(e, indent=1) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
