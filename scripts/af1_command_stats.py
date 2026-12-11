"""AF1 evidence: exec command statistics over the scored M5 runs (read-only, prints only).

    python scripts/af1_command_stats.py [--conditions FULL A1] [--extract-dir DIR]

Extracts the committed trace archives (evals/traces/m5/block*.tar.xz) into a temp folder outside
the repo, keeps the runs listed as scored in evals/results/m5/<COND>.jsonl, and reads every
`tool_call` event with tool "exec". Two populations are reported:

- all exec: every exec tool_call in the trace;
- model-issued exec: exec calls whose call_id is `{node}-{n}-{tool call id}` (agent/tools.py),
  i.e. a command the model wrote. Code-issued execs are excluded: `reproduce-N` (the manifest's
  failing test, nodes/reproduce.py), `verify-N-R` (nodes/verify.py) and `patch-ctx-K`
  (code-loaded context reads, agent/patch_context.py).

Refused calls (G2 denials, patch exec limit) are counted: the model still chose them.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import tarfile
import tempfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ARCHIVES = sorted((REPO / "evals/traces/m5").glob("block*.tar.xz"))
RESULTS = REPO / "evals/results/m5"
CODE_ISSUED = re.compile(r"^(reproduce-\d+|verify-\d+-\d+|patch-ctx-\d+)$")


def scored_runs(cond: str) -> list[tuple[str, str]]:
    """(run_id, job_id) of every scored run of one condition."""
    lines = (RESULTS / f"{cond}.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(x) for x in lines if x.strip()]
    return [(r["run_id"], r["job_id"]) for r in rows if r["status"] == "scored"]


def extract(dest: Path) -> dict[str, Path]:
    traces: dict[str, Path] = {}
    for a in ARCHIVES:
        with tarfile.open(a, "r:xz") as tf:
            tf.extractall(dest / a.stem.split(".")[0], filter="data")
    for p in dest.rglob("*.jsonl"):
        if p.stem in traces:
            raise SystemExit(f"duplicate trace for {p.stem}")
        traces[p.stem] = p
    return traces


def exec_calls(path: Path) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    all_exec: list[tuple[str, ...]] = []
    model: list[tuple[str, ...]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e.get("type") != "tool_call" or e.get("tool") != "exec":
            continue
        argv = tuple(str(x) for x in (e.get("args") or {}).get("argv") or [])
        all_exec.append(argv)
        if not CODE_ISSUED.match(e["call_id"]):
            model.append(argv)
    return all_exec, model


def summarize(label: str, seqs: list[list[tuple[str, ...]]], jobs: list[str]) -> None:
    n = [len(s) for s in seqs]
    print(f"  [{label}]")
    print(
        f"    exec calls per run: mean {statistics.mean(n):.1f}, median {statistics.median(n):g},"
        f" min {min(n)}, max {max(n)}, total {sum(n)}"
    )
    progs = Counter(argv[0] if argv else "<empty>" for s in seqs for argv in s)
    print(f"    distinct programs (argv[0]): {len(progs)}")
    for prog, c in progs.most_common(8):
        print(f"      {prog:<12} {c}")
    distinct_argv = {argv for s in seqs for argv in s}
    print(f"    distinct argv lists: {len(distinct_argv)}")
    seq_count = Counter(tuple(s) for s in seqs)
    shared = sum(c for c in seq_count.values() if c > 1)
    groups = [c for c in seq_count.values() if c > 1]
    print(f"    distinct exec sequences: {len(seq_count)} of {len(seqs)} runs")
    print(
        f"    runs sharing their exact sequence with another run: {shared}"
        f" (group sizes: {sorted(groups, reverse=True)})"
    )
    for seq, c in seq_count.most_common():
        if c < 2:
            break
        who = sorted({j for j, s in zip(jobs, seqs, strict=True) if tuple(s) == seq})
        shown = [" ".join(a) for a in seq][:4]
        print(f"      x{c} {who}: {shown}{' ...' if len(seq) > 4 else ''}")
    empty = sorted({j for j, s in zip(jobs, seqs, strict=True) if not s})
    print(f"    runs with no exec in this population: {n.count(0)} {empty}")
    by_job: dict[str, set[tuple[tuple[str, ...], ...]]] = {}
    runs_per_job = Counter(jobs)
    for j, s in zip(jobs, seqs, strict=True):
        by_job.setdefault(j, set()).add(tuple(s))
    nonempty = [j for j in by_job if j not in empty]
    all_diff = [j for j in nonempty if len(by_job[j]) == runs_per_job[j]]
    print(
        f"    jobs (excluding no-exec jobs) whose repeats all used different sequences:"
        f" {len(all_diff)} of {len(nonempty)}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conditions", nargs="+", default=["FULL", "A1"])
    ap.add_argument("--extract-dir", type=Path, default=None)
    args = ap.parse_args()
    dest = args.extract_dir or Path(tempfile.mkdtemp(prefix="af1_m5_"))
    traces = extract(dest)
    print(f"archives: {', '.join(a.relative_to(REPO).as_posix() for a in ARCHIVES)}")
    print(f"extracted to: {dest} ({len(traces)} trace files)")
    for cond in args.conditions:
        runs = scored_runs(cond)
        missing = [i for i, _ in runs if i not in traces]
        if missing:
            raise SystemExit(f"{cond}: {len(missing)} scored runs have no trace: {missing[:3]}")
        pairs = [exec_calls(traces[i]) for i, _ in runs]
        jobs = [j for _, j in runs]
        print(f"\n{cond}: {len(runs)} scored runs (evals/results/m5/{cond}.jsonl)")
        summarize("all exec", [a for a, _ in pairs], jobs)
        summarize("model-issued exec", [m for _, m in pairs], jobs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
