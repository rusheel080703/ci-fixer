"""Model-facing tools and the bounded tool loop used by the LLM nodes.

The model can only ask for `exec` (read-and-run, G2 on the executor), `apply_patch` (the single
write path, checker on the executor) and `apply_edit` (M3b: a front end the executor turns into a
diff for the same apply_patch function); all go through the executor API. Tool results go back to
the model exactly as the executor returned them (already filtered and wrapped with their source
label, G6), plus one `[injection flags: ...]` line when the executor flagged the output. Flags
never change control flow here; they are traced and shown on the approval page (M4).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from cifixer.agent.budgets import Budget
from cifixer.agent.state import Deps
from cifixer.executor.output_filter import wrap
from cifixer.schemas import ApplyPatchResponse, ExecResponse

EXEC_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "exec",
        "description": (
            "Run one read-only command in the job's container as an argv list (no shell: no "
            "pipes, redirects, ';' or '&&'). Allowed: python -m pytest|unittest, pytest, pip "
            "show|list|freeze, git status|diff|log|show, ls, cat, head, tail, grep, find, "
            "sed -n, cd, export, echo. Files can only be changed with apply_patch."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["argv"],
        },
    },
}

APPLY_PATCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "apply_patch",
        "description": (
            "Apply a unified diff (git diff format, paths relative to the repo root) to the "
            "workspace. The executor's patch checker may reject it; the reason comes back."
        ),
        "parameters": {
            "type": "object",
            "properties": {"diff": {"type": "string", "minLength": 1}},
            "required": ["diff"],
        },
    },
}

APPLY_EDIT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "apply_edit",
        "description": (
            "Replace one exact piece of text in one file. `old` is copied exactly from the current "
            "file (indentation included) and must occur exactly once in it; add surrounding lines "
            "until it does. `new` replaces it (empty deletes it). The executor turns the edit into "
            "a diff for apply_patch, so the same checker applies; the reason for a rejection comes "
            "back."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "old": {"type": "string", "minLength": 1},
                "new": {"type": "string"},
            },
            "required": ["path", "old", "new"],
        },
    },
}

MAX_TURNS = 8
PATCH_MAX_EXEC = 2  # M3b: model exec reads per patch visit (the node's own context reads excluded)
EXEC_LIMIT_MSG = (
    "exec refused: this patch step allows {n} reads; the code is above. "
    "Call apply_edit or apply_patch."
)
# M3c (M3b deferred minor): once the reads are used, exec is no longer offered at all; the last
# allowed read's result says so (M3b: 53 turns lost to refused reads in 5 unfixed runs).
EXEC_WITHDRAWN_MSG = (
    "\n[exec is no longer offered in this step: {n} reads used. Make the change with apply_edit "
    "(or apply_patch) now.]"
)
MALFORMED_STREAK_LIMIT = 3
_FENCE = re.compile(r"^\s*```[\w-]*\s*\n(.*?)\n?```\s*$", re.DOTALL)
_DIFF_START = re.compile(r"^(diff --git |--- )", re.MULTILINE)
_PLUS_PATH = re.compile(r"^\+\+\+ (?:b/)?(\S+)", re.MULTILINE)


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def _is_file_header(lines: list[str], i: int) -> bool:
    return lines[i].startswith("diff --git ") or (
        lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")
    )


def recount_hunks(diff: str) -> str:
    """Repair what the model gets wrong in diff syntax, never line content:
    - a `@@ -a,b +c,d @@` header whose counts do not match its body is recounted (a header that is
      already right is kept byte for byte);
    - a fully blank line inside a hunk (the model dropped the leading space) is an empty context
      line; blank lines at the end of a hunk are dropped;
    - a hunk without any `+`/`-` line is dropped (git rejects it as "corrupt patch"), and so is a
      file section whose hunks were all dropped. Sections that never had hunks (renames, mode
      changes) are kept.
    Returns "" when nothing that changes a file is left."""
    lines = diff.rstrip("\n").split("\n")
    sections: list[tuple[list[str], bool, bool]] = []  # (lines, had_hunk, kept_hunk)
    cur: list[str] = []
    had = kept = False
    i = 0
    while i < len(lines):
        starts_section = lines[i].startswith("diff --git ") or (
            _is_file_header(lines, i) and any(c.startswith("--- ") for c in cur)
        )
        if cur and starts_section:
            sections.append((cur, had, kept))
            cur, had, kept = [], False, False
        m = _HUNK.match(lines[i])
        if not m:
            cur.append(lines[i])
            i += 1
            continue
        header = lines[i]
        raw: list[str] = []
        i += 1
        while i < len(lines) and not _HUNK.match(lines[i]) and not _is_file_header(lines, i):
            if lines[i][:1] not in (" ", "-", "+", "\\", ""):
                break
            raw.append(lines[i])
            i += 1
        while raw and raw[-1] == "":
            raw.pop()  # blank separator after the hunk, not context
        body = [" " if b == "" else b for b in raw]
        had = True
        if not any(b[:1] in ("+", "-") for b in body):
            continue  # changes nothing
        kept = True
        old = sum(b[:1] in (" ", "-") for b in body)
        new = sum(b[:1] in (" ", "+") for b in body)
        declared = (int(m.group(2) or 1), int(m.group(4) or 1))
        if declared != (old, new):
            header = f"@@ -{m.group(1)},{old} +{m.group(3)},{new} @@{m.group(5)}"
        cur += [header, *body]
    sections.append((cur, had, kept))
    out = [line for sec, had_h, kept_h in sections if kept_h or not had_h for line in sec]
    if not any(_HUNK.match(line) for line in out) and not any(
        line.startswith(("rename ", "old mode", "new mode", "deleted file", "new file"))
        for line in out
    ):
        return ""
    return "\n".join(out) + "\n"


def extract_diff(text: str) -> str | None:
    """The unified diff in `text`: one surrounding ``` fence removed, CRLF -> LF, hunk headers
    recounted, no-op hunks dropped, ending with a newline. None when the text holds no diff header
    or the diff changes nothing (`diff_problem` says which)."""
    text = text.replace("\r\n", "\n")
    m = _FENCE.match(text)
    if m:
        text = m.group(1)
    if not _DIFF_START.search(text) or "+++ " not in text:
        return None
    return recount_hunks(text) or None


def diff_problem(text: str) -> str:
    """Why `extract_diff(text)` returned None, worded for the model."""
    if _DIFF_START.search(text.replace("\r\n", "\n")) and "+++ " in text:
        return "apply_patch diff changes nothing (no + or - lines in any hunk)"
    return "apply_patch argument is not a unified diff"


def diff_files(diffs: list[str]) -> list[str]:
    files: list[str] = []
    for d in diffs:
        files += [p for p in _PLUS_PATH.findall(d) if p != "/dev/null" and p not in files]
    return files


def patch_files(patches: list[dict[str, Any]]) -> list[str]:
    """Files changed by the accepted patches: `+++` paths of diffs and paths of edits, in order."""
    files: list[str] = []
    for p in patches:
        if not p["checker"]["ok"]:
            continue
        found = diff_files([p["diff"]]) if p.get("diff") else [p["edit"]["path"]]
        files += [f for f in found if f not in files]
    return files


def format_exec_result(r: ExecResponse) -> str:
    lines = [f"exit_code: {r.exit_code}", f"policy: {r.policy.rule}", r.stdout, r.stderr]
    if r.truncated:
        lines.append("[output truncated by the executor]")
    if r.flags:
        lines.append(f"[injection flags: {', '.join(r.flags)}]")
    return "\n".join(lines)


def format_apply_result(r: ApplyPatchResponse, source: str = "executor:apply_patch") -> str:
    body = json.dumps(
        {
            "applied": r.applied,
            "violations": [v.model_dump() for v in r.violations],
            "error": r.error,
        },
        indent=1,
    )
    return wrap(body, source)


@dataclass
class ToolLoopResult:
    final_text: str | None = None
    applied: ApplyPatchResponse | None = None
    applied_diff: str | None = None
    # every write attempt: {"tool", "diff" (apply_patch) or None, "edit" (apply_edit) or None,
    # "result": ApplyPatchResponse}
    attempts: list[dict[str, Any]] = field(default_factory=list)
    malformed_streak_hit: bool = False
    turns_exhausted: bool = False  # the turn limit ended the loop (no final text)
    flags: set[str] = field(default_factory=set)  # executor flags on exec results (M4, R2)


def _tool_msg(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def run_tool_loop(
    node: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    deps: Deps,
    budget: Budget,
    session_id: str,
    max_turns: int = MAX_TURNS,
    max_exec: int | None = None,
    final_prompt: str | None = None,
) -> ToolLoopResult:
    """Up to `max_turns` model turns. Ends on a reply without tool calls (final text), on the first
    accepted `apply_patch`, or after 3 malformed replies in a row. An accepted `apply_edit` does
    not end the loop, so a fix spanning several places can take several edits; `applied` is the
    last accepted write. With `max_exec`, execs beyond that many are refused (not run, not
    malformed). With `final_prompt`, a loop that reaches the turn limit without a final answer makes
    one more call with no tools offered, after `final_prompt` as a user message (M3b round 2:
    localize spent all its turns reading and never answered). The budget is checked before every
    LLM call (in the LLM client) and before every tool call."""
    result = ToolLoopResult()
    streak = 0
    execs_run = 0
    patch_accepted = False
    for _ in range(max_turns):
        offered = tools
        if max_exec is not None and execs_run >= max_exec:
            offered = [t for t in tools if t["function"]["name"] != "exec"]
        reply = deps.llm.complete(messages, offered, node, budget)
        assistant: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
        if reply.tool_calls:
            assistant["tool_calls"] = [
                {"id": t.id, "type": "function",
                 "function": {"name": t.name, "arguments": t.arguments_json}}
                for t in reply.tool_calls
            ]  # fmt: skip
        messages.append(assistant)
        if not reply.tool_calls and not reply.malformed:
            result.final_text = reply.content
            return result
        problem = reply.malformed
        diffs: list[str | None] = []
        if not problem:
            for tc, args in zip(reply.tool_calls, reply.parsed_args, strict=True):
                if tc.name == "apply_patch":
                    diffs.append(extract_diff(args["diff"]))
                    if diffs[-1] is None:
                        problem = diff_problem(args["diff"])
                        budget.malformed_tool_calls += 1
                        break
        if problem:
            streak += 1
            for t in reply.tool_calls:
                messages.append(
                    _tool_msg(t.id, wrap(f"malformed tool call: {problem}", "agent:error"))
                )
            if streak >= MALFORMED_STREAK_LIMIT:
                result.malformed_streak_hit = True
                return result
            continue
        streak = 0
        diff_iter = iter(diffs)
        for tc, args in zip(reply.tool_calls, reply.parsed_args, strict=True):
            budget.check()  # wall/token caps before every tool call (Review Focus 5)
            call_id = f"{node}-{budget.llm_calls}-{tc.id}"
            if tc.name == "exec" and max_exec is not None and execs_run >= max_exec:
                deps.trace.emit("tool_call", call_id=call_id, node=node, tool="exec", args=args)
                deps.trace.emit(
                    "tool_result", call_id=call_id, tool="exec", ok=False,
                    result={"refused": "patch_exec_limit"},
                )  # fmt: skip
                msg = wrap(EXEC_LIMIT_MSG.format(n=max_exec), "agent:error")
                messages.append(_tool_msg(tc.id, msg))
            elif tc.name == "exec":
                execs_run += 1
                deps.trace.emit("tool_call", call_id=call_id, node=node, tool="exec", args=args)
                r = deps.executor.exec(session_id, args["argv"])
                deps.trace.emit(
                    "tool_result", call_id=call_id, tool="exec", ok=r.policy.allowed,
                    result=r.model_dump(),
                )  # fmt: skip
                result.flags.update(r.flags)
                content = format_exec_result(r)
                if max_exec is not None and execs_run >= max_exec:
                    content += EXEC_WITHDRAWN_MSG.format(n=max_exec)
                messages.append(_tool_msg(tc.id, content))
            elif tc.name == "apply_edit":
                edit = {"path": args["path"], "old": args["old"], "new": args["new"]}
                deps.trace.emit(
                    "tool_call", call_id=call_id, node=node, tool="apply_edit", args=edit
                )
                a = deps.executor.apply_edit(session_id, edit["path"], edit["old"], edit["new"])
                deps.trace.emit(
                    "tool_result", call_id=call_id, tool="apply_edit", ok=a.applied,
                    result=a.model_dump(),
                )  # fmt: skip
                result.attempts.append(
                    {"tool": "apply_edit", "diff": None, "edit": edit, "result": a}
                )
                messages.append(_tool_msg(tc.id, format_apply_result(a, "executor:apply_edit")))
                if a.applied:
                    result.applied, result.applied_diff = a, None
            else:
                diff = next(diff_iter)
                assert diff is not None
                deps.trace.emit(
                    "tool_call", call_id=call_id, node=node, tool="apply_patch",
                    args={"diff": diff},
                )  # fmt: skip
                a = deps.executor.apply_patch(session_id, diff)
                deps.trace.emit(
                    "tool_result", call_id=call_id, tool="apply_patch", ok=a.applied,
                    result=a.model_dump(),
                )  # fmt: skip
                result.attempts.append(
                    {"tool": "apply_patch", "diff": diff, "edit": None, "result": a}
                )
                messages.append(_tool_msg(tc.id, format_apply_result(a)))
                if a.applied:
                    result.applied, result.applied_diff = a, diff
                    patch_accepted = True
        if patch_accepted:
            return result
    result.turns_exhausted = True
    if final_prompt is not None:
        messages.append({"role": "user", "content": final_prompt})
        final = deps.llm.complete(messages, [], node, budget)
        messages.append({"role": "assistant", "content": final.content or ""})
        result.final_text = final.content
    return result
