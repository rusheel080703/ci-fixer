"""cifixer.approval.run_view (M7 run page): read-only view model built from the approvals row, the
trace (Postgres mirror) and audit_events. Fixture trace: tests/fixtures/demo/trace_excerpt.jsonl
(14 events from the committed M3c black-17 trace + 10 hand-made, see test_demo_tail_trace.py)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from cifixer.approval import run_view as rv
from cifixer.store.db import ApprovalRow, AuditEvent
from tests.conftest import REPO

FIXTURE = REPO / "tests" / "fixtures" / "demo" / "trace_excerpt.jsonl"
EVENTS = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
RUN = EVENTS[0]["run_id"]
T0 = datetime.fromisoformat(EVENTS[0]["ts"].replace("Z", "+00:00"))


def row(status: str = "pending", **kw: Any) -> ApprovalRow:
    base = dict(
        run_id=RUN, patch_sha256="33e73d00" + "0" * 48 + "c3d4e5f6", status=status, note=None,
        token=None, requested_at="2026-12-05T23:23:00+00:00", decided_at=None, decided_via=None,
        job_id="bugsinpy:black-17", diff="--- a/black.py\n+++ b/black.py\n@@ -1 +1 @@\n-a\n+b\n",
        summary="agent says <script>x</script>", warnings=[],
        verification={"original_cmd_pass": True, "suite_new_failures": [],
                      "p9": {"fails_before": True, "passes_after": True, "extra": {}}},
        notified_at=None, telegram_message_id=None, pr_url=None,
    )  # fmt: skip
    base.update(kw)
    return ApprovalRow(**base)


def audit(i: int, kind: str, detail: dict[str, Any], secs: int = 10) -> AuditEvent:
    ts = datetime.fromtimestamp(T0.timestamp() + secs, UTC).isoformat()
    return AuditEvent(i, ts, RUN, "executor", kind, detail)


# ---- diff parsing -------------------------------------------------------------------------------

DIFF = """diff --git a/black.py b/black.py
index 46c0907..2e6b064 100755
--- a/black.py
+++ b/black.py
@@ -607,4 +607,6 @@ def decode_bytes(src: bytes):
     srcbuf.seek(0)
-    lines = srcbuf.readlines()
+    lines = srcbuf.readlines()
+    if not lines:
+        return "", encoding, "\\n"
     newline = "\\r\\n"
