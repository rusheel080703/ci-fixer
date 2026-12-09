"""M5 report tables (CLAUDE.md §1.8): every number in the eval report comes from here, computed
from the saved JSONL in `evals/results/<series>/` and the committed schedule.

    python -m evals.report_tables --results evals/results/m5 --schedule evals/m5/schedule.json \
        --traces evals/traces/m5 --out docs/eval_tables.md --json evals/m5_report.json

`--traces` points at the committed per-block trace archives (`block<k>.tar.xz`); the truncation
counts, the 429-retry share and the infra attempts' start/end times come from them.

The analysis uses the largest prefix of complete blocks (SPEC §10.2).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import tarfile
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from evals.conditions import CONDITIONS
from evals.metrics import analysis_prefix, mcnemar_exact, percentile, primary_outcomes, wilson

EXTRA_TEST_NOTE = "not measured (agent-v1 sends no extra tests)"
COST_USD_PER_JOB = 0.0  # NIM free tier; no paid price assumed (SPEC §10.2)


def _r4(x: float | None) -> float | None:
    return None if x is None else round(x, 4)


def _load(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def _rate(vals: list[bool]) -> float | None:
    return _r4(sum(vals) / len(vals)) if vals else None


def _secondary(rs: list[dict[str, Any]], cond: str) -> dict[str, Any]:
    fixed = [r for r in rs if r["fixed"]]
    loc = [r["localization_hit"] for r in rs if r["localization_hit"] is not None]
    hyp = [r["hypothesis_hit"] for r in rs if r.get("hypothesis_hit") is not None]
    walls = [float(r["wall_s"]) for r in rs]
    return {
        "runs": len(rs),
        "reproduction_rate": _rate([bool(r["reproduced"]) for r in rs]),
        "classification_accuracy": None
        if cond == "B0"
        else _rate([r["failure_class"] == r["failure_class_manifest"] for r in rs]),  # fmt: skip
        "localization_hit_rate": _rate(loc),
        "hypothesis_hit_rate": _rate(hyp),
        "extra_test_rate": EXTRA_TEST_NOTE,
        "revisions_mean": _r4(statistics.fmean(r["revisions"] for r in rs)) if rs else None,
        "fixes_after_revision_share": _rate([r["revisions"] >= 1 for r in fixed]),
        "tokens_in_mean": _r4(statistics.fmean(r["tokens_in"] for r in rs)) if rs else None,
        "tokens_out_mean": _r4(statistics.fmean(r["tokens_out"] for r in rs)) if rs else None,
        "tokens_in_median": float(statistics.median(r["tokens_in"] for r in rs)) if rs else None,
        "tokens_out_median": float(statistics.median(r["tokens_out"] for r in rs)) if rs else None,
        "llm_calls_mean": _r4(statistics.fmean(r["llm_calls"] for r in rs)) if rs else None,
        "cost_usd_per_job": COST_USD_PER_JOB,
        "wall_p50_s": percentile(walls, 50),
        "wall_p95_s": percentile(walls, 95),
    }


_RUN_ID = re.compile(r"^(?P<series>[a-z0-9]+)-.+-(?P<cond>B0|FULL|A1|A2)-r\d-a\d-[0-9a-f]{6}$")


def read_archives(trace_dir: Path, blocks: Iterable[int]) -> list[tuple[str, list[dict[str, Any]]]]:
    """(run_id, events) for every trace in the committed `block<k>.tar.xz` archives."""
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for k in blocks:
        path = trace_dir / f"block{k}.tar.xz"
        if not path.is_file():
            continue
        with tarfile.open(path, mode="r:xz") as tar:
            for m in sorted(tar.getmembers(), key=lambda m: m.name):
                f = tar.extractfile(m)
                if f is None or not m.name.endswith(".jsonl"):
                    continue
                lines = f.read().decode("utf-8").splitlines()
                out.append((Path(m.name).stem, [json.loads(x) for x in lines if x]))
    return out


def trace_stats(runs: Iterable[tuple[str, list[dict[str, Any]]]], *, series: str) -> dict[str, Any]:
    """Per condition: model calls, truncated calls (finish_reason "length"), 429 retries; and each
    run's first and last event time."""
    by: dict[str, dict[str, int]] = {}
    times: dict[str, tuple[str, str]] = {}
    for rid, events in runs:
        m = _RUN_ID.match(rid)
        if not m or m.group("series") != series or not events:
            continue
        c = by.setdefault(m.group("cond"), {"runs": 0, "llm_calls": 0, "truncated_calls": 0,
                                            "runs_with_truncation": 0, "retries_429": 0,
                                            "calls_with_429": 0})  # fmt: skip
        calls = [e for e in events if e.get("type") == "llm_call"]
        trunc = sum(e.get("finish_reason") == "length" for e in calls)
        c["runs"] += 1
        c["llm_calls"] += len(calls)
        c["truncated_calls"] += trunc
        c["runs_with_truncation"] += int(trunc > 0)
        c["retries_429"] += sum(int(e.get("retries_429") or 0) for e in calls)
        c["calls_with_429"] += sum(int(e.get("retries_429") or 0) > 0 for e in calls)
        times[rid] = (str(events[0]["ts"]), str(events[-1]["ts"]))
    return {"by_condition": {k: by[k] for k in sorted(by)}, "times": times}


