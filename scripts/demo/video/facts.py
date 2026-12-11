"""Facts from the live run's follower output (tail_trace.py lines), and the narration variant
choice that depends on them. Pure functions; no I/O except `read_narration`.

Follower line formats (scripts/demo/tail_trace.py -> cifixer.approval.run_view.format_event):
    #46   -> verify FAILED: original cmd pass=True, new suite failures: ...
    #74   -> verify PASSED
    #47 transition verify -> revise (test_failure) rev 0
    #78 transition request_approval -> INTERRUPT (fixed) rev 1
    #90   -> pr_url http://localhost:3000/cifixer/black-17/pulls/3
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from common import Abort

VERIFY = re.compile(r"->\s+verify (PASSED|FAILED)")
REVISE = re.compile(r"transition verify -> revise\b")
INTERRUPT = re.compile(r"transition request_approval -> INTERRUPT")
PR_URL = re.compile(r"->\s+pr_url\s+(\S+/pulls/(\d+))")
SEQ = re.compile(r"^#(\d+)\s")
OPEN_PR_COUNT = re.compile(r"^OPEN_PR_COUNT=(\d+)$")
MAX_REVISIONS = 3  # cifixer.agent.runner.MAX_REVISIONS (runner.py:58)


def parse_first_run(lines: list[str]) -> dict[str, Any]:
    """Facts from the R2.2 follower up to the first approval interrupt."""
    first_verify: str | None = None
    revisions = 0
    interrupted = False
    for ln in lines:
        m = VERIFY.search(ln)
        if m and first_verify is None:
            first_verify = m.group(1).lower()
        if REVISE.search(ln):
            revisions += 1
        if INTERRUPT.search(ln):
            interrupted = True
            break
    return {"first_verify": first_verify, "revisions": revisions, "interrupt1": interrupted}


def should_reject(revisions: int) -> bool:
    """R3.R: skip the reject when the revision cap is already used up (a reject at the cap ends
    the run as rejected, nodes/approval.py)."""
    return revisions < MAX_REVISIONS


def parse_resumed(lines: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"revisions": sum(1 for ln in lines if REVISE.search(ln)),
                           "interrupt": any(INTERRUPT.search(ln) for ln in lines)}  # fmt: skip
    for ln in lines:
        m = PR_URL.search(ln)
        if m:
            out["pr_url"], out["pr_number"] = m.group(1), int(m.group(2))
    return out


def open_pr_count(lines: list[str]) -> int:
    """The I5 shot's open_pr count: only from the one marked line "OPEN_PR_COUNT=<n>" (a missing
    line is an error, never read from whatever was printed last)."""
    hits = [m for ln in lines if (m := OPEN_PR_COUNT.match(ln.strip()))]
    if not hits:
        raise Abort("I5: OPEN_PR_COUNT line missing from the shot's output")
    if len(hits) > 1:
        raise Abort(f"I5: {len(hits)} OPEN_PR_COUNT lines in the shot's output")
    return int(hits[0].group(1))


def last_seq(lines: list[str]) -> int | None:
    seqs = [int(m.group(1)) for ln in lines if (m := SEQ.match(ln.strip()))]
    return max(seqs) if seqs else None


# --- narration variants ------------------------------------------------------------------

# narration.json: {"_select": "<prose>", "01_architecture": "...", "03_verify_failed": "...", ...}.
# A key NN_<group>_<variant> whose group is in SLOT_RULES (verify, approval) is one variant of slot
# NN_<group>, and SLOT_RULES picks the variant from facts. Any other key NN or NN_<name> is a plain
# section used as it is.
SLOT_RULES = {
    "verify": lambda f: {"failed": "failed", "passed": "passed"}[f["first_verify"]],
    "approval": lambda f: {"ran": "reject", "skipped_cap": "skip"}[f["reject"]],
}
VARIANT_KEY = re.compile(r"^(\d\d)_([a-z]+)_([a-z_]+)$")
PLAIN_KEY = re.compile(r"^\d\d(?:_[a-z][a-z_]*)?$")


def slots(narr: dict[str, Any]) -> list[str]:
    """Ordered slot ids: '01', '02', '03_verify', '03_approval', '04', ... (key order kept)."""
    out: list[str] = []
    for k in narr:
        if k.startswith("_"):
            continue
        m = VARIANT_KEY.match(k)
        if m and m.group(2) in SLOT_RULES:
            sid = f"{m.group(1)}_{m.group(2)}"
        elif PLAIN_KEY.match(k):
            sid = k
        else:
            raise ValueError(f"narration.json: unexpected key {k!r}")
        if sid not in out:
            out.append(sid)
    return out


def pick(narr: dict[str, Any], facts: dict[str, Any]) -> list[tuple[str, str, str]]:
    """[(slot id, chosen key, text)] in order. Raises if a slot's variant is missing."""
    picked = []
    for sid in slots(narr):
        if sid in narr:  # plain section
            picked.append((sid, sid, str(narr[sid])))
            continue
        group = sid.split("_", 1)[1]
        try:
            variant = SLOT_RULES[group](facts)
        except KeyError as exc:
            raise ValueError(f"facts.json lacks {exc} needed for slot {sid!r}") from exc
        key = f"{sid}_{variant}"
        if key not in narr:
            raise ValueError(f"narration.json: slot {sid!r} has no variant {key!r}")
        picked.append((sid, key, str(narr[key])))
    return picked


def read_narration(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
