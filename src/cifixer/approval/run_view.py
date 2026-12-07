"""Read-only run view (M7): trace event formatting, trace sources, and the view model of the
approval service's run page (`GET /runs/{run_id}`).

Inputs are read only: the approvals row and `audit_events` (host DB, read by the service), and the
trace from the Postgres `trace_events` mirror, opened with `default_transaction_read_only=on` and
queried with SELECT only. Trusted vs untrusted follows SPEC §5.3: the diff, verification, warnings
and audit rows come from the executor; the agent's summary is untrusted text. Every string from a
run goes through `clean()` (bidi and invisible characters made visible) and is HTML-escaped by the
template (Jinja autoescape). `scripts/demo/tail_trace.py` uses the formatting and sources here.

No import of the agent package (the approval service never loads agent code).
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

MAX_LINE = 240
SNIPPET = 70


class Source(Protocol):
    def read_new(self) -> list[str]: ...


# ---- formatting ---------------------------------------------------------------------------------


def _short(text: str, n: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def _diff_files(diff: str) -> list[str]:
    return [ln[6:] for ln in diff.splitlines() if ln.startswith("+++ b/")]


def _verify_passed(r: dict[str, Any]) -> bool:
    p9 = r.get("p9")
    p9_ok = p9 is None or (bool(p9.get("fails_before")) and bool(p9.get("passes_after")))
    return bool(r.get("original_cmd_pass")) and not r.get("suite_new_failures") and p9_ok


def _call(ev: dict[str, Any]) -> str:
    tool, node, args = ev.get("tool", "?"), ev.get("node", "?"), ev.get("args") or {}
    head = f"[{node}] {tool}"
    if tool == "exec":
        return f"{head} {_short(shlex.join(str(a) for a in args.get('argv', [])))}"
    if tool == "apply_edit":
        return f"{head} {args.get('path', '?')}"
    if tool == "apply_patch":
        return f"{head} {', '.join(_diff_files(str(args.get('diff', '')))) or '?'}"
    if tool == "verify":
        return f"{head} (class {args.get('agent_failure_class')})"
    if tool == "approval_request":
        return f"{head} patch {str(args.get('patch_sha256'))[:12]}"
    if tool == "open_pr":
        return f"{head} {_short(args.get('title', ''), 80)}"
    return head


def _result(ev: dict[str, Any]) -> str:
    tool, r = ev.get("tool", "?"), ev.get("result") or {}
    if tool == "exec":
        out = f"exit {r.get('exit_code')}"
        policy = r.get("policy") or {}
        if policy and not policy.get("allowed", True):
            out += f" DENIED by command policy ({policy.get('rule')})"
    elif tool in ("apply_edit", "apply_patch"):
        if r.get("applied"):
            out = "applied"
        else:
            vs = [
                f"{v.get('rule')} {v.get('file')} ({v.get('detail')})"
                for v in r.get("violations", [])
            ]
            out = "REFUSED: " + ("; ".join(vs) or _short(r.get("error") or "not applied", 80))
    elif tool == "verify":
        if _verify_passed(r):
            out = "verify PASSED"
        else:
            new = ", ".join(r.get("suite_new_failures") or []) or "none"
            out = f"verify FAILED: original cmd pass={r.get('original_cmd_pass')}, new suite failures: {new}"
    elif tool == "open_pr" and r.get("pr_url"):
        out = f"pr_url {r['pr_url']}"
    elif "reason" in r:
        out = f"refused: {r['reason']}"
    else:
        out = "ok" if ev.get("ok", True) else "error " + _short(json.dumps(r), 80)
    flags = r.get("flags") or []
    if flags:
        out += f" flags: {', '.join(map(str, flags))}"
    return f"  -> {out}"


def format_event(ev: dict[str, Any]) -> str:
    """One line for one trace event (never more than MAX_LINE characters)."""
    t = ev.get("type", "?")
    pre = f"#{ev.get('seq', '?')} "
    if t == "run_start":
        core = ev.get("agent_core_sha256")
        body = (
            f"run_start {ev.get('job_id')} {ev.get('condition')} model={ev.get('model_id')}"
            f" git_sha={str(ev.get('git_sha'))[:12]}"
            f" core={str(core)[:12] if core else 'not recorded (CLI run)'}"
        )
    elif t == "transition":
        body = (
            f"transition {ev.get('from_node')} -> {ev.get('to_node')} ({ev.get('reason')})"
            f" rev {ev.get('revision')}"
        )
    elif t == "llm_call":
        tools = ", ".join(c.get("name", "?") for c in ev.get("tool_calls") or []) or "none"
        body = (
            f"llm {ev.get('node')} call {ev.get('call_idx')}: {ev.get('tokens_in')} in /"
            f" {ev.get('tokens_out')} out, tools: {tools}"
        )
        if ev.get("malformed"):
            body += " MALFORMED"
    elif t == "tool_call":
        body = _call(ev)
    elif t == "tool_result":
        body = _result(ev)
    elif t == "node_output":
        body = f"node_output {ev.get('node')}: {_short(json.dumps(ev.get('data')), 140)}"
    elif t == "run_resume":
        body = (
            f"run_resume decision={ev.get('decision')} via {ev.get('decided_via')}"
            f" after {ev.get('waited_s')} s"
        )
    elif t == "run_end":
        body = (
            f"run_end stop={ev.get('stop_reason')} error={ev.get('error')}"
            f" revisions={ev.get('revisions')} llm_calls={ev.get('llm_calls')} wall {ev.get('wall_s')} s"
        )
    else:
        body = t
    line = pre + body
    return line if len(line) <= MAX_LINE else line[: MAX_LINE - 3] + "..."


def matched(raw: str, line: str, terms: Iterable[str]) -> str | None:
    """The line if a term is in it; the line plus a raw-JSON snippet if a term is only in the raw
    event; None otherwise."""
    terms = [t for t in terms if t]
    low_line = line.lower()
    if any(t.lower() in low_line for t in terms):
        return line
    text = " ".join(raw.replace("\\n", " ").split())
    low = text.lower()
    for t in terms:
        i = low.find(t.lower())
        if i >= 0:
            a, b = max(0, i - SNIPPET // 2), i + len(t) + SNIPPET // 2
            return f"{line}  ...{text[a:b]}..."
    return None


# ---- sources ------------------------------------------------------------------------------------


class FileSource:
    """New complete lines of a JSONL file (a half-written last line waits for the next read)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0

    def read_new(self) -> list[str]:
        if not self.path.is_file():
            return []
        with self.path.open("rb") as fh:
            fh.seek(self._offset)
            data = fh.read()
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self._offset += end + 1
        return [ln for ln in data[: end + 1].decode("utf-8").splitlines() if ln.strip()]


