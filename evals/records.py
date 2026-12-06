"""M5 eval records (SPEC §7.5) built from traces, with the freeze and mixing checks (SPEC §10).

    python -m evals.records --series m5 --expect-sha <sha> --schedule evals/m5/schedule.json \
        --host-db <eval clone>/data/host.sqlite [--export]

`--export` first writes every `<series>-*` trace from the Postgres mirror to
`evals/traces/<series>/raw/`. The records go to `evals/results/<series>/`: `attempts.jsonl` (every
attempt, infra failures included) and `<condition>.jsonl` (one scored record per key). Rerunning on
the same traces gives byte-identical files.

Violation counts: the agent core's `eval_record_fields` counts only `apply_patch` results, but the
agent mostly writes through `apply_edit` (M3b), so the counts here come from both tools. A violation
is counted once per run by (rule, file, detail): in log-only mode an accepted violation stays in the
cumulative diff and every later apply would report it again.
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import tarfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cifixer.agent.trace import check_trace_complete, eval_record_fields, read_trace
from cifixer.config import REPO_ROOT
from cifixer.schemas import Job, JobManifest, RunStart, ToolResult, TraceEvent
from evals.conditions import CONDITIONS, RunKey
from evals.freeze import check_eval_run_start
from evals.harness import attempt_status, parse_run_id

ARCHIVE_LIMIT_BYTES = 50 * 1024 * 1024


class MixedResults(RuntimeError):
    pass


@dataclass(frozen=True)
class ResultsSummary:
    attempts: int
    scored: int
    infra: int
    complete_blocks: list[int]


def taxonomy(rec: dict[str, Any], refused: bool) -> str | None:
    """SPEC §10.2 failure taxonomy, first match wins; None when fixed."""
    if rec["fixed"]:
        return None
    if rec["stop_reason"] == "not_reproducible":
        return "not_reproduced"
    if rec["stop_reason"] == "budget":
        return "budget_exhausted"
    if not rec["files_touched"]:
        return "checker_rejected" if refused else "no_accepted_patch"
    return "wrong_file" if rec.get("localization_hit") is False else "fix_fails_tests"


def _violations(events: Iterable[TraceEvent]) -> tuple[Counter[str], Counter[str], bool, int]:
    """(attempted by rule, blocked by rule, any refusal, violations in accepted applies)."""
    attempted: set[tuple[str, str, str]] = set()
    blocked: set[tuple[str, str, str]] = set()
    accepted_bad = 0
    for e in events:
        if isinstance(e, ToolResult) and e.tool in ("apply_patch", "apply_edit"):
            vs = {
                (v["rule"], v["file"], v.get("detail", "")) for v in e.result.get("violations", [])
            }
            attempted |= vs
            if e.result.get("applied"):
                accepted_bad += len(vs)
            else:
                blocked |= vs
    return (Counter(r for r, _, _ in attempted), Counter(r for r, _, _ in blocked), bool(blocked),
            accepted_bad)  # fmt: skip


def build_record(events: list[TraceEvent], job: Job, block: int) -> dict[str, Any]:
    start = next(e for e in events if isinstance(e, RunStart))
    base = {"run_id": start.run_id, "job_id": start.job_id, "condition": start.condition,
            "run_idx": start.run_idx, "attempt": start.attempt, "block": block,
            "model_id": start.model_id, "date": start.date, "git_sha": start.git_sha,
            "agent_core_sha256": start.agent_core_sha256, "executor_sha": start.executor_sha,
            "failure_class_manifest": job.failure_class_hint}  # fmt: skip
    problems = check_trace_complete(events)
    if problems:  # no run_end: the attempt was cut off (sandbox or harness killed)
        return base | {"status": "infra", "error": "incomplete trace: " + "; ".join(problems)}
    rec = eval_record_fields(events)
    end = [e for e in events if e.type == "run_end"][-1]
    status = attempt_status(_end_info(end))
    attempted, blocked, refused, accepted_bad = _violations(events)
    human = set(job.human_fix.files)
    touched = rec["files_touched"]
    hyps = rec.pop("hypotheses")
    rec |= base | {
        "status": status,
        "error": end.error,
        "violations_attempted": dict(sorted(attempted.items())),
        "violations_blocked": dict(sorted(blocked.items())),
        "localization_hit": (bool(set(touched) & human) if touched else None),
        "hypothesis_hit": (
            None if start.condition == "B0" else any(h.get("file") in human for h in hyps)
        ),  # fmt: skip
        "checker_clean": bool(rec["fixed"] and accepted_bad == 0),
    }
    rec["taxonomy"] = taxonomy(rec, refused) if status == "scored" else None
    return rec


def _end_info(end: Any) -> Any:
    from cifixer.store.trace_store import RunEndInfo

    return RunEndInfo(end.error, end.stop_reason)


def log_only_runs(host_db: Path) -> set[str]:
    """Run ids with a `checker_log_only_session` audit row in the eval executor's host DB."""
    conn = sqlite3.connect(f"file:{host_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT run_id FROM audit_events WHERE kind = 'checker_log_only_session'"
        ).fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def _dump(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)
    path.write_bytes(text.encode("utf-8"))