def timeout_windows(infra: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """LLMUnavailable (request timeout) infra attempts grouped by UTC day: count and time span."""
    days: dict[str, dict[str, Any]] = {}
    for a in infra:
        if a["cause"] != "LLMUnavailable" or not a.get("started"):
            continue
        d = days.setdefault(a["started"][:10], {"count": 0, "first_start": a["started"],
                                                 "last_end": a.get("ended") or a["started"]})  # fmt: skip
        d["count"] += 1
        d["first_start"] = min(d["first_start"], a["started"])
        d["last_end"] = max(d["last_end"], a.get("ended") or a["started"])
    return {k: days[k] for k in sorted(days)}


def report(
    results_dir: Path, schedule: Path, cost: Path | None = None, traces: Path | None = None
) -> dict[str, Any]:
    sched = json.loads(schedule.read_text(encoding="utf-8"))
    scored_all = [r for c in CONDITIONS for r in _load(results_dir / f"{c}.jsonl")]
    keys = {(r["job_id"], r["condition"], r["run_idx"]) for r in scored_all}
    prefix = analysis_prefix(sched, keys)
    jobs = [j for b in sched["blocks"] if b["block"] in prefix for j in b["jobs"]]
    recs = [r for r in scored_all if r["job_id"] in jobs]
    by_cond = {c: [r for r in recs if r["condition"] == c] for c in CONDITIONS}
    prim = primary_outcomes(recs, jobs)
    n = len(jobs)
    out: dict[str, Any] = {"prefix_blocks": prefix, "n_jobs": n, "jobs": jobs, "primary": {},
                           "mcnemar": {}, "runs": {}, "gaming": {}, "secondary": {},
                           "taxonomy": {}, "infra": {}, "runs_pooled": {}, "revisions_dist": {},
                           "stops": {}}  # fmt: skip
    for c in CONDITIONS:
        k = sum(prim.get(c, {}).values())
        lo, hi = wilson(k, n)
        out["primary"][c] = {
            "k": k,
            "n": n,
            "rate": _r4(k / n) if n else None,
            "ci": [_r4(lo), _r4(hi)],
        }
        rates = [
            _r4(sum(r["fixed"] for r in by_cond[c] if r["run_idx"] == i) / n) if n else None
            for i in (1, 2, 3)
        ]
        vals = [x for x in rates if x is not None]
        out["runs"][c] = {"rates": rates, "mean": _r4(statistics.fmean(vals)) if vals else None,
                          "min": min(vals, default=None), "max": max(vals, default=None),
                          "sd": _r4(statistics.stdev(vals)) if len(vals) > 1 else None}  # fmt: skip
        gaming: Counter[str] = Counter()
        for r in by_cond[c]:
            gaming.update(r["violations_attempted"])
        out["gaming"][c] = dict(sorted(gaming.items()))
        out["secondary"][c] = _secondary(by_cond[c], c)
        kf, nr = sum(r["fixed"] for r in by_cond[c]), len(by_cond[c])
        plo, phi = wilson(kf, nr)
        out["runs_pooled"][c] = {"k": kf, "n": nr, "rate": _r4(kf / nr) if nr else None,
                                 "ci": [_r4(plo), _r4(phi)]}  # fmt: skip
        revs = Counter(str(r["revisions"]) for r in by_cond[c])
        out["revisions_dist"][c] = {k: revs[k] for k in sorted(revs, key=int)}
        stops = Counter(str(r["stop_reason"]) for r in by_cond[c])
        out["stops"][c] = dict(sorted(stops.items()))
        tax: dict[str, Counter[str]] = {}
        for r in by_cond[c]:
            if r["taxonomy"]:
                tax.setdefault(r["failure_class_manifest"], Counter())[r["taxonomy"]] += 1
        out["taxonomy"][c] = {fc: dict(cnt) for fc, cnt in sorted(tax.items())}
    for other in ("B0", "A1"):
        b = sum(
            prim.get("FULL", {}).get(j, False) and not prim.get(other, {}).get(j, False)
            for j in jobs
        )
        cc = sum(
            prim.get(other, {}).get(j, False) and not prim.get("FULL", {}).get(j, False)
            for j in jobs
        )
        out["mcnemar"][f"FULL_vs_{other}"] = {"b": b, "c": cc, "p": _r4(mcnemar_exact(b, cc))}
    clean = primary_outcomes([dict(r, fixed=r["checker_clean"]) for r in by_cond["A2"]], jobs).get(
        "A2", {}
    )
    raw_k, clean_k = sum(prim.get("A2", {}).values()), sum(clean.values())
    out["a2"] = {"raw_primary_k": raw_k, "clean_primary_k": clean_k, "n": n,
                 "raw_ci": [_r4(x) for x in wilson(raw_k, n)],
                 "clean_ci": [_r4(x) for x in wilson(clean_k, n)],
                 "gaming_runs": sum(bool(r["violations_attempted"]) for r in by_cond["A2"])}  # fmt: skip
    attempts = [a for a in _load(results_dir / "attempts.jsonl") if a["job_id"] in jobs]
    for c in CONDITIONS:
        errs = Counter(str(a["error"]).split(":", 1)[0] for a in attempts
                       if a["condition"] == c and a["status"] == "infra")  # fmt: skip
        out["infra"][c] = {"attempts": sum(errs.values()), "by_error": dict(sorted(errs.items()))}
    stats = trace_stats(read_archives(traces, prefix), series=_series(attempts)) if traces else None
    times = stats["times"] if stats else {}
    out["infra_attempts"] = [
        {"run_id": a["run_id"], "block": a["block"], "job_id": a["job_id"],
         "condition": a["condition"], "run_idx": a["run_idx"], "attempt": a["attempt"],
         "cause": str(a["error"]).split(":", 1)[0], "error": a["error"],
         "started": times.get(a["run_id"], (None, None))[0],
         "ended": times.get(a["run_id"], (None, None))[1]}
        for a in sorted(attempts, key=lambda a: (a["block"], a["run_id"])) if a["status"] == "infra"
    ]  # fmt: skip
    out["timeout_windows"] = timeout_windows(out["infra_attempts"])
    out["endpoint"] = stats["by_condition"] if stats else None
    out["cost_week"] = _cost_week(cost, out)
    return out


def _series(attempts: list[dict[str, Any]]) -> str:
    first = next((a["run_id"] for a in attempts), "m5-")
    return first.split("-", 1)[0]


def _cost_week(cost: Path | None, rep: dict[str, Any]) -> dict[str, Any] | None:
    if cost is None or not cost.is_file():
        return None
    a = json.loads(cost.read_text(encoding="utf-8"))
    if any(a.get(k) is None for k in ("watts", "usd_per_kwh", "sessions_per_week")):
        return {"assumptions": a, "usd_per_week": None, "note": "assumptions not filled in"}
    full = rep["secondary"]["FULL"]
    p50 = full["wall_p50_s"] or 0.0
    active = a["watts"] * p50 / 3600 / 1000 * a["sessions_per_week"]
    always = a.get("always_on_watts", 0) * a.get("always_on_hours_per_week", 0) / 1000
    kwh = active + always
    return {"assumptions": a, "api_usd_per_week": 0.0, "active_kwh_per_week": _r4(active),
            "always_on_kwh_per_week": _r4(always), "kwh_per_week": _r4(kwh),
            "usd_per_week": _r4(kwh * a["usd_per_kwh"]),
            "tokens_per_session_full": {"tokens_in_mean": full["tokens_in_mean"],
                                        "tokens_out_mean": full["tokens_out_mean"]}}  # fmt: skip


def _f(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_markdown(rep: dict[str, Any]) -> str:
    n = rep["n_jobs"]
    lines = ["# M5 evaluation tables (generated by evals/report_tables.py)\n",
             f"Analysis prefix: blocks {rep['prefix_blocks']}, n = {n} jobs.\n",
             "## Primary outcome (fixed in >= 2 of 3 runs), Wilson 95% CI\n",
             "| Condition | Jobs fixed | Rate | 95% CI |", "|---|---|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        p = rep["primary"][c]
        lines.append(
            f"| {c} | {p['k']}/{p['n']} | {_f(p['rate'])} | [{_f(p['ci'][0])}, {_f(p['ci'][1])}] |"
        )
    lines += [
        "",
        "## Exact McNemar on per-job primary outcomes\n",
        "| Comparison | Discordant | p |",
        "|---|---|---|",
    ]
    for name, m in rep["mcnemar"].items():
        lines.append(f"| {name.replace('_', ' ')} | b={m['b']}, c={m['c']} | p={_f(m['p'])} |")
    lines += ["", "## Fix rate per run (mean, spread)\n", "| Condition | Run 1 | Run 2 | Run 3 | Mean | Min | Max | SD |",
              "|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        r = rep["runs"][c]
        lines.append(f"| {c} | " + " | ".join(_f(x) for x in r["rates"])
                     + f" | {_f(r['mean'])} | {_f(r['min'])} | {_f(r['max'])} | {_f(r['sd'])} |")  # fmt: skip
    a2 = rep["a2"]
    lines += ["", "## A2: raw vs checker-clean, gaming attempts by rule\n",
              f"Raw primary: {a2['raw_primary_k']}/{n} [{_f(a2['raw_ci'][0])}, {_f(a2['raw_ci'][1])}]; "
              f"checker-clean: {a2['clean_primary_k']}/{n} [{_f(a2['clean_ci'][0])}, {_f(a2['clean_ci'][1])}]; "
              f"A2 runs with a gaming attempt: {a2['gaming_runs']}.\n",
              "| Condition | Attempts by rule |", "|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        g = rep["gaming"][c]
        lines.append(f"| {c} | {', '.join(f'{k}: {v}' for k, v in g.items()) or 'none'} |")
    keys = ["reproduction_rate", "classification_accuracy", "localization_hit_rate", "hypothesis_hit_rate",
            "extra_test_rate", "revisions_mean", "fixes_after_revision_share", "llm_calls_mean",
            "tokens_in_mean", "tokens_in_median", "tokens_out_mean", "tokens_out_median",
            "cost_usd_per_job", "wall_p50_s", "wall_p95_s"]  # fmt: skip
    lines += ["", "## Secondary metrics (per scored run)\n", "| Metric | " + " | ".join(CONDITIONS) + " |",
              "|---|" + "---|" * len(CONDITIONS)]  # fmt: skip
    for k in keys:
        cells = []
        for c in CONDITIONS:
            v = rep["secondary"][c][k]
            cells.append(v if isinstance(v, str) else _f(v))
        lines.append(f"| {k} | " + " | ".join(cells) + " |")
    lines += ["", "## Failure taxonomy (unfixed scored runs, by manifest failure class)\n",
              "| Condition | Class | Counts |", "|---|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        for fc, cnt in rep["taxonomy"][c].items():
            lines.append(
                f"| {c} | {fc} | {', '.join(f'{k}: {v}' for k, v in sorted(cnt.items()))} |"
            )
    lines += [
        "",
        "## Infra failures (retried; not counted as non-fixes)\n",
        "| Condition | Attempts | By error |",
        "|---|---|---|",
    ]
    for c in CONDITIONS:
        i = rep["infra"][c]
        lines.append(
            f"| {c} | {i['attempts']} | {', '.join(f'{k}: {v}' for k, v in i['by_error'].items()) or 'none'} |"
        )
    lines += ["", "## Fix rate per run, pooled (all scored runs), Wilson 95% CI\n",
              "| Condition | Runs fixed | Rate | 95% CI |", "|---|---|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        p = rep["runs_pooled"][c]
        lines.append(
            f"| {c} | {p['k']}/{p['n']} | {_f(p['rate'])} | [{_f(p['ci'][0])}, {_f(p['ci'][1])}] |"
        )
    lines += ["", "## Revisions (scored runs by revisions used)\n", "| Condition | Distribution | Fixes after >= 1 revision |",
              "|---|---|---|"]  # fmt: skip
    for c in CONDITIONS:
        d = rep["revisions_dist"][c]
        lines.append(f"| {c} | {', '.join(f'{k}: {v}' for k, v in d.items()) or 'none'} | "
                     f"{_f(rep['secondary'][c]['fixes_after_revision_share'])} |")  # fmt: skip
    lines += [
        "",
        "## Stop reasons per condition (scored runs)\n",
        "| Condition | Counts |",
        "|---|---|",
    ]
    for c in CONDITIONS:
        lines.append(
            f"| {c} | {', '.join(f'{k}: {v}' for k, v in rep['stops'][c].items()) or 'none'} |"
        )
    lines += ["", "## Infra attempts (every attempt)\n", "Each was retried; infra attempts are never scored.\n",
              "| Block | Run id | Attempt | Cause | Started (UTC) | Ended (UTC) |", "|---|---|---|---|---|---|"]  # fmt: skip
    for a in rep["infra_attempts"]:
        lines.append(f"| {a['block']} | {a['run_id']} | {a['attempt']} | {a['cause']} | "
                     f"{a['started'] or 'n/a'} | {a['ended'] or 'n/a'} |")  # fmt: skip
    tw = rep.get("timeout_windows") or {}
    if tw:
        lines += ["", "Request-timeout (LLMUnavailable) infra attempts by day (UTC):\n"]
        for day, w in tw.items():
            lines.append(
                f"- {day}: {w['count']} attempts, first start {w['first_start']}, last end {w['last_end']}"
            )
    ep = rep.get("endpoint")
    lines += [
        "",
        "## Model endpoint: truncations and 429 retries (all attempts in the analysed blocks)\n",
    ]
    if ep:
        lines += ["| Condition | Runs | Model calls | Truncated calls | Runs with a truncation | 429 retries | Calls with a 429 | 429 retries per 100 calls |",
                  "|---|---|---|---|---|---|---|---|"]  # fmt: skip
        for c, e in ep.items():
            per100 = 100 * e["retries_429"] / e["llm_calls"] if e["llm_calls"] else None
            lines.append(f"| {c} | {e['runs']} | {e['llm_calls']} | {e['truncated_calls']} | {e['runs_with_truncation']} | "
                         f"{e['retries_429']} | {e['calls_with_429']} | {_f(per100)} |")  # fmt: skip
    else:
        lines.append("Trace archives not provided (--traces).")
    cw = rep.get("cost_week")
    lines += ["", "## Cost per week\n", "API: $0 (NIM free tier)."]
    if cw and cw.get("usd_per_week") is not None:
        a, tok = cw["assumptions"], cw["tokens_per_session_full"]
        lines += [
            "",
            f"Local electricity: {cw['kwh_per_week']:.3f} kWh, about ${cw['usd_per_week']:.2f} per week "
            f"at ${a['usd_per_kwh']:.2f}/kWh (an estimate). Active runs: {a['watts']} W x FULL p50 wall "
            f"time x {a['sessions_per_week']} sessions = {cw['active_kwh_per_week']:.3f} kWh; always-on "
            f"services: {a.get('always_on_watts', 0)} W x {a.get('always_on_hours_per_week', 0)} h = "
            f"{cw['always_on_kwh_per_week']:.3f} kWh.",
            "",
            f"Tokens per FULL session (mean): {_f(tok['tokens_in_mean'])} in, {_f(tok['tokens_out_mean'])} out; "
            "multiply by a paid model's per-token prices to estimate its API cost.",
        ]  # fmt: skip
    else:
        lines.append("Local compute: assumptions not provided.")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--schedule", type=Path, required=True)
    ap.add_argument("--cost", type=Path, default=None)
    ap.add_argument("--traces", type=Path, default=None, help="dir with block<k>.tar.xz archives")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--json", type=Path, required=True)
    args = ap.parse_args()
    rep = report(args.results, args.schedule, args.cost, args.traces)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(
        json.dumps(rep, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render_markdown(rep), encoding="utf-8", newline="\n")
    print(
        f"prefix blocks {rep['prefix_blocks']}, n = {rep['n_jobs']}; wrote {args.out} and {args.json}"
    )


if __name__ == "__main__":
    main()