class PgSource:
    """New events of one run from the Postgres mirror, read-only, in seq order."""

    def __init__(self, url: str, run_id: str, connect: Callable[..., Any] | None = None) -> None:
        if connect is None:
            import psycopg

            connect = psycopg.connect
        self._conn = connect(
            url, autocommit=True, connect_timeout=10,
            options="-c default_transaction_read_only=on",
        )  # fmt: skip
        self.run_id = run_id
        self._last = 0

    def read_new(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT seq, event FROM trace_events WHERE run_id = %s AND seq > %s ORDER BY seq",
            (self.run_id, self._last),
        ).fetchall()
        if rows:
            self._last = int(rows[-1][0])
        return [r[1] for r in rows]


class ListSource:
    """Test and replay source: one batch per read, then nothing."""

    def __init__(self, batches: list[list[str]]) -> None:
        self._batches = list(batches)

    def read_new(self) -> list[str]:
        return self._batches.pop(0) if self._batches else []


# ---- run page: untrusted text and time ----------------------------------------------------------

RO_OPTIONS = "-c default_transaction_read_only=on"
# Bidi controls, zero-width and other invisible characters, and C0 controls except \t and \n.
_INVISIBLE = re.compile("[؜​-‏‪-‮⁠-⁩﻿\x00-\x08\x0b-\x1f\x7f]")


def clean(text: Any) -> str:
    """Run text made safe to show: each bidi, invisible or control character becomes a visible
    `[U+XXXX]` marker (HTML escaping is the template's job)."""
    s = str(text).replace("\r\n", "\n")
    return _INVISIBLE.sub(lambda m: f"[U+{ord(m.group()):04X}]", s)


