"""M5 report tables (CLAUDE.md §1.8): every number in the eval report comes from here, computed
from the saved JSONL in `evals/results/<series>/` and the committed schedule.

    python -m evals.report_tables --results evals/results/m5 --schedule evals/m5/schedule.json \
        --out docs/eval_tables.md --json evals/m5_report.json

The analysis uses the largest prefix of complete blocks (SPEC §10.2).
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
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
        "llm_calls_mean": _r4(statistics.fmean(r["llm_calls"] for r in rs)) if rs else None,
        "cost_usd_per_job": COST_USD_PER_JOB,
        "wall_p50_s": percentile(walls, 50),
        "wall_p95_s": percentile(walls, 95),
    }


def report(results_dir: Path, schedule: Path, cost: Path | None = None) -> dict[str, Any]:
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
                           "taxonomy": {}, "infra": {}}  # fmt: skip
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
    out["cost_week"] = _cost_week(cost, out)
    return out


def _cost_week(cost: Path | None, rep: dict[str, Any]) -> dict[str, Any] | None:
    if cost is None or not cost.is_file():
        return None
    a = json.loads(cost.read_text(encoding="utf-8"))
    if any(a.get(k) is None for k in ("watts", "usd_per_kwh", "sessions_per_week")):
        return {"assumptions": a, "usd_per_week": None, "note": "assumptions not filled in"}
    p50 = rep["secondary"]["FULL"]["wall_p50_s"] or 0.0
    kwh = a["watts"] * p50 / 3600 / 1000 * a["sessions_per_week"]
    return {"assumptions": a, "api_usd_per_week": 0.0, "kwh_per_week": _r4(kwh),
            "usd_per_week": _r4(kwh * a["usd_per_kwh"])}  # fmt: skip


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
            "tokens_in_mean", "tokens_out_mean", "cost_usd_per_job", "wall_p50_s", "wall_p95_s"]  # fmt: skip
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
    cw = rep.get("cost_week")
    lines += ["", "## Cost per week\n",
              "API: $0 (NIM free tier). " + (f"Local compute: {json.dumps(cw)}" if cw else "Assumptions not provided.")]  # fmt: skip
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--schedule", type=Path, required=True)
    ap.add_argument("--cost", type=Path, default=None)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--json", type=Path, required=True)
    args = ap.parse_args()
    rep = report(args.results, args.schedule, args.cost)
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