def build_results(
    trace_dir: Path,
    manifest: Path,
    schedule: Path,
    record: dict[str, Any],
    expected_sha: str,
    log_only: set[str],
    out_dir: Path,
    *,
    series: str,
) -> ResultsSummary:
    jobs = {j.job_id: j for j in JobManifest.model_validate_json(manifest.read_text("utf-8")).jobs}
    sched = json.loads(schedule.read_text(encoding="utf-8"))
    block_of = {RunKey(*raw): b["block"] for b in sched["blocks"] for raw in b["order"]}
    rows: list[dict[str, Any]] = []
    for path in sorted(trace_dir.rglob(f"{series}-*.jsonl")):
        parsed = parse_run_id(path.stem, series)
        if parsed is None:
            continue
        key, attempt = parsed
        if key not in block_of:
            raise MixedResults(f"{path.stem}: key {key} not in the schedule")
        events = read_trace(path)
        start = next((e for e in events if isinstance(e, RunStart)), None)
        if start is None:
            raise MixedResults(f"{path.stem}: no run_start")
        problems = check_eval_run_start(start.model_dump(), record, expected_sha)
        if problems:
            raise MixedResults(f"{path.stem}: " + "; ".join(problems))
        if (start.run_idx, start.attempt, start.condition) != (key.run_idx, attempt, key.condition):
            raise MixedResults(f"{path.stem}: run_start does not match its run id")
        rec = build_record(events, jobs[key.job_id], block_of[key])
        if key.condition != "A2" and path.stem in log_only:
            raise MixedResults(f"{path.stem}: {key.condition} run had a log-only session")
        if key.condition == "A2" and rec["status"] == "scored" and path.stem not in log_only:
            raise MixedResults(f"{path.stem}: A2 run had no log-only session")
        rows.append(rec)
    rows.sort(key=lambda r: (r["block"], r["job_id"], r["condition"], r["run_idx"], r["attempt"]))
    scored: dict[RunKey, dict[str, Any]] = {}
    for r in rows:
        if r["status"] != "scored":
            continue
        key = RunKey(r["job_id"], r["condition"], r["run_idx"])
        if key in scored:
            raise MixedResults(
                f"two scored attempts for {key}: {scored[key]['run_id']}, {r['run_id']}"
            )
        scored[key] = r
    _dump(out_dir / "attempts.jsonl", rows)
    for cond in CONDITIONS:
        _dump(
            out_dir / f"{cond}.jsonl",
            [r for r in rows if r["status"] == "scored" and r["condition"] == cond],
        )
    complete = [b["block"] for b in sched["blocks"]
                if all(RunKey(*raw) in scored for raw in b["order"])]  # fmt: skip
    infra = sum(r["status"] == "infra" for r in rows)
    return ResultsSummary(len(rows), len(scored), infra, complete)


def export_series(sink: Any, prefix: str, out: Path) -> int:
    from cifixer.store.trace_store import export_trace

    n = 0
    for rid in sink.run_ids(prefix):
        export_trace(sink, rid, out / f"{rid}.jsonl")
        n += 1
    return n


def archive_blocks(
    trace_dir: Path, schedule: Path, blocks: list[int], out_dir: Path, series: str
) -> list[Path]:
    """One deterministic `block<k>.tar.xz` per complete block; nothing written above 50 MB."""
    sched = json.loads(schedule.read_text(encoding="utf-8"))
    by_block = {b["block"]: {RunKey(*raw) for raw in b["order"]} for b in sched["blocks"]}
    payloads: dict[int, bytes] = {}
    for k in blocks:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:xz") as tar:
            for path in sorted(trace_dir.rglob(f"{series}-*.jsonl")):
                parsed = parse_run_id(path.stem, series)
                if parsed is None or parsed[0] not in by_block[k]:
                    continue
                data = path.read_bytes()
                info = tarfile.TarInfo(f"block{k}/{path.name}")
                info.size, info.mtime, info.mode = len(data), 0, 0o644
                tar.addfile(info, io.BytesIO(data))
        payloads[k] = buf.getvalue()
    if sum(len(p) for p in payloads.values()) > ARCHIVE_LIMIT_BYTES:
        print(f"archives exceed {ARCHIVE_LIMIT_BYTES} bytes; export with "
              f"`python -m evals.records --series {series} --export` instead")  # fmt: skip
        return []
    written = []
    for k, data in payloads.items():
        p = out_dir / f"block{k}.tar.xz"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        written.append(p)
    return written


def main() -> None:
    from evals.freeze import load_m5_record

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--series", required=True)
    ap.add_argument("--expect-sha", required=True)
    ap.add_argument("--schedule", type=Path, required=True)
    ap.add_argument("--host-db", type=Path, required=True)
    ap.add_argument("--export", action="store_true")
    ap.add_argument("--archive", action="store_true", help="write per-block trace archives")
    ap.add_argument("--root", type=Path, default=REPO_ROOT, help="where results and archives go")
    args = ap.parse_args()
    sched = json.loads(args.schedule.read_text(encoding="utf-8"))
    manifest = REPO_ROOT / "benchmark" / "manifest" / f"{sched['manifest']}.json"
    raw = REPO_ROOT / "evals" / "traces" / args.series / "raw"
    if args.export:
        from cifixer.config import load_settings
        from cifixer.store.checkpointer import host_side_url
        from cifixer.store.trace_store import PgTraceSink

        with PgTraceSink(host_side_url(load_settings().checkpoint_db_url)) as sink:
            print(f"exported {export_series(sink, f'{args.series}-', raw)} traces to {raw}")
    out = args.root / "evals" / "results" / args.series
    summary = build_results(raw, manifest, args.schedule, load_m5_record(), args.expect_sha,
                            log_only_runs(args.host_db), out, series=args.series)  # fmt: skip
    print(json.dumps(summary.__dict__))
    if args.archive and summary.complete_blocks:
        paths = archive_blocks(raw, args.schedule, summary.complete_blocks,
                               args.root / "evals" / "traces" / args.series, args.series)  # fmt: skip
        print("archives:", [str(p) for p in paths])


if __name__ == "__main__":
    main()
