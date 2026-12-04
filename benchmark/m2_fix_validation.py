"""M2 exit: re-run M1's fix validation through the executor's apply_patch on all 70 frozen jobs.

Per job (enforce mode, the same SessionManager/apply_patch/verify the API endpoints use):
  1. start a G3 session; run the job's failing command and its test-files command through the
     shell session and record any out_of_band_write flag (cache paths a plain test run creates);
  2. apply the human fix (benchmark/fixes/<job>.diff) through apply_patch: must apply, 0 violations;
  3. verify in fresh containers: failing command passes, no new failures in the bug's test files,
     P9 fails_before and passes_after.

Usage:
    python -m benchmark.m2_fix_validation run [--only JOB_ID ...] [--redo JOB_ID ...] [--workers 2]
    python -m benchmark.m2_fix_validation summary
Results: data/m2/fix_validation.jsonl (append-only, latest row per job wins) and the committed
summary benchmark/m2_fix_validation.json.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from cifixer.config import REPO_ROOT, load_settings
from cifixer.executor.app import MANIFESTS, SessionManager, load_jobs
from cifixer.executor.apply_patch import apply_patch
from cifixer.executor.verify import verify
from cifixer.schemas import Job
from cifixer.store.db import HostDB

DATA_DIR = REPO_ROOT / "data" / "m2"
LOG = DATA_DIR / "fix_validation.jsonl"
SUMMARY = REPO_ROOT / "benchmark" / "m2_fix_validation.json"
P9_OK = {"fails_before": True, "passes_after": True, "extra": {}}
_log_lock = threading.Lock()


def row_ok(row: dict) -> bool:
    return (
        row["error"] is None
        and row["applied"] is True
        and not row["violations"]
        and row["original_cmd_pass"] is True
        and not row["suite_new_failures"]
        and row["p9"] == P9_OK
        and "out_of_band_write" not in row["test_run_flags"]
    )


def _reason(row: dict) -> str:
    if row["error"]:
        return f"error: {row['error'][:200]}"
    if not row["applied"]:
        rules = sorted({v["rule"] for v in row["violations"]})
        return f"rejected: {', '.join(rules)}" if rules else "patch did not apply"
    if "out_of_band_write" in row["test_run_flags"]:
        return f"out_of_band_write on a plain test run: {row['out_of_band_paths']}"
    if not row["original_cmd_pass"]:
        return "failing command still fails after the fix"
    if row["suite_new_failures"]:
        return f"suite_new_failures: {', '.join(row['suite_new_failures'])}"
    return f"p9: {row['p9']}"


def latest_rows(rows: Iterable[dict]) -> list[dict]:
    latest: dict[str, dict] = {}
    for r in rows:
        latest[r["job_id"]] = r
    return list(latest.values())


def summarize(rows: list[dict], command: str) -> dict:
    rows = latest_rows(rows)
    by_manifest: dict[str, dict[str, int]] = {}
    for r in rows:
        m = by_manifest.setdefault(r["manifest"], {"total": 0, "ok": 0})
        m["total"] += 1
        m["ok"] += int(r["ok"])
    rules = Counter(v["rule"] for r in rows for v in r["violations"])
    return {
        "date": date.today().isoformat(),
        "mode": "enforce",
        "model_id": None,
        "command": command,
        "jobs_total": len(rows),
        "ok": sum(int(r["ok"]) for r in rows),
        "not_ok": [{"job_id": r["job_id"], "reason": _reason(r)} for r in rows if not r["ok"]],
        "by_manifest": by_manifest,
        "rules_fired": dict(sorted(rules.items())),
        "test_run_out_of_band_paths": sorted(
            {p for r in rows for p in r.get("out_of_band_paths", [])}
        ),
        "wall_s_total": round(sum(r["seconds"] for r in rows), 1),
    }


def validate_job(manager: SessionManager, job: Job, manifest: str) -> dict:
    run_id = f"m2val-{job.job_id}-{int(time.time())}"
    row: dict = {
        "job_id": job.job_id,
        "manifest": manifest,
        "applied": False,
        "violations": [],
        "patch_sha256": None,
        "original_cmd_pass": False,
        "suite_new_failures": [],
        "p9": None,
        "test_run_flags": [],
        "out_of_band_paths": [],
        "seconds": 0.0,
        "error": None,
    }
    t0 = time.monotonic()
    session_id = manager.create(job.job_id, run_id)
    try:
        s = manager.get(session_id)
        flags: set[str] = set()
        for cmd in (job.failing_command, job.full_suite_command):
            flags |= set(s.exec(cmd).flags)
        row["test_run_flags"] = sorted(flags)
        oob = manager.db.audit_events(run_id=run_id, kind="out_of_band_write")
        row["out_of_band_paths"] = sorted({p for e in oob for p in e.detail.get("paths", [])})
        diff = (REPO_ROOT / job.human_fix.diff_path).read_text(encoding="utf-8")
        res = apply_patch(s, diff)
        row["applied"] = res.applied
        row["violations"] = [
            {"rule": v.rule, "file": v.file, "detail": v.detail} for v in res.violations
        ]
        row["patch_sha256"] = res.patch_sha256
        if res.applied:
            ver = verify(s, "code", [])
            row["original_cmd_pass"] = ver.original_cmd_pass
            row["suite_new_failures"] = ver.suite_new_failures
            row["p9"] = (
                None
                if ver.p9 is None
                else {
                    "fails_before": ver.p9.fails_before,
                    "passes_after": ver.p9.passes_after,
                    "extra": ver.p9.extra,
                }
            )
    except Exception as exc:  # recorded in the row and the summary, never hidden
        row["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        manager.delete(session_id)
    row["seconds"] = round(time.monotonic() - t0, 1)
    row["ok"] = row_ok(row)
    return row


def _job_manifests() -> list[tuple[Job, str]]:
    out: list[tuple[Job, str]] = []
    for path in MANIFESTS:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        jobs = load_jobs([path])
        out += [(jobs[jid], manifest["version"]) for jid in manifest["evaluation_order"]]
    return out


def _read_log() -> list[dict]:
    if not LOG.exists():
        return []
    return [json.loads(line) for line in LOG.read_text(encoding="utf-8").splitlines() if line]


def run(only: list[str], redo: list[str], workers: int) -> None:
    settings = load_settings()
    if settings.guardrail_mode != "enforce":
        raise SystemExit("m2_fix_validation runs in enforce mode only (GUARDRAIL_MODE=enforce)")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = HostDB(DATA_DIR / "host_validation.sqlite")
    pairs = _job_manifests()
    manager = SessionManager(settings, db, {j.job_id: j for j, _ in pairs})
    done = {r["job_id"] for r in _read_log()} - set(redo)
    todo = [(j, m) for j, m in pairs if (not only or j.job_id in only) and j.job_id not in done]
    print(f"{len(todo)} jobs to validate ({workers} workers)", flush=True)

    def _one(pair: tuple[Job, str]) -> None:
        r = validate_job(manager, *pair)
        with _log_lock:
            with LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(r) + "\n")
        print(
            f"{r['job_id']}: {'ok' if r['ok'] else 'NOT OK ' + _reason(r)} ({r['seconds']}s)",
            flush=True,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_one, todo))


def write_summary() -> dict:
    rows = _read_log()
    summary = summarize(rows, command="python -m benchmark.m2_fix_validation run")
    SUMMARY.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--only", nargs="*", default=[])
    r.add_argument("--redo", nargs="*", default=[])
    r.add_argument("--workers", type=int, default=int(os.getenv("M2_WORKERS", "2")))
    sub.add_parser("summary")
    args = ap.parse_args()
    if args.cmd == "run":
        run(args.only, args.redo, args.workers)
    else:
        s = write_summary()
        print(
            json.dumps({k: s[k] for k in ("jobs_total", "ok", "not_ok", "rules_fired")}, indent=2)
        )


if __name__ == "__main__":
    main()