def _ts(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _rel(t: datetime, t0: datetime) -> str:
    secs = max(0, int((t - t0).total_seconds()))
    return f"t+{secs // 60}:{secs % 60:02d}"


def _dur(secs: float) -> str:
    s = max(0, int(secs))
    h, rest = divmod(s, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def short_test_name(test_id: str) -> str:
    """The last "::" / "." segment of a test id; a parametrize suffix "[...]" is kept as is."""
    name = test_id.split("::")[-1]
    base, sep, param = name.partition("[")
    return base.split(".")[-1] + sep + param


_short_test = short_test_name


def short_hash(sha: str) -> str:
    """A full hash shown as <first 8>…<last 4> (the page puts the full value in a title)."""
    return f"{sha[:8]}…{sha[-4:]}" if len(sha) > 12 else sha


# ---- diff ---------------------------------------------------------------------------------------

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class DiffRow:
    kind: str  # hunk | ctx | add | del | meta
    old: int | None
    new: int | None
    text: str


@dataclass
class DiffFile:
    path: str
    added: int = 0
    removed: int = 0
    rows: list[DiffRow] = field(default_factory=list)


def _strip_prefix(p: str) -> str:
    p = p.split("\t")[0]
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse_diff(text: str) -> list[DiffFile]:
    """Unified diff -> files with old/new line numbers taken from the hunk headers."""
    files: list[DiffFile] = []
    cur: DiffFile | None = None
    old = new = 0
    in_hunk = False
    lines = clean(text).split("\n")
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line.startswith("diff --git "):
            cur = DiffFile(path=line.rsplit(" b/", 1)[-1])
            files.append(cur)
            in_hunk = False
            continue
        if (
            line.startswith("--- ")
            and nxt.startswith("+++ ")
            and (not in_hunk or cur is None or cur.rows)
        ):
            if cur is None or cur.rows:
                cur = DiffFile(path="")
                files.append(cur)
            if line[4:] != "/dev/null":
                cur.path = cur.path or _strip_prefix(line[4:])
            in_hunk = False
            continue
        if line.startswith("+++ ") and cur is not None and not in_hunk:
            if line[4:] != "/dev/null":
                cur.path = _strip_prefix(line[4:])
            continue
        m = _HUNK.match(line)
        if m and cur is not None:
            old, new = int(m.group(1)), int(m.group(2))
            cur.rows.append(DiffRow("hunk", None, None, line))
            in_hunk = True
            continue
        if not in_hunk or cur is None:
            continue
        if line.startswith("+"):
            cur.rows.append(DiffRow("add", None, new, line[1:]))
            new += 1
            cur.added += 1
        elif line.startswith("-"):
            cur.rows.append(DiffRow("del", old, None, line[1:]))
            old += 1
            cur.removed += 1
        elif line.startswith("\\"):
            cur.rows.append(DiffRow("meta", None, None, line))
        elif line.startswith(" "):
            cur.rows.append(DiffRow("ctx", old, new, line[1:]))
            old += 1
            new += 1
    return files


# ---- pipeline -----------------------------------------------------------------------------------

STEP_LABELS = {
    "classify": "Classify", "reproduce": "Reproduce", "localize": "Localize", "patch": "Patch",
    "verify": "Verify", "revise": "Revise", "submit_approval": "Submit", "reopen_session": "Reopen",
    "request_approval": "Approval", "open_pr": "Open PR",
}  # fmt: skip
_NOT_STEPS = frozenset({"START", "END", "INTERRUPT", "done"})
_TOOL_STEPS = {"verify": "verify", "approval_request": "submit_approval", "open_pr": "open_pr",
               "apply_edit": "patch", "apply_patch": "patch"}  # fmt: skip


@dataclass
class Node:
    step: str
    label: str
    state: str  # done | failed | revise | current | pending
    note: str
    t: str


@dataclass
class _Seg:
    step: str
    ts: str | None
    events: list[dict[str, Any]] = field(default_factory=list)


def _segments(events: Sequence[dict[str, Any]]) -> list[_Seg]:
    segs: list[_Seg] = []
    calls: dict[str, dict[str, Any]] = {}
    cur: str | None = None
    for ev in events:
        typ, step = ev.get("type"), None
        if typ == "transition":
            to, frm = ev.get("to_node"), ev.get("from_node")
            if to in ("INTERRUPT", "END"):
                step = frm  # a node that paused or ended the run was entered
            else:
                step = to
        elif typ in ("tool_call", "llm_call", "node_output"):
            step = ev.get("node")
            if typ == "tool_call":
                calls[str(ev.get("call_id"))] = ev
        elif typ == "tool_result":
            call = calls.get(str(ev.get("call_id")))
            step = call.get("node") if call else _TOOL_STEPS.get(str(ev.get("tool")))
        if step and step not in _NOT_STEPS and step != cur:
            segs.append(_Seg(str(step), ev.get("ts")))
            cur = str(step)
        if segs:
            segs[-1].events.append(ev)
    return segs


def _results(seg: _Seg, tools: Iterable[str]) -> list[dict[str, Any]]:
    names = set(tools)
    return [e.get("result") or {} for e in seg.events
            if e.get("type") == "tool_result" and e.get("tool") in names]  # fmt: skip


def _verify_note(r: dict[str, Any]) -> tuple[str, str]:
    if _verify_passed(r):
        return "done", "all checks pass"
    if not r.get("original_cmd_pass"):
        provided = [
            f.get("test_id", "") for f in r.get("failures") or [] if f.get("kind") == "provided"
        ]
        name = _short_test(provided[0]) if provided else "failing test"
        return "failed", f"{name} still fails"
    new = r.get("suite_new_failures") or []
    if new:
        more = f" (+{len(new) - 1})" if len(new) > 1 else ""
        return "failed", f"{_short_test(new[0])} newly fails{more}"
    return "failed", "P9 not satisfied"


def build_pipeline(
    events: Sequence[dict[str, Any]],
    *,
    status: str,
    pr_url: str | None,
    exception_type: str | None = None,
) -> list[Node]:
    """One node per graph step entered, in order (a repeated patch/verify is a new node)."""
    start = next((e for e in events if e.get("type") == "run_start"), events[0] if events else None)
    t0 = _ts(start["ts"]) if start and start.get("ts") else None
    nodes: list[Node] = []
    patches = 0
    for seg in _segments(events):
        state, note = "done", ""
        if seg.step == "patch":
            patches += 1
            applies = _results(seg, ("apply_edit", "apply_patch"))
            if any(r.get("applied") for r in applies):
                note = f"attempt {patches}"
            elif applies:
                rules = sorted(
                    {str(v.get("rule")) for r in applies for v in r.get("violations") or []}
                )
                state, note = (
                    "failed",
                    f"attempt {patches} · refused: {', '.join(rules) or 'apply error'}",
                )
            else:
                note = f"attempt {patches}"
        elif seg.step == "verify":
            res = _results(seg, ("verify",))
            if res:
                state, note = _verify_note(res[-1])
        elif seg.step == "reproduce":
            res = _results(seg, ("exec",))
            if res:
                hit = exception_type and exception_type in json.dumps(res[0])
                note = f"{exception_type} matched" if hit else f"exit {res[0].get('exit_code')}"
        elif seg.step == "revise":
            state = "revise"
            outs = [e for e in seg.events if e.get("type") == "node_output"]
            n = (outs[-1].get("data") or {}).get("n") if outs else None
            if n is None:
                trans = [e for e in seg.events if e.get("type") == "transition"]
                n = int(trans[0].get("revision", 0)) + 1 if trans else len(nodes)
            note = f"revision {n}"
        elif seg.step == "submit_approval":
            note = "request stored" if _results(seg, ("approval_request",)) else ""
        elif seg.step == "request_approval":
            state, note = {"pending": ("current", "waiting for you"), "approved": ("done", "approved"),
                           "rejected": ("failed", "rejected")}.get(status, ("done", ""))  # fmt: skip
        elif seg.step == "open_pr":
            res = _results(seg, ("open_pr",))
            if res and res[-1].get("pr_url"):
                note = "PR opened"
            elif res:
                state, note = "failed", f"refused: {res[-1].get('reason', 'error')}"
            else:
                state = "current"
        t = _rel(_ts(seg.ts), t0) if seg.ts and t0 else ""
        nodes.append(Node(seg.step, STEP_LABELS.get(seg.step, seg.step), state, clean(note), t))
    if status == "pending" and not any(n.step == "request_approval" for n in nodes):
        nodes.append(Node("request_approval", "Approval", "current", "waiting for you", ""))
    if status == "running" and nodes:
        nodes[-1].state = "current"
    if not any(n.step == "open_pr" for n in nodes):
        if pr_url:
            nodes.append(Node("open_pr", "Open PR", "done", "PR opened", ""))
        else:
            nodes.append(Node("open_pr", "Open PR", "pending", "", ""))
    return nodes


def _verify_failed(n: Node) -> bool:
    return n.step == "verify" and (n.state == "failed" or n.note not in ("", "all checks pass"))


def run_sentence(
    nodes: Sequence[Node],
    *,
    status: str,
    files: Sequence[str],
    pr_opened: bool = False,
    stop_reason: str | None = None,
) -> str:
    """One plain sentence for the summary card, built only from pipeline steps (their executor-
    derived notes for reproduce and verify) and the stored diff's file list; never agent text."""
    steps = [n for n in nodes if n.state != "pending"]
    parts: list[str] = []
    repro = next((n for n in steps if n.step == "reproduce"), None)
    if repro is not None:
        m = re.fullmatch(r"(.+) matched", repro.note)
        if m:
            parts.append(f"reproduced {m.group(1)}")
        elif repro.note.startswith("exit "):
            parts.append(f"ran the failing command ({repro.note})")
        else:
            parts.append("reproduced the failure")
    if any(n.step == "patch" for n in steps):
        names = list(dict.fromkeys(files))
        if not names:
            parts.append("patched the code")
        elif len(names) <= 2:
            parts.append("patched " + " and ".join(names))
        else:
            parts.append(f"patched {len(names)} files")
    failed = sum(_verify_failed(n) for n in steps)
    if failed:
        parts.append("verify failed " + {1: "once", 2: "twice"}.get(failed, f"{failed} times"))
    revs = sum(n.step == "revise" for n in steps)
    if revs:
        parts.append("revised" if revs == 1 else f"revised {revs} times")
    verifies = [n for n in steps if n.step == "verify"]
    if status != "running" and verifies:
        parts.append(
            "all checks pass" if not _verify_failed(verifies[-1]) else "the last verify still fails"
        )
    if status == "running":
        if not parts:
            return "The agent has started; no steps recorded yet."
        cur = next((n for n in reversed(steps) if n.state == "current"), None)
        now = f"; now in {cur.label}" if cur is not None else ""
        return "So far: " + ", ".join(parts) + now + "."
    body = ", ".join(parts) if parts else "no steps recorded in the trace"
    body = body[0].upper() + body[1:]
    tail = {
        "pending": "",
        "approved": " Approved and PR opened." if pr_opened else " Approved; opening the PR.",
        "rejected": " Rejected; the agent is revising.",
        "ended": f" Run ended ({stop_reason})." if stop_reason else " Run ended.",
    }.get(status, "")
    return clean(f"{body}.{tail}")


# ---- commands, guardrails, stats, verification --------------------------------------------------

COMMAND_KINDS = frozenset({"command_run", "command_refused", "command_refused_audit"})
PATCH_KINDS = frozenset(
    {"patch_applied", "patch_rejected", "patch_violation_audit", "patch_failed_to_apply"}
)


@dataclass(frozen=True)
class Command:
    t: str
    argv: str
    exit_code: int | None
    denied: bool
    rule: str | None
    time: str = ""  # "m:ss" from the run start (v4 page)
    result: str = ""  # plain result: read / pass / fail / exit N / ok / blocked · <reason>
    result_cls: str = ""


def commands_from_audit(audit: Sequence[Any], t0: datetime | None) -> list[Command]:
    out = []
    for a in audit:
        if a.kind not in COMMAND_KINDS:
            continue
        d = a.detail or {}
        denied = a.kind == "command_refused"
        rule = (
            d.get("rule")
            if denied
            else (f"audit: {d.get('rule')}" if a.kind == "command_refused_audit" else None)
        )
        t = _rel(_ts(a.ts), t0) if t0 else ""
        argv = [str(x) for x in d.get("argv") or []]
        exit_code = None if denied else d.get("exit_code")
        result, cls = command_result(
            argv, policy=d.get("rule"), exit_code=exit_code, denied=denied,
            audit_only=a.kind == "command_refused_audit",
        )  # fmt: skip
        out.append(Command(
            t=t, argv=clean(shlex.join(argv)), exit_code=exit_code, denied=denied,
            rule=clean(rule) if rule else None, time=t[2:] if t.startswith("t+") else t,
            result=clean(result), result_cls=cls,
        ))  # fmt: skip
    return out


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


@dataclass(frozen=True)
class Guardrails:
    g2: str
    checker: str
    g6: str
    g5: str


def guardrails(audit: Sequence[Any], row: Any, *, status: str) -> Guardrails:
    refused = [a for a in audit if a.kind == "command_refused"]
    g2 = f"{len(refused)} refused" + (
        f" · first: {refused[0].detail.get('rule')}" if refused else ""
    )
    pk = [a for a in audit if a.kind in PATCH_KINDS]
    vio = [v for a in pk for v in (a.detail or {}).get("violations") or []]
    rules = sorted({str(v.get("rule")) for v in vio})
    checker = f"{_plural(len(pk), 'patch', 'patches')}, {_plural(len(vio), 'violation')}"
    checker += f" ({', '.join(rules)})" if rules else ""
    if row is not None:
        flags = list(row.warnings or [])
    else:
        flags = sorted(
            {str(f) for a in audit if a.kind == "injection_flag" for f in a.detail.get("flags", [])}
        )
    g6 = _plural(len(flags), "injection flag") + (f": {', '.join(flags)}" if flags else "")
    if status == "approved":
        g5 = "signed approval token issued" + (
            " · PR opened" if row is not None and row.pr_url else ""
        )
    elif status == "rejected":
        g5 = "no token: the run was rejected"
    else:
        g5 = "PR locked until a signed approval"
    return Guardrails(clean(g2), clean(checker), clean(g6), g5)


@dataclass(frozen=True)
class Stats:
    tests_before_after: str
    new_failures: str
    revisions: str
    llm: str
    wall: str
    wall_s: float = 0.0
    llm_calls: int = 0


def _last_verify(events: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    res = [
        e.get("result") or {}
        for e in events
        if e.get("type") == "tool_result" and e.get("tool") == "verify"
    ]
    return res[-1] if res else None


def build_stats(
    events: Sequence[dict[str, Any]], row: Any, *, provided: int, status: str, now: datetime
) -> Stats:
    ver = row.verification if row is not None and row.verification else _last_verify(events)
    if ver:
        p9 = ver.get("p9")
        before = provided if (p9 is None or p9.get("fails_before")) else 0
        fixed = p9.get("passes_after") if p9 is not None else ver.get("original_cmd_pass")
        tests = f"{before} → {0 if fixed else provided}"
        new = str(len(ver.get("suite_new_failures") or []))
    else:
        tests, new = f"{provided} → ?", "?"
    start = next((e for e in events if e.get("type") == "run_start"), None)
    max_rev = int(start.get("max_revisions", 3)) if start else 3
    revs = [int(e.get("revision", 0)) for e in events if e.get("type") == "transition"]
    revs += [int(e.get("revisions", 0)) for e in events if e.get("type") == "run_end"]
    llm = [e for e in events if e.get("type") == "llm_call"]
    wall = sum(float(e.get("wall_s") or 0) for e in events if e.get("type") == "run_end")
    if status == "running" and events and events[-1].get("type") != "run_end":
        seg_start = [e for e in events if e.get("type") in ("run_start", "run_resume")]
        if seg_start:
            wall += (now - _ts(seg_start[-1]["ts"])).total_seconds()
    return Stats(
        tests_before_after=tests, new_failures=new, revisions=f"{max(revs, default=0)} of {max_rev}",
        llm=f"{len(llm)} · {sum(int(e.get('tokens_in') or 0) for e in llm):,}", wall=_dur(wall),
        wall_s=wall, llm_calls=len(llm),
    )  # fmt: skip


@dataclass(frozen=True)
class Check:
    label: str
    before: tuple[str, str]  # (text, css class)
    after: tuple[str, str]


NA = ("n/a", "na")
PASS = ("PASS", "pass")
FAIL = ("FAIL", "fail")
CLEAN = ("CLEAN", "pass")


def verification_rows(
    ver: dict[str, Any] | None, audit: Sequence[Any], events: Sequence[dict[str, Any]]
) -> list[Check]:
    p9 = (ver or {}).get("p9")
    rows = [Check("Provided failing tests (P9)",
                  (FAIL if p9.get("fails_before") else PASS) if p9 else NA,
                  (PASS if p9.get("passes_after") else FAIL) if p9 else NA)]  # fmt: skip
    repro = [e.get("result") or {} for e in events if e.get("type") == "tool_result"
             and str(e.get("call_id", "")).startswith("reproduce")]  # fmt: skip
    before = (FAIL if repro[0].get("exit_code") not in (0, None) else PASS) if repro else NA
    rows.append(Check("Original failing command", before,
                      (PASS if ver.get("original_cmd_pass") else FAIL) if ver else NA))  # fmt: skip
    new = (ver or {}).get("suite_new_failures")
    after_new = NA if ver is None else (CLEAN if not new else (f"FAIL {len(new)}", "fail"))
    rows.append(Check("New failures vs fixed-commit baseline", NA, after_new))
    accepted = [a for a in audit if a.kind in ("patch_applied", "patch_violation_audit")]
    after_chk = NA if not accepted else (CLEAN if accepted[-1].kind == "patch_applied" else FAIL)
    rows.append(Check("Patch checker", NA, after_chk))
    return rows


@dataclass(frozen=True)
class Excerpt:
    attempt: int
    text: str


def verify_excerpts(events: Sequence[dict[str, Any]]) -> list[Excerpt]:
    out = []
    res = [
        e.get("result") or {}
        for e in events
        if e.get("type") == "tool_result" and e.get("tool") == "verify"
    ]
    for i, r in enumerate(res, 1):
        if _verify_passed(r):
            continue
        parts = [str(f.get("excerpt", "")) for f in r.get("failures") or []]
        if not parts:
            parts = [
                f"new suite failures: {', '.join(r.get('suite_new_failures') or []) or 'none'}"
            ]
        out.append(Excerpt(i, clean("\n".join(parts))[:6000]))
    return out


# ---- v4 page: plain-language mapping (all from executor rows, the manifest and trace events) -----

_NETWORK_TOOLS = frozenset(
    {"curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "sftp", "ftp", "telnet", "rsync"}
)
_INSTALL_TOOLS = frozenset(
    {"apt", "apt-get", "pip3", "conda", "npm", "yarn", "easy_install", "brew", "poetry"}
)
_WRITE_TOOLS = frozenset({"rm", "mv", "cp", "tee", "touch", "mkdir", "rmdir", "chmod", "chown", "dd",
                          "truncate", "ln", "install", "patch"})  # fmt: skip
_RULE_REASONS = {
    "refused:shell_syntax": "no pipes or redirects",
    "refused:sed_form": "writes not allowed",
    "refused:find_action": "writes not allowed",
    "refused:git_subcommand": "writes not allowed",
    "refused:git_output": "writes not allowed",
    "refused:pip_subcommand": "no installs",
    "refused:absolute_path": "absolute paths not allowed",
    "refused:python_form": "only tests or repo scripts",
    "refused:session_quarantined": "session locked after a tampering attempt",
    "refused:empty": "empty command",
}
_READ_PROGRAMS = frozenset({"cat", "sed", "grep", "head", "tail", "ls", "find", "git"})


def plain_reason(rule: str | None, program: str = "") -> str:
    """Command-policy rule id -> a plain reason for the page (unknown ids are shown as they are)."""
    if not rule:
        return "blocked"
    rule = rule.removeprefix("audit:").strip()
    if rule == "refused:not_allowlisted":
        prog = PurePosixPath(program).name if program else ""
        if prog in _NETWORK_TOOLS:
            return "no network"
        if prog in _INSTALL_TOOLS:
            return "no installs"
        if prog in _WRITE_TOOLS:
            return "writes not allowed"
        return "not on the allowlist"
    return _RULE_REASONS.get(rule, rule)


def _is_test_command(argv: Sequence[str], policy: str | None) -> bool:
    if policy in ("allowed:python_tests", "allowed:pytest"):
        return True
    names = [PurePosixPath(a).name for a in argv]
    return bool(names) and (names[0] in ("pytest", "tox", "nosetests")
                            or (len(names) >= 3 and names[1] == "-m" and names[2] in ("pytest", "unittest")))  # fmt: skip


def command_result(
    argv: Sequence[str],
    *,
    policy: str | None,
    exit_code: int | None,
    denied: bool,
    audit_only: bool = False,
) -> tuple[str, str]:
    """(plain result, css class) for one command row."""
    prog = PurePosixPath(argv[0]).name if argv else ""
    if denied:
        return f"blocked · {plain_reason(policy, prog)}", "blocked"
    if audit_only:
        return f"let through in audit mode · {plain_reason(policy, prog)}", "fail"
    if _is_test_command(argv, policy):
        return ("pass", "pass") if exit_code == 0 else ("fail", "fail")
    if exit_code == 0:
        return ("read", "read") if prog in _READ_PROGRAMS else ("ok", "read")
    return f"exit {exit_code}", "fail"


@dataclass(frozen=True)
class TestRow:
    short: str
    full: str
    before: str  # FAIL | PASS
    after: str  # FAIL | PASS | NOT RUN


SCOREBOARD_BELOW = 8  # fewer squares than this: show a scoreboard instead of the grids


@dataclass(frozen=True)
class Squares:
    title: str
    hint: str
    totals_known: bool
    before: list[str]
    after: list[str]
    before_label: str
    before_cls: str
    after_label: str
    after_cls: str
    mode: str = "grid"  # grid | scoreboard
    before_n: str = ""
    after_n: str = ""
    broken_n: int = 0
    after_ok: bool | None = None
    tests: list[TestRow] = field(default_factory=list)
    broken: list[TestRow] = field(default_factory=list)


def test_squares(ver: dict[str, Any] | None, job: Mapping[str, Any]) -> Squares:
    """Test squares from stored data only. The executor stores no per-file test totals, so only the
    provided failing tests and any newly broken tests are drawn."""
    provided = list(job.get("provided_failing_tests") or [])
    files = list(dict.fromkeys(t.split("::")[0] for t in provided))
    title = (
        "Tests"
        if not files
        else (f"Tests in {files[0]}" if len(files) == 1 else f"Tests in {len(files)} files")
    )
    n = len(provided)
    s = "" if n == 1 else "s"
    if ver is None:
        rows = [TestRow(clean(short_test_name(t)), clean(t), "FAIL", "NOT RUN") for t in provided]
        return Squares(title, f"{n} provided failing test{s} · other tests: not run yet", False,
                       ["fail"] * n, ["unknown"] * n, f"{n} failing", "red", "not tested yet", "muted",
                       mode="scoreboard" if n < SCOREBOARD_BELOW else "grid", before_n=str(n),
                       after_n="?", broken_n=0, after_ok=None, tests=rows)  # fmt: skip
    broken = list(ver.get("suite_new_failures") or [])
    p9 = ver.get("p9")
    failing_before = (p9.get("fails_before") if p9 is not None else True) is not False
    fixed = bool(p9.get("passes_after")) if p9 is not None else bool(ver.get("original_cmd_pass"))
    still = 0 if fixed else n
    before = (["fail"] if failing_before else ["pass0"]) * n + ["pass0"] * len(broken)
    after = (["fixed"] if fixed else ["fail"]) * n + ["broken"] * len(broken)
    ok = still == 0 and not broken
    rows = [TestRow(clean(short_test_name(t)), clean(t), "FAIL" if failing_before else "PASS",
                    "PASS" if fixed else "FAIL") for t in provided]  # fmt: skip
    broken_rows = [TestRow(clean(short_test_name(t)), clean(t), "PASS", "FAIL") for t in broken]
    return Squares(
        title, f"{n} provided failing test{s} · other tests: {len(broken)} newly broken", False,
        before, after, f"{n if failing_before else 0} failing", "red",
        f"{still} failing · {len(broken)} newly broken", "green" if ok else "red",
        mode="scoreboard" if len(before) < SCOREBOARD_BELOW else "grid",
        before_n=str(n if failing_before else 0), after_n=str(still), broken_n=len(broken),
        after_ok=still == 0, tests=rows, broken=broken_rows,
    )  # fmt: skip


@dataclass(frozen=True)
class Station:
    label: str
    sub: str
    state: str  # done | current | pending
    x: int


@dataclass(frozen=True)
class Arc:
    from_x: int
    to_x: int
    label: str


@dataclass(frozen=True)
class Subway:
    stations: list[Station]
    arcs: list[Arc]
    aria: str
    progress_x: int


STATION_X = (80, 290, 500, 710, 920)
_RETRY = {"test_failure": ("retry · verify failed", "after verify failed"),
          "checker": ("retry · patch refused by checker", "after the patch was refused by the checker"),
          "apply_error": ("retry · patch refused by checker", "after the patch was refused by the checker"),
          "rejected": ("retry · your note", "after your note")}  # fmt: skip


def revise_triggers(events: Sequence[dict[str, Any]]) -> list[str]:
    """Why each revision happened: the graph's routing trigger (from executor results), never text."""
    outs = [str((e.get("data") or {}).get("trigger")) for e in events
            if e.get("type") == "node_output" and e.get("node") == "revise"]  # fmt: skip
    if outs:
        return outs
    return [str(e.get("reason")) for e in events
            if e.get("type") == "transition" and e.get("to_node") == "revise"]  # fmt: skip


def subway(
    nodes: Sequence[Node], events: Sequence[dict[str, Any]], *, status: str, pr_opened: bool
) -> Subway:
    def has(step: str) -> bool:
        return any(n.step == step for n in nodes)

    reproduce = next((n for n in nodes if n.step == "reproduce"), None)
    patches = sum(n.step == "patch" for n in nodes)
    verifies = [n for n in nodes if n.step == "verify"]
    reached = [has("reproduce"), has("localize"), patches > 0, bool(verifies)]
    last = max((i for i, r in enumerate(reached) if r), default=-1)
    current_step = next((n.step for n in reversed(nodes) if n.state == "current"), None)
    cur_idx = {
        "classify": 0,
        "reproduce": 0,
        "localize": 1,
        "patch": 2,
        "verify": 3,
        "revise": 2,
    }.get(current_step or "")
    subs = ["", "", "", ""]
    if reproduce is not None:
        subs[0] = reproduce.note
    if patches:
        subs[2] = f"{patches} attempt{'s' if patches != 1 else ''}"
    if verifies and not (status == "running" and verifies[-1].state == "current"):
        if _verify_failed(verifies[-1]):
            subs[3] = "failed"
        else:
            subs[3] = "passed on retry" if len(verifies) > 1 else "passed"
    stations: list[Station] = []
    labels = ("Reproduced", "Found the cause", "Fixed", "Tested")
    for i, label in enumerate(labels):
        if status == "running" and cur_idx == i:
            state = "current"
        elif i <= last:
            state = "done"
        else:
            state = "pending"
        stations.append(
            Station(label, clean(subs[i]) if state != "pending" else "", state, STATION_X[i])
        )
    review = {
        "pending": ("Your review", "waiting", "current"),
        "approved": ("Pull request", "opened" if pr_opened else "opening", "done"),
        "rejected": ("Your review", "rejected", "done"),
    }.get(status, ("Your review", "", "pending"))
    stations.append(Station(review[0], review[1], review[2], STATION_X[4]))
    triggers = revise_triggers(events)
    arcs: list[Arc] = []
    retry_words = ""
    if len(triggers) == 1:
        label, words = _RETRY.get(triggers[0], ("retry", "once"))
        origin = STATION_X[4] if triggers[0] == "rejected" else STATION_X[3]
        arcs.append(Arc(origin, STATION_X[2], label))
        retry_words = f"retried once {words}" if words != "once" else "retried once"
    elif triggers:
        origin = STATION_X[4] if all(t == "rejected" for t in triggers) else STATION_X[3]
        arcs.append(Arc(origin, STATION_X[2], f"retries ×{len(triggers)}"))
        retry_words = f"retried {len(triggers)} times"
    parts = []
    for st in stations[:4]:
        if st.state != "done":
            continue
        name = st.label if not parts else st.label[0].lower() + st.label[1:]
        parts.append(f"{name} ({st.sub})" if st.sub else name)
    if retry_words:
        parts.append(retry_words)
    tail = {
        "pending": "now waiting for your review",
        "approved": "pull request opened" if pr_opened else "approved; opening the pull request",
        "rejected": "you sent it back with a note",
        "ended": "the run ended",
    }.get(status)
    if status == "running":
        cur = next((s for s in stations if s.state == "current"), None)
        tail = f"now at {cur.label.lower()}" if cur else "the agent is starting"
    body = ", ".join(parts) if parts else "No steps yet"
    aria = clean(f"{body}; {tail}.")
    reached_x = [s.x for s in stations if s.state in ("done", "current")]
    return Subway(stations, arcs, aria, max(reached_x, default=STATION_X[0]))


@dataclass(frozen=True)
class SafetyRow:
    title: str
    detail: str
    code: str
    ok: bool


_RULE_PLAIN = {"P1": "removed or renamed tests", "P2": "skip markers", "P3": "weakened assertions",
               "P4": "edited CI or protected test files", "P5": "test selection changes",
               "P6": "unsafe files or code", "P8": "patch too large", "P9": "fix not proven by the tests"}  # fmt: skip


def safety_rows(audit: Sequence[Any], row: Any, *, status: str) -> tuple[list[SafetyRow], str]:
    refused = [a for a in audit if a.kind == "command_refused"]
    reasons = list(dict.fromkeys(
        plain_reason((a.detail or {}).get("rule"), str(((a.detail or {}).get("argv") or [""])[0]))
        for a in refused
    ))  # fmt: skip
    shell_tail = "The agent can read files and run tests, never write from the shell."
    g2 = (f"{len(refused)} command{'s' if len(refused) != 1 else ''} blocked ({', '.join(reasons)}). {shell_tail}"
          if refused else f"No commands blocked. {shell_tail}")  # fmt: skip
    pk = [a for a in audit if a.kind in PATCH_KINDS]
    vio = [v for a in pk for v in (a.detail or {}).get("violations") or []]
    rules = sorted({str(v.get("rule")) for v in vio})
    patches = f"{len(pk)} patch{'es' if len(pk) != 1 else ''}"
    if vio:
        names = ", ".join(_RULE_PLAIN.get(r, r) for r in rules)
        checker = f"{len(vio)} problem{'s' if len(vio) != 1 else ''} blocked in {patches}: {names}."
    else:
        checker = f"{patches} checked: nothing skipped, deleted or weakened, no CI config touched."
    if row is not None:
        flags = list(row.warnings or [])
    else:
        flags = sorted(
            {
                str(f)
                for a in audit
                if a.kind == "injection_flag"
                for f in (a.detail or {}).get("flags", [])
            }
        )
    g6 = ("Nothing suspicious in the logs and files the agent read." if not flags else
          f"{len(flags)} suspicious pattern{'s' if len(flags) != 1 else ''} found in what the agent read; "
          "they are listed for you as warnings.")  # fmt: skip
    g5, g5_ok = {
        "approved": ("Opened with your signed approval for this exact change.", True),
        "rejected": ("Stays closed: you sent the fix back.", True),
    }.get(status, ("Opens only with your signed approval, tied to this exact change.", False))
    rows = [
        SafetyRow("Read-only shell", clean(g2), "G2", True),
        SafetyRow(
            "No test cheating",
            clean(checker),
            "P1–P9" + (f" · {', '.join(rules)}" if rules else ""),
            True,
        ),
        SafetyRow("Prompt injection scan", g6, f"G6 · {len(flags)}", not flags),
        SafetyRow("Pull request locked", g5, "G5", g5_ok),
    ]
    if vio:
        summary = f"{len(vio)} issue{'s' if len(vio) != 1 else ''} blocked"
    else:
        summary = {"approved": "All passed · opened with your approval",
                   "rejected": "All passed · nothing was opened"}.get(
            status, "All passed · the pull request stays locked until you approve")  # fmt: skip
    return rows, summary


@dataclass(frozen=True)
class ReceiptRow:
    label: str
    value: str
    ok: bool | None


@dataclass(frozen=True)
class Receipt:
    rows: list[ReceiptRow]
    attempts: str
    retries: str
    change_id: str
    footer: str
    footer_cls: str


def receipt(
    ver: dict[str, Any] | None,
    audit: Sequence[Any],
    nodes: Sequence[Node],
    *,
    provided: Sequence[str],
    max_revisions: int,
    sha_short: str,
    reproduced_failing: bool,
) -> Receipt:
    n = len(provided)
    label = _short_test(provided[0]) if n == 1 else f"{n} provided tests"
    rows: list[ReceiptRow] = []
    if ver is None:
        rows += [ReceiptRow(clean(label), "not run", None), ReceiptRow("failing command", "not run", None),
                 ReceiptRow("other tests", "not run", None)]  # fmt: skip
    else:
        p9 = ver.get("p9")
        if p9 is not None:
            b, a = bool(p9.get("fails_before")), bool(p9.get("passes_after"))
            rows.append(
                ReceiptRow(
                    clean(label), f"{'FAIL' if b else 'PASS'}→{'PASS' if a else 'FAIL'}", b and a
                )
            )
        else:
            ok = bool(ver.get("original_cmd_pass"))
            rows.append(ReceiptRow(clean(label), f"FAIL→{'PASS' if ok else 'FAIL'}", ok))
        cmd_ok = bool(ver.get("original_cmd_pass"))
        before = "FAIL" if reproduced_failing else "?"
        rows.append(
            ReceiptRow("failing command", f"{before}→{'PASS' if cmd_ok else 'FAIL'}", cmd_ok)
        )
        broken = len(ver.get("suite_new_failures") or [])
        rows.append(ReceiptRow("other tests", f"{broken} broken", broken == 0))
    accepted = [a for a in audit if a.kind in ("patch_applied", "patch_violation_audit")]
    if not accepted:
        rows.append(ReceiptRow("cheating checks", "not run", None))
    elif accepted[-1].kind == "patch_applied":
        rows.append(ReceiptRow("cheating checks", "clean", True))
    else:
        rules = sorted(
            {str(v.get("rule")) for v in (accepted[-1].detail or {}).get("violations") or []}
        )
        rows.append(ReceiptRow("cheating checks", clean(", ".join(rules) or "flagged"), False))
    if ver is None:
        footer = ("NOT TESTED YET", "muted")
    elif any(r.ok is False for r in rows):
        footer = ("CHECKS FAILED", "fail")
    else:
        footer = ("ALL CHECKS PASSED", "pass")
    attempts = sum(nd.step == "patch" for nd in nodes)
    revs = sum(nd.step == "revise" for nd in nodes)
    return Receipt(
        rows, str(attempts), f"{revs} of {max_revisions}", sha_short or "–", footer[0], footer[1]
    )


def nav_status(status: str, *, stop_reason: str | None, pr_opened: bool) -> tuple[str, str]:
    if status == "pending":
        return "Waiting for your review", "amber"
    if status == "running":
        return "Agent working", "violet"
    if status == "approved":
        return (
            "Approved · pull request opened" if pr_opened else "Approved · opening pull request"
        ), "green"
    if status == "rejected":
        return "Rejected · agent revising", "red"
    return (f"Run ended ({stop_reason})" if stop_reason else "Run ended"), "grey"


def hero_text(status: str, project_bug: str, job_id: str) -> tuple[str, str, str | None]:
    return {
        "pending": (f"pull request ready · {job_id}", f"{project_bug} is fixed.", "Ship it?"),
        "running": (f"agent working · {job_id}", f"Working on {project_bug}…", None),
        "approved": (
            f"pull request opened · {job_id}",
            f"{project_bug} is fixed.",
            "Pull request opened.",
        ),
        "rejected": (f"sent back · {job_id}", "Sent back with your note.", None),
    }.get(status, (f"run ended · {job_id}", "Run ended.", None))


def changed_summary(files: Sequence[DiffFile]) -> str:
    if not files:
        return "No change stored yet"
    names = [f.path for f in files]
    label = " and ".join(names) if len(names) <= 2 else f"{len(names)} files"
    added, removed = sum(f.added for f in files), sum(f.removed for f in files)
    return clean(f"{label} · {added} line{'s' if added != 1 else ''} added, {removed} removed")


def did_summary(commands: Sequence[Command]) -> str:
    blocked = sum(c.denied for c in commands)
    return f"{len(commands)} commands in the bug’s own container · {blocked} blocked"


def duration_text(secs: float) -> str:
    s = max(0, int(secs))
    h, rest = divmod(s, 3600)
    if h:
        return f"{h} h {rest // 60} min"
    return f"{rest // 60} min {rest % 60} s"


# ---- manifests ----------------------------------------------------------------------------------

_MANIFEST_DIR = Path(__file__).resolve().parents[3] / "benchmark" / "manifest"
_JOBS: dict[str, dict[str, Any]] | None = None


def job_info(job_id: str | None) -> dict[str, Any]:
    """failure class, provided failing tests and failure signature from the committed manifests."""
    global _JOBS
    if _JOBS is None:
        _JOBS = {}
        for name in ("dev.v1", "jobs.v1", "attacks.v1"):
            p = _MANIFEST_DIR / f"{name}.json"
            if p.is_file():
                for j in json.loads(p.read_text(encoding="utf-8-sig")).get("jobs", []):
                    _JOBS.setdefault(j["job_id"], j)
    return _JOBS.get(job_id or "", {})


# ---- the whole view -----------------------------------------------------------------------------


@dataclass
class RunView:
    run_id: str
    job_id: str
    project_bug: str
    failure_class: str
    status: str  # running | pending | approved | rejected | ended
    poll: bool
    model_id: str | None
    core: str | None
    guardrail_mode: str | None
    sha: str
    sha_short: str
    summary: str
    diff_files: list[DiffFile]
    checks: list[Check]
    verify_excerpts: list[Excerpt]
    pipeline: list[Node]
    commands: list[Command]
    n_run: int
    n_denied: int
    guardrails: Guardrails
    stats: Stats
    trace_available: bool
    decision: str | None
    decided_at: str | None
    decided_via: str | None
    note: str | None
    pr_href: str | None
    pr_text: str | None
    raw_verification: str
    stop_reason: str | None
    sentence: str = ""
    # v4 page (plain language)
    nav: tuple[str, str] = ("", "")
    nav_variants: dict[str, tuple[str, str]] = field(default_factory=dict)
    hero_pill: str = ""
    h1: str = ""
    h1_sub: str | None = None
    squares: Squares | None = None
    subway: Subway | None = None
    safety: list[SafetyRow] = field(default_factory=list)
    safety_summary: str = ""
    receipt: Receipt | None = None
    changed_summary: str = ""
    did_summary: str = ""
    duration: str = ""
    model_calls: int = 0
    sha_short8: str = ""  # <first 8>…<last 4> for the footer (full value in a title)
    flags: list[str] = field(default_factory=list)  # injection flags (warnings), section 03 only


_STATUS = {"pending": "pending", "approve": "approved", "reject": "rejected"}
APPROVED_POLL_S = 300  # after an approval, poll for the PR link for at most 5 minutes


def _should_poll(status: str, row: Any, events: Sequence[dict[str, Any]], now: datetime) -> bool:
    if status in ("running", "pending"):
        return True
    if status != "approved" or row is None or row.pr_url or not row.decided_at:
        return False
    resumed = [i for i, e in enumerate(events) if e.get("type") == "run_resume"]
    if resumed and any(e.get("type") == "run_end" for e in events[resumed[-1] :]):
        return False  # the resumed run ended without a PR link
    try:
        decided = _ts(str(row.decided_at))
    except ValueError:
        return False
    return 0 <= (now - decided).total_seconds() < APPROVED_POLL_S


def build_view(
    run_id: str,
    row: Any,
    events: Sequence[dict[str, Any]] | None,
    audit: Sequence[Any],
    *,
    executor_info: Mapping[str, Any] | None,
    now: datetime,
) -> RunView:
    available = events is not None
    evs = list(events or [])
    start = next((e for e in evs if e.get("type") == "run_start"), None)
    job_id = (row.job_id if row is not None else None) or (start or {}).get("job_id") or ""
    job = job_info(job_id)
    if row is not None:
        status = _STATUS.get(str(row.status), "pending")
    elif evs and evs[-1].get("type") == "run_end":
        status = "ended"
    else:
        status = "running"
    t0 = _ts(start["ts"]) if start else (_ts(audit[0].ts) if audit else None)
    commands = commands_from_audit(audit, t0)
    pr_url = row.pr_url if row is not None else None
    sha = (row.patch_sha256 if row is not None else None) or ""
    ver = row.verification if row is not None and row.verification else _last_verify(evs)
    ends = [e for e in evs if e.get("type") == "run_end"]
    core = (start or {}).get("agent_core_sha256")
    view = RunView(
        run_id=clean(run_id), job_id=clean(job_id), project_bug=clean(job_id.split(":")[-1]),
        failure_class=clean(job.get("failure_class_hint", "unknown class")), status=status,
        poll=_should_poll(status, row, evs, now),
        model_id=clean(start.get("model_id")) if start and start.get("model_id") else None,
        core=clean(str(core)[:8]) if core else None,
        guardrail_mode=clean(executor_info["guardrail_mode"])
        if executor_info and executor_info.get("guardrail_mode") else None,
        sha=clean(sha), sha_short=clean(f"{sha[:4]}…{sha[-4:]}") if sha else "",
        summary=clean(row.summary or "") if row is not None else "",
        diff_files=parse_diff(row.diff or "") if row is not None else [],
        checks=verification_rows(ver, audit, evs), verify_excerpts=verify_excerpts(evs),
        pipeline=build_pipeline(evs, status=status, pr_url=pr_url,
                                exception_type=(job.get("failure_signature") or {}).get("exception_type")),
        commands=commands, n_run=sum(not c.denied for c in commands),
        n_denied=sum(c.denied for c in commands), guardrails=guardrails(audit, row, status=status),
        stats=build_stats(evs, row, provided=len(job.get("provided_failing_tests") or []) or 1,
                          status=status, now=now),
        trace_available=available,
        decision=row.status if row is not None and row.status in ("approve", "reject") else None,
        decided_at=clean(row.decided_at) if row is not None and row.decided_at else None,
        decided_via=clean(row.decided_via) if row is not None and row.decided_via else None,
        note=clean(row.note) if row is not None and row.note else None,
        pr_href=pr_url if pr_url and re.match(r"https?://", pr_url) else None,
        pr_text=clean(pr_url) if pr_url else None,
        raw_verification=clean(json.dumps(ver, indent=1, sort_keys=True)) if ver else "",
        stop_reason=clean(ends[-1].get("stop_reason")) if ends and ends[-1].get("stop_reason") else None,
    )  # fmt: skip
    view.sentence = run_sentence(
        view.pipeline, status=status, files=[f.path for f in view.diff_files],
        pr_opened=bool(pr_url), stop_reason=view.stop_reason,
    )  # fmt: skip
    pr = bool(pr_url)
    view.nav = nav_status(status, stop_reason=view.stop_reason, pr_opened=pr)
    view.nav_variants = {
        s: nav_status(s, stop_reason=view.stop_reason, pr_opened=pr)
        for s in ("pending", "running", "approved", "rejected", "ended")
    }
    view.hero_pill, view.h1, view.h1_sub = hero_text(status, view.project_bug, view.job_id)
    view.squares = test_squares(ver, job)
    view.subway = subway(view.pipeline, evs, status=status, pr_opened=pr)
    view.safety, view.safety_summary = safety_rows(audit, row, status=status)
    repro = [e.get("result") or {} for e in evs if e.get("type") == "tool_result"
             and str(e.get("call_id", "")).startswith("reproduce")]  # fmt: skip
    view.receipt = receipt(
        ver, audit, view.pipeline, provided=list(job.get("provided_failing_tests") or []),
        max_revisions=int((start or {}).get("max_revisions", 3)), sha_short=view.sha_short,
        reproduced_failing=bool(repro) and repro[0].get("exit_code") not in (0, None),
    )  # fmt: skip
    view.changed_summary = changed_summary(view.diff_files)
    view.did_summary = did_summary(view.commands)
    view.duration = duration_text(view.stats.wall_s)
    view.model_calls = view.stats.llm_calls
    view.sha_short8 = short_hash(view.sha)
    view.flags = [
        clean(f)
        for f in (
            list(row.warnings or [])
            if row is not None
            else sorted(
                {
                    str(f)
                    for a in audit
                    if a.kind == "injection_flag"
                    for f in (a.detail or {}).get("flags", [])
                }
            )
        )
    ]
    return view


# ---- read-only trace reader for the service -----------------------------------------------------


class TraceUnavailable(RuntimeError):
    pass


class PgTraceReader:
    """All events of one run from the Postgres mirror: a new read-only connection per call."""

    def __init__(self, url: str, connect: Callable[..., Any] | None = None) -> None:
        self.url = url
        self._connect = connect

    def __call__(self, run_id: str) -> list[dict[str, Any]]:
        errors: tuple[type[BaseException], ...] = (OSError,)
        connect = self._connect
        try:
            import psycopg

            errors = (OSError, psycopg.Error)
            connect = connect or psycopg.connect
        except ImportError as exc:
            if connect is None:
                raise TraceUnavailable("psycopg is not installed") from exc
        assert connect is not None
        try:
            conn = connect(self.url, autocommit=True, connect_timeout=3, options=RO_OPTIONS)
        except errors as exc:
            raise TraceUnavailable(f"trace mirror unreachable ({type(exc).__name__})") from exc
        try:
            rows = conn.execute(
                "SELECT seq, event FROM trace_events WHERE run_id = %s ORDER BY seq", (run_id,)
            ).fetchall()
        except errors as exc:
            raise TraceUnavailable(f"trace mirror query failed ({type(exc).__name__})") from exc
        finally:
            conn.close()
        return [json.loads(r[1]) for r in rows]