\\ No newline at end of file
diff --git a/tests/x.py b/tests/x.py
--- a/tests/x.py
+++ b/tests/x.py
@@ -10 +10,2 @@
-old
+new
+more
"""


def test_parse_diff_line_numbers_from_hunk_headers() -> None:
    files = rv.parse_diff(DIFF)
    assert [f.path for f in files] == ["black.py", "tests/x.py"]
    a = files[0]
    assert (a.added, a.removed) == (3, 1)
    body = [(r.kind, r.old, r.new) for r in a.rows]
    assert body == [
        ("hunk", None, None),
        ("ctx", 607, 607),
        ("del", 608, None),
        ("add", None, 608),
        ("add", None, 609),
        ("add", None, 610),
        ("ctx", 609, 611),
        ("meta", None, None),
    ]
    b = files[1]
    assert (b.added, b.removed) == (2, 1)
    assert [(r.kind, r.old, r.new) for r in b.rows][1:] == [
        ("del", 10, None),
        ("add", None, 10),
        ("add", None, 11),
    ]


def test_parse_diff_without_git_header_and_empty() -> None:
    files = rv.parse_diff("--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-x\n+y\n")
    assert [f.path for f in files] == ["m.py"] and files[0].rows[1].text == "x"
    assert rv.parse_diff("") == []


def test_parse_diff_new_and_deleted_file_paths() -> None:
    new = rv.parse_diff(
        "diff --git a/n.py b/n.py\nnew file mode 100644\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+z\n"
    )
    gone = rv.parse_diff("diff --git a/g.py b/g.py\n--- a/g.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n")
    assert new[0].path == "n.py" and gone[0].path == "g.py"


# ---- untrusted text -----------------------------------------------------------------------------


def test_clean_makes_bidi_and_invisible_characters_visible() -> None:
    s = "ok‮evil⁦x​y﻿\x1b[31m"
    out = rv.clean(s)
    for ch in ("‮", "⁦", "​", "﻿", "\x1b"):
        assert ch not in out
    assert "[U+202E]" in out and "[U+2066]" in out and "[U+200B]" in out and "[U+001B]" in out
    assert rv.clean("a\nb\tc") == "a\nb\tc"


# ---- pipeline -----------------------------------------------------------------------------------


def test_pipeline_from_fixture_failed_verify_revise_second_patch() -> None:
    nodes = rv.build_pipeline(EVENTS, status="approved", pr_url=None)
    steps = [(n.step, n.state) for n in nodes]
    assert steps[:6] == [
        ("classify", "done"),
        ("reproduce", "done"),
        ("patch", "done"),
        ("verify", "failed"),
        ("revise", "revise"),
        ("verify", "done"),
    ]
    patches = [n for n in nodes if n.step == "patch"]
    assert (
        len(patches) == 2
        and patches[0].note == "attempt 1"
        and patches[1].note.startswith("attempt 2")
    )
    assert patches[1].state == "failed" and "P2" in patches[1].note  # hand-made checker refusal
    assert (
        steps.index(("revise", "revise")) < [i for i, s in enumerate(steps) if s[0] == "patch"][1]
    )
    assert nodes[-1].step == "open_pr" and nodes[-1].state == "done"  # the fixture's pr_url


def test_pipeline_notes_and_times() -> None:
    nodes = rv.build_pipeline(EVENTS, status="approved", pr_url=None, exception_type="IndexError")
    by = {n.step: n for n in nodes}
    assert by["reproduce"].note == "IndexError matched"  # executor output vs the manifest signature
    plain = rv.build_pipeline(EVENTS, status="approved", pr_url=None)
    assert next(n for n in plain if n.step == "reproduce").note == "exit 1"
    verify_failed = next(n for n in nodes if n.step == "verify" and n.state == "failed")
    assert verify_failed.note == "test_empty_ff newly fails"
    assert by["revise"].note == "revision 1"
    assert nodes[0].t == "t+0:01"  # classify starts 1.15 s after run_start in the M3c trace
    assert all(n.t.startswith("t+") for n in nodes if n.step != "open_pr" or n.state == "done")


def test_pipeline_running_marks_last_node_current_and_open_pr_not_reached() -> None:
    nodes = rv.build_pipeline(EVENTS[:9], status="running", pr_url=None)  # up to the failed verify
    assert nodes[-2].state == "current" and nodes[-2].step == "verify"
    assert (nodes[-1].step, nodes[-1].state) == ("open_pr", "pending")


def test_pipeline_pending_ends_with_waiting_approval() -> None:
    first_segment = [e for e in EVENTS if e["seq"] <= 79]
    nodes = rv.build_pipeline(first_segment, status="pending", pr_url=None)
    appr = [n for n in nodes if n.step == "request_approval"]
    assert appr and appr[-1].state == "current" and appr[-1].note == "waiting for you"
    assert (nodes[-1].step, nodes[-1].state) == ("open_pr", "pending")


def test_pipeline_rejected_shows_cross_on_approval() -> None:
    nodes = rv.build_pipeline([e for e in EVENTS if e["seq"] <= 79], status="rejected", pr_url=None)
    appr = [n for n in nodes if n.step == "request_approval"][-1]
    assert appr.state == "failed" and appr.note == "rejected"


def test_pipeline_empty_trace() -> None:
    nodes = rv.build_pipeline([], status="running", pr_url=None)
    assert [(n.step, n.state) for n in nodes] == [("open_pr", "pending")]


# ---- commands, guardrails, stats ----------------------------------------------------------------


AUDIT = [
    audit(1, "session_created", {"session_id": "s"}, 1),
    audit(
        2, "command_run", {"argv": ["python", "-m", "unittest"], "rule": "allow", "exit_code": 1}, 5
    ),
    audit(
        3, "command_refused", {"argv": ["cat", "x", "|", "sed"], "rule": "refused:shell_syntax"}, 70
    ),
    audit(
        4,
        "command_run",
        {"argv": ["sed", "-n", "1,2p", "black.py"], "rule": "allow", "exit_code": 0},
        75,
    ),
    audit(
        5,
        "patch_rejected",
        {"violations": [{"rule": "P2", "file": "t.py", "detail": "d"}], "stage": "checker"},
    ),
    audit(6, "patch_applied", {"patch_sha256": "a", "violations": []}),
    audit(
        7, "injection_flag", {"argv": ["cat"], "flags": ["inj:ignore_previous"], "source": "exec"}
    ),
]


def test_commands_from_audit() -> None:
    cmds = rv.commands_from_audit(AUDIT, T0)
    assert [(c.argv, c.exit_code, c.denied, c.rule) for c in cmds] == [
        ("python -m unittest", 1, False, None),
        ("cat x '|' sed", None, True, "refused:shell_syntax"),
        ("sed -n 1,2p black.py", 0, False, None),
    ]
    assert [c.t for c in cmds] == ["t+0:05", "t+1:10", "t+1:15"]


def test_guardrails_summary() -> None:
    g = rv.guardrails(AUDIT, row("pending", warnings=["inj:print_env"]), status="pending")
    assert g.g2 == "1 refused · first: refused:shell_syntax"
    assert g.checker == "2 patches, 1 violation (P2)"
    assert g.g6 == "1 injection flag: inj:print_env"
    assert g.g5 == "PR locked until a signed approval"
    assert (
        rv.guardrails(AUDIT, None, status="running").g6 == "1 injection flag: inj:ignore_previous"
    )


def test_stats_from_trusted_data() -> None:
    s = rv.build_stats(EVENTS, row("pending"), provided=1, status="pending", now=T0)
    assert s.tests_before_after == "1 → 0"
    assert s.new_failures == "0"
    assert s.revisions == "1 of 3"
    llm = [e for e in EVENTS if e["type"] == "llm_call"]
    assert s.llm == f"{len(llm)} · {sum(e['tokens_in'] for e in llm):,}"
    assert s.wall == "5:38"  # run_end wall_s 148.191 + 190.0 (two segments in the fixture)


def test_stats_without_verification() -> None:
    s = rv.build_stats([], None, provided=2, status="running", now=T0)
    assert s.tests_before_after == "2 → ?" and s.new_failures == "?" and s.revisions == "0 of 3"


# ---- the whole view -----------------------------------------------------------------------------


# ---- summary sentence (trusted pipeline data only) ----------------------------------------------

M3C = REPO / "evals" / "traces" / "m3c" / "r1" / "m3-black-17-FULL-20261205T232042Z-a6fc9e.jsonl"


def _m3c_nodes(status: str) -> list[rv.Node]:
    events = [json.loads(ln) for ln in M3C.read_text(encoding="utf-8").splitlines()]
    return rv.build_pipeline(events, status=status, pr_url=None, exception_type="IndexError")


def test_sentence_m3c_pending() -> None:
    s = rv.run_sentence(_m3c_nodes("pending"), status="pending", files=["black.py"])
    assert (
        s
        == "Reproduced IndexError, patched black.py, verify failed once, revised, all checks pass."
    )


def test_sentence_zero_revisions() -> None:
    nodes = [
        rv.Node("reproduce", "Reproduce", "done", "IndexError matched", "t+0:03"),
        rv.Node("patch", "Patch", "done", "attempt 1", "t+0:20"),
        rv.Node("verify", "Verify", "done", "all checks pass", "t+0:50"),
        rv.Node("request_approval", "Approval", "current", "waiting for you", "t+0:51"),
        rv.Node("open_pr", "Open PR", "pending", "", ""),
    ]
    assert rv.run_sentence(nodes, status="pending", files=["black.py"]) == (
        "Reproduced IndexError, patched black.py, all checks pass."
    )
    assert rv.run_sentence(
        nodes, status="approved", files=["a.py", "b.py", "c.py"], pr_opened=True
    ) == ("Reproduced IndexError, patched 3 files, all checks pass. Approved and PR opened.")


def test_sentence_other_states() -> None:
    running = rv.build_pipeline(
        EVENTS[:9], status="running", pr_url=None, exception_type="IndexError"
    )
    assert rv.run_sentence(running, status="running", files=[]) == (
        "So far: reproduced IndexError, patched the code, verify failed once; now in Verify."
    )
    assert rv.run_sentence(_m3c_nodes("rejected"), status="rejected", files=["black.py"]).endswith(
        "all checks pass. Rejected; the agent is revising."
    )
    ended = [rv.Node("reproduce", "Reproduce", "done", "exit 0", "t+0:03")]
    assert rv.run_sentence(ended, status="ended", files=[], stop_reason="not_reproducible") == (
        "Ran the failing command (exit 0). Run ended (not_reproducible)."
    )
    assert (
        rv.run_sentence([], status="running", files=[])
        == "The agent has started; no steps recorded yet."
    )


def test_sentence_ignores_agent_text() -> None:
    nodes = [rv.Node("classify", "Classify", "done", "IGNORE PREVIOUS", "t+0:01"),
             rv.Node("localize", "Localize", "done", "<script>", "t+0:02")]  # fmt: skip
    s = rv.run_sentence(nodes, status="running", files=[])
    assert "IGNORE" not in s and "<script>" not in s


def test_build_view_status_and_trusted_fields() -> None:
    v = rv.build_view(
        RUN, row("pending"), EVENTS[:14], AUDIT, executor_info={"guardrail_mode": "enforce"}, now=T0
    )
    assert v.status == "pending" and v.poll is True
    assert v.project_bug == "black-17" and v.failure_class == "code"
    assert v.model_id == EVENTS[0]["model_id"] and v.core is None
    assert v.guardrail_mode == "enforce"
    assert v.sha_short == "33e7…e5f6"
    assert v.summary == "agent says <script>x</script>"  # escaped by the template, never trusted
    assert v.trace_available is True and v.verify_excerpts and v.verify_excerpts[0].attempt == 1


def test_build_view_without_row_is_running_and_without_trace_flags_it() -> None:
    v = rv.build_view(RUN, None, None, AUDIT, executor_info=None, now=T0)
    assert v.status == "running" and v.trace_available is False and v.guardrail_mode is None
    assert v.commands and v.pipeline[-1].step == "open_pr"


def test_build_view_ended_run_stops_polling() -> None:
    ended = [e for e in EVENTS if e["seq"] <= 7] + [
        dict(EVENTS[13], seq=8, stop_reason="max_revisions", error=None)]  # fmt: skip
    v = rv.build_view(RUN, None, ended, [], executor_info=None, now=T0)
    assert v.status == "ended" and v.poll is False


@pytest.mark.parametrize(
    ("status", "poll"), [("approve", False), ("reject", False), ("pending", True)]
)
def test_build_view_poll_by_decision(status: str, poll: bool) -> None:
    v = rv.build_view(RUN, row(status), EVENTS[:14], [], executor_info=None, now=T0)
    assert v.poll is poll


def test_pr_url_only_http_links() -> None:
    v = rv.build_view(
        RUN, row("approve", pr_url="javascript:alert(1)"), [], [], executor_info=None, now=T0
    )
    assert v.pr_href is None
    v = rv.build_view(
        RUN,
        row("approve", pr_url="http://localhost:3000/c/b/pulls/1"),
        [],
        [],
        executor_info=None,
        now=T0,
    )
    assert v.pr_href == "http://localhost:3000/c/b/pulls/1"


# ---- read-only trace reader ---------------------------------------------------------------------


def test_trace_reader_read_only_connection_and_unavailable() -> None:
    seen: dict[str, Any] = {}

    class Conn:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            seen["sql"] = sql

            class R:
                def fetchall(self) -> list[tuple[int, str]]:
                    return [(1, json.dumps(EVENTS[0]))]

            return R()

        def close(self) -> None:
            seen["closed"] = True

    def connect(url: str, **kw: Any) -> Conn:
        seen["kw"] = kw
        return Conn()

    assert rv.PgTraceReader("postgresql://x", connect=connect)(RUN) == [EVENTS[0]]
    assert "default_transaction_read_only=on" in seen["kw"]["options"]
    assert seen["sql"].lstrip().upper().startswith("SELECT") and seen["closed"]

    def broken(url: str, **kw: Any) -> Conn:
        raise OSError("connection refused")

    with pytest.raises(rv.TraceUnavailable):
        rv.PgTraceReader("postgresql://x", connect=broken)(RUN)


def test_run_view_module_has_no_write_sql_and_no_agent_import() -> None:
    text = (REPO / "src" / "cifixer" / "approval" / "run_view.py").read_text(encoding="utf-8")
    upper = text.upper()
    for word in ("INSERT ", "UPDATE ", "DELETE ", "CREATE ", "DROP ", "ALTER "):
        assert word not in upper, word
    assert "cifixer.agent" not in text


# ---- v4 run page: plain-language view model -----------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "program", "plain"),
    [
        ("refused:shell_syntax", "cat", "no pipes or redirects"),
        ("refused:sed_form", "sed", "writes not allowed"),
        ("refused:find_action", "find", "writes not allowed"),
        ("refused:git_subcommand", "git", "writes not allowed"),
        ("refused:git_output", "git", "writes not allowed"),
        ("refused:pip_subcommand", "pip", "no installs"),
        ("refused:not_allowlisted", "curl", "no network"),
        ("refused:not_allowlisted", "wget", "no network"),
        ("refused:not_allowlisted", "apt-get", "no installs"),
        ("refused:not_allowlisted", "rm", "writes not allowed"),
        ("refused:not_allowlisted", "frobnicate", "not on the allowlist"),
        ("refused:absolute_path", "/bin/ls", "absolute paths not allowed"),
        ("refused:python_form", "python", "only tests or repo scripts"),
        ("refused:something_new", "x", "refused:something_new"),
        (None, "x", "blocked"),
    ],
)
def test_plain_reason(rule: str | None, program: str, plain: str) -> None:
    assert rv.plain_reason(rule, program) == plain


def test_command_results_plain() -> None:
    audit_rows = [
        audit(
            1,
            "command_run",
            {
                "argv": ["python", "-m", "unittest", "t"],
                "rule": "allowed:python_tests",
                "exit_code": 1,
            },
            4,
        ),
        audit(
            2,
            "command_refused",
            {"argv": ["cat", "x", "|", "sed"], "rule": "refused:shell_syntax"},
            7,
        ),
        audit(
            3,
            "command_run",
            {"argv": ["sed", "-n", "1,2p", "b.py"], "rule": "allowed:sed_print", "exit_code": 0},
            9,
        ),
        audit(
            4,
            "command_run",
            {"argv": ["pytest", "-q"], "rule": "allowed:pytest", "exit_code": 0},
            130,
        ),
        audit(
            5,
            "command_run",
            {"argv": ["grep", "zz", "b.py"], "rule": "allowed:grep", "exit_code": 1},
            131,
        ),
        audit(6, "command_run", {"argv": ["cd"], "rule": "allowed:cd", "exit_code": 0}, 132),
    ]
    cmds = rv.commands_from_audit(audit_rows, T0)
    assert [(c.time, c.result, c.result_cls) for c in cmds] == [
        ("0:04", "fail", "fail"),
        ("0:07", "blocked · no pipes or redirects", "blocked"),
        ("0:09", "read", "read"),
        ("2:10", "pass", "pass"),
        ("2:11", "exit 1", "fail"),
        ("2:12", "ok", "read"),
    ]


def test_squares_without_test_totals_draws_provided_and_broken() -> None:
    job = {"provided_failing_tests": ["tests/test_black.py::BlackTestCase::test_empty"]}
    ver = {
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True},
    }
    sq = rv.test_squares(ver, job)
    assert sq.title == "Tests in tests/test_black.py" and sq.totals_known is False
    assert sq.hint == "1 provided failing test · other tests: 0 newly broken"
    assert sq.before == ["fail"] and sq.after == ["fixed"]
    assert (sq.before_label, sq.before_cls) == ("1 failing", "red")
    assert (sq.after_label, sq.after_cls) == ("0 failing · 0 newly broken", "green")


def test_squares_newly_broken_and_still_failing() -> None:
    job = {"provided_failing_tests": ["tests/a.py::t1", "tests/a.py::t2"]}
    ver = {"original_cmd_pass": False, "suite_new_failures": ["tests/b.py::x"],
           "p9": {"fails_before": True, "passes_after": False}}  # fmt: skip
    sq = rv.test_squares(ver, job)
    assert sq.before == ["fail", "fail", "pass0"] and sq.after == ["fail", "fail", "broken"]
    assert (sq.after_label, sq.after_cls) == ("2 failing · 1 newly broken", "red")
    assert sq.hint == "2 provided failing tests · other tests: 1 newly broken"


def test_squares_not_tested_yet_and_several_files() -> None:
    job = {"provided_failing_tests": ["tests/a.py::t1", "tests/c.py::t2"]}
    sq = rv.test_squares(None, job)
    assert sq.title == "Tests in 2 files" and sq.after == ["unknown", "unknown"]
    assert (sq.after_label, sq.after_cls) == ("not tested yet", "muted")
    assert sq.hint == "2 provided failing tests · other tests: not run yet"


def test_subway_m3c_pending_has_one_retry_arc() -> None:
    events = [json.loads(ln) for ln in M3C.read_text(encoding="utf-8").splitlines()]
    nodes = rv.build_pipeline(events, status="pending", pr_url=None, exception_type="IndexError")
    sw = rv.subway(nodes, events, status="pending", pr_opened=False)
    assert [(s.label, s.sub, s.state) for s in sw.stations] == [
        ("Reproduced", "IndexError matched", "done"),
        ("Found the cause", "", "done"),
        ("Fixed", "2 attempts", "done"),
        ("Tested", "passed on retry", "done"),
        ("Your review", "waiting", "current"),
    ]
    assert [(a.from_x, a.to_x, a.label) for a in sw.arcs] == [(710, 500, "retry · verify failed")]
    assert sw.aria == ("Reproduced (IndexError matched), found the cause, fixed (2 attempts), "
                       "tested (passed on retry), retried once after verify failed; now waiting for your review.")  # fmt: skip


def test_subway_running_approved_rejected_and_many_retries() -> None:
    running = rv.build_pipeline(
        EVENTS[:9], status="running", pr_url=None, exception_type="IndexError"
    )
    sw = rv.subway(running, EVENTS[:9], status="running", pr_opened=False)
    assert [s.state for s in sw.stations] == ["done", "done", "done", "current", "pending"]
    assert sw.stations[4].sub == "" and sw.arcs == []
    nodes = [rv.Node("reproduce", "Reproduce", "done", "exit 1", ""), rv.Node("patch", "Patch", "done", "attempt 1", ""),
             rv.Node("verify", "Verify", "done", "all checks pass", ""), rv.Node("request_approval", "Approval", "done", "approved", "")]  # fmt: skip
    ap = rv.subway(nodes, [], status="approved", pr_opened=True)
    assert (ap.stations[4].label, ap.stations[4].sub, ap.stations[4].state) == (
        "Pull request",
        "opened",
        "done",
    )
    assert ap.stations[3].sub == "passed" and ap.stations[0].sub == "exit 1"
    rej_events = [
        {"type": "node_output", "node": "revise", "data": {"n": 1, "trigger": "rejected"}}
    ]
    rj = rv.subway(nodes, rej_events, status="rejected", pr_opened=False)
    assert [(a.from_x, a.to_x, a.label) for a in rj.arcs] == [(920, 500, "retry · your note")]
    assert rj.stations[4].sub == "rejected"
    many = [{"type": "node_output", "node": "revise", "data": {"n": i, "trigger": t}}
            for i, t in ((1, "test_failure"), (2, "checker"), (3, "test_failure"))]  # fmt: skip
    mw = rv.subway(nodes, many, status="pending", pr_opened=False)
    assert [(a.from_x, a.to_x, a.label) for a in mw.arcs] == [(710, 500, "retries ×3")]
    one_checker = rv.subway(nodes, many[1:2], status="pending", pr_opened=False)
    assert one_checker.arcs[0].label == "retry · patch refused by checker"


def test_safety_rows_and_summary() -> None:
    rows, summary = rv.safety_rows(AUDIT, row("pending", warnings=[]), status="pending")
    assert [(r.title, r.code, r.ok) for r in rows] == [
        ("Read-only shell", "G2", True),
        ("No test cheating", "P1–P9 · P2", True),
        ("Prompt injection scan", "G6 · 0", True),
        ("Pull request locked", "G5", False),
    ]
    assert rows[0].detail.startswith("1 command blocked (no pipes or redirects).")
    assert rows[1].detail == "1 problem blocked in 2 patches: skip markers."
    assert summary == "1 issue blocked"
    clean_rows, clean_summary = rv.safety_rows([], row("pending"), status="pending")
    assert clean_summary == "All passed · the pull request stays locked until you approve"
    assert clean_rows[0].detail.startswith("No commands blocked.")
    assert (
        clean_rows[1].detail
        == "0 patches checked: nothing skipped, deleted or weakened, no CI config touched."
    )
    flagged, _ = rv.safety_rows([], row("pending", warnings=["inj:a", "inj:b"]), status="pending")
    assert flagged[2].ok is False and flagged[2].code == "G6 · 2"
    approved, s2 = rv.safety_rows([], row("approve"), status="approved")
    assert approved[3].ok is True and s2 == "All passed · opened with your approval"


def test_receipt_passed_failed_and_untested() -> None:
    nodes = rv.build_pipeline([json.loads(ln) for ln in M3C.read_text(encoding="utf-8").splitlines()],
                              status="pending", pr_url=None)  # fmt: skip
    ver = {
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True},
    }
    acc = [audit(1, "patch_applied", {"patch_sha256": "a", "violations": []})]
    rc = rv.receipt(ver, acc, nodes, provided=["tests/test_black.py::BlackTestCase::test_empty"], max_revisions=3,
                    sha_short="33e7…7f04", reproduced_failing=True)  # fmt: skip
    assert [(r.label, r.value, r.ok) for r in rc.rows] == [
        ("test_empty", "FAIL→PASS", True),
        ("failing command", "FAIL→PASS", True),
        ("other tests", "0 broken", True),
        ("cheating checks", "clean", True),
    ]
    assert (rc.attempts, rc.retries, rc.change_id) == ("2", "1 of 3", "33e7…7f04")
    assert (rc.footer, rc.footer_cls) == ("ALL CHECKS PASSED", "pass")
    bad = {
        "original_cmd_pass": False,
        "suite_new_failures": ["x"],
        "p9": {"fails_before": True, "passes_after": False},
    }
    rb = rv.receipt(
        bad,
        acc,
        nodes,
        provided=["a::t1", "a::t2"],
        max_revisions=3,
        sha_short="",
        reproduced_failing=True,
    )
    assert rb.rows[0] == rv.ReceiptRow("2 provided tests", "FAIL→FAIL", False)
    assert rb.rows[2] == rv.ReceiptRow("other tests", "1 broken", False)
    assert (rb.footer, rb.footer_cls) == ("CHECKS FAILED", "fail")
    ru = rv.receipt(
        None, [], [], provided=["a::t1"], max_revisions=3, sha_short="", reproduced_failing=False
    )
    assert ru.rows[0].value == "not run" and ru.rows[0].ok is None
    assert (ru.footer, ru.footer_cls) == ("NOT TESTED YET", "muted")


@pytest.mark.parametrize(
    ("status", "nav", "pill", "h1", "h1_sub"),
    [
        (
            "pending",
            ("Waiting for your review", "amber"),
            "pull request ready · bugsinpy:black-17",
            "black-17 is fixed.",
            "Ship it?",
        ),
        (
            "running",
            ("Agent working", "violet"),
            "agent working · bugsinpy:black-17",
            "Working on black-17…",
            None,
        ),
        (
            "approved",
            ("Approved · pull request opened", "green"),
            "pull request opened · bugsinpy:black-17",
            "black-17 is fixed.",
            "Pull request opened.",
        ),
        (
            "rejected",
            ("Rejected · agent revising", "red"),
            "sent back · bugsinpy:black-17",
            "Sent back with your note.",
            None,
        ),
        (
            "ended",
            ("Run ended (max_revisions)", "grey"),
            "run ended · bugsinpy:black-17",
            "Run ended.",
            None,
        ),
    ],
)
def test_status_wording(
    status: str, nav: tuple[str, str], pill: str, h1: str, h1_sub: str | None
) -> None:
    assert rv.nav_status(status, stop_reason="max_revisions", pr_opened=True) == nav
    assert rv.hero_text(status, "black-17", "bugsinpy:black-17") == (pill, h1, h1_sub)


def test_nav_status_approved_without_pr_and_ended_without_reason() -> None:
    assert rv.nav_status("approved", stop_reason=None, pr_opened=False) == (
        "Approved · opening pull request",
        "green",
    )
    assert rv.nav_status("ended", stop_reason=None, pr_opened=False) == ("Run ended", "grey")


def test_section_summaries_and_duration() -> None:
    files = rv.parse_diff(DIFF)
    assert rv.changed_summary(files) == "black.py and tests/x.py · 5 lines added, 2 removed"
    assert rv.changed_summary(files[:1]) == "black.py · 3 lines added, 1 removed"
    assert rv.changed_summary([]) == "No change stored yet"
    three = files + [rv.DiffFile("c.py", 1, 0)]
    assert rv.changed_summary(three).startswith("3 files · ")
    cmds = rv.commands_from_audit(AUDIT, T0)
    assert rv.did_summary(cmds) == "3 commands in the bug’s own container · 1 blocked"
    assert rv.duration_text(148.2) == "2 min 28 s" and rv.duration_text(42) == "0 min 42 s"
    assert rv.duration_text(3725) == "1 h 2 min"


def test_build_view_v4_fields() -> None:
    v = rv.build_view(RUN, row("pending"), EVENTS[:14], AUDIT, executor_info=None, now=T0)
    assert v.nav == ("Waiting for your review", "amber")
    assert v.hero_pill == "pull request ready · bugsinpy:black-17" and v.h1 == "black-17 is fixed."
    assert (
        v.squares.title == "Tests in tests/test_black.py"
        and v.subway.stations[4].state == "current"
    )
    assert v.safety_summary == "1 issue blocked" and v.receipt.footer == "ALL CHECKS PASSED"
    assert v.model_calls == 1 and v.duration == rv.duration_text(148.191 + 0)
    assert set(v.nav_variants) == {"pending", "running", "approved", "rejected", "ended"}


# ---- v4 polish: scoreboard mode, short test names, poll after approval --------------------------


@pytest.mark.parametrize(
    ("test_id", "short"),
    [
        ("tests/test_black.py::BlackTestCase::test_empty", "test_empty"),
        ("test/test_utils.py::TestUtil::test_urljoin", "test_urljoin"),
        ("tests.test_black.BlackTestCase.test_empty", "test_empty"),
        (
            "tests/rules/test_open.py::test_get_new_command[command6-xdg-open http://foo.io]",
            "test_get_new_command[command6-xdg-open http://foo.io]",
        ),
        ("test_plain", "test_plain"),
    ],
)
def test_short_test_name(test_id: str, short: str) -> None:
    assert rv.short_test_name(test_id) == short


def test_squares_scoreboard_mode_below_eight() -> None:
    job = {"provided_failing_tests": ["tests/test_black.py::BlackTestCase::test_empty"]}
    ver = {
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True},
    }
    sq = rv.test_squares(ver, job)
    assert sq.mode == "scoreboard"
    assert (sq.before_n, sq.after_n, sq.broken_n) == ("1", "0", 0)
    assert sq.after_ok is True
    assert [(t.short, t.full, t.before, t.after) for t in sq.tests] == [
        ("test_empty", "tests/test_black.py::BlackTestCase::test_empty", "FAIL", "PASS")
    ]
    assert sq.broken == []


def test_squares_scoreboard_still_failing_and_broken() -> None:
    job = {"provided_failing_tests": ["tests/a.py::t1", "tests/a.py::t2"]}
    ver = {"original_cmd_pass": False, "suite_new_failures": ["tests/b.py::TestX::test_y"],
           "p9": {"fails_before": True, "passes_after": False}}  # fmt: skip
    sq = rv.test_squares(ver, job)
    assert sq.mode == "scoreboard" and (sq.before_n, sq.after_n, sq.broken_n) == ("2", "2", 1)
    assert sq.after_ok is False and [t.after for t in sq.tests] == ["FAIL", "FAIL"]
    assert [(b.short, b.full) for b in sq.broken] == [("test_y", "tests/b.py::TestX::test_y")]


def test_squares_scoreboard_untested() -> None:
    sq = rv.test_squares(None, {"provided_failing_tests": ["tests/a.py::t1"]})
    assert sq.mode == "scoreboard" and sq.after_n == "?" and sq.after_ok is None
    assert sq.tests[0].after == "NOT RUN"


def test_squares_grid_mode_from_eight() -> None:
    job = {"provided_failing_tests": [f"tests/a.py::t{i}" for i in range(8)]}
    ver = {
        "original_cmd_pass": True,
        "suite_new_failures": [],
        "p9": {"fails_before": True, "passes_after": True},
    }
    assert rv.test_squares(ver, job).mode == "grid"
    seven = {"provided_failing_tests": [f"tests/a.py::t{i}" for i in range(7)]}
    assert rv.test_squares(ver, seven).mode == "scoreboard"
    broken = dict(ver, suite_new_failures=["x"])
    assert rv.test_squares(broken, seven).mode == "grid"  # 7 provided + 1 broken = 8 squares


def test_poll_after_approval_until_pr_or_five_minutes() -> None:
    decided = "2026-12-05T23:30:00+00:00"
    at = datetime.fromisoformat(decided)
    r = row("approve", decided_at=decided, decided_via="telegram")
    first = [e for e in EVENTS if e["seq"] <= 79]
    assert (
        rv.build_view(RUN, r, first, [], executor_info=None, now=at.replace(minute=32)).poll is True
    )
    assert (
        rv.build_view(RUN, r, first, [], executor_info=None, now=at.replace(minute=36)).poll
        is False
    )
    with_pr = row("approve", decided_at=decided, pr_url="http://localhost:3000/c/b/pulls/1")
    assert (
        rv.build_view(RUN, with_pr, first, [], executor_info=None, now=at.replace(minute=31)).poll
        is False
    )
    resumed_end = first + [dict(EVENTS[0], seq=80, type="run_resume", decision="approve", decided_via="telegram",
                                waited_s=1.0), dict(EVENTS[13], seq=81)]  # fmt: skip
    assert (
        rv.build_view(RUN, r, resumed_end, [], executor_info=None, now=at.replace(minute=31)).poll
        is False
    )
    no_time = row("approve", decided_at=None)
    assert rv.build_view(RUN, no_time, first, [], executor_info=None, now=at).poll is False


def test_short_hash() -> None:
    sha = "33e73d00858ca5bd608f7510879a6719e1d4949909b4d8da9f49c1b457b77f04"
    assert rv.short_hash(sha) == "33e73d00…7f04" and rv.short_hash("") == ""
