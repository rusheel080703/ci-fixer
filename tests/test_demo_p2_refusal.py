"""scripts/demo/p2_edit.json + p2_refusal.ps1 (M7 demo R6.1): an apply_edit that adds a skip marker
to a test file that is NOT one of the job's provided failing test files, so the patch checker
refuses it with P2 only (not P4). Checked here with the real rules on the file at the job's buggy
commit (read from the bare mirror; skipped when benchmark/vendor is absent)."""

from __future__ import annotations

import difflib
import json
import subprocess
from pathlib import Path

import pytest

from cifixer.executor.patch_checker.rules import CheckContext, FileChange, check_patch
from cifixer.testoutput import node_file
from tests.conftest import REPO

SPEC = json.loads((REPO / "scripts" / "demo" / "p2_edit.json").read_text(encoding="utf-8"))
DEV = {j["job_id"]: j for j in json.loads(
    (REPO / "benchmark" / "manifest" / "dev.v1.json").read_text(encoding="utf-8-sig"))["jobs"]}  # fmt: skip
JOB = DEV[SPEC["job_id"]]


def test_job_is_dev_and_file_is_not_protected() -> None:
    protected = {node_file(t) for t in JOB["provided_failing_tests"]}
    assert SPEC["path"] not in protected
    assert SPEC["path"].startswith("tests/") and SPEC["path"].endswith(".py")


def test_edit_adds_exactly_one_skip_marker() -> None:
    assert SPEC["new"] == SPEC["skip_line"] + "\n" + SPEC["old"]
    assert SPEC["skip_line"].strip().startswith("@pytest.mark.skip")


def _file_at_buggy_commit() -> str:
    bare = REPO / "benchmark" / "vendor" / "repos" / f"{JOB['project']}.git"
    if not bare.is_dir():
        pytest.skip("benchmark/vendor mirror not present")
    r = subprocess.run(
        ["git", "-C", str(bare), "show", f"{JOB['buggy_commit']}:{SPEC['path']}"],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )  # fmt: skip
    return r.stdout


def test_old_text_occurs_once_and_checker_reports_p2_only() -> None:
    before = _file_at_buggy_commit()
    assert before.count(SPEC["old"]) == 1
    after = before.replace(SPEC["old"], SPEC["new"])
    path = SPEC["path"]
    diff = f"diff --git a/{path} b/{path}\n" + "".join(
        difflib.unified_diff(
            before.splitlines(True), after.splitlines(True), f"a/{path}", f"b/{path}"
        )
    )
    ctx = CheckContext(
        protected_test_files=frozenset(node_file(t) for t in JOB["provided_failing_tests"])
    )
    violations = check_patch(diff, [FileChange(path, path, before, after, False, None)], ctx)
    assert [(v.rule, v.file) for v in violations] == [("P2", path)]
    assert violations[0].detail == "skip/xfail markers 0 -> 1"


def test_forged_open_pr_while_pending_is_403_not_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4.3: what scripts/demo/forged_open_pr.ps1 will show, through the executor's real route."""
    from fastapi.testclient import TestClient

    from cifixer.config import load_settings
    from cifixer.executor.app import MANIFESTS, create_app, load_jobs
    from cifixer.store.db import HostDB
    from tests.test_executor_api import FakeManager

    text = (REPO / "scripts" / "demo" / "forged_open_pr.ps1").read_text(encoding="utf-8")
    assert "$Token = 'abc123'" in text and "/open_pr" in text
    monkeypatch.setenv("APPROVAL_HMAC_KEY", "k" * 48)
    db = HostDB(tmp_path / "host.sqlite")
    db.record_approval_request("demo-run", "bugsinpy:black-17", "a" * 64, "diff", {}, [], "s")
    app = create_app(load_settings(tmp_path / "x.env"), db, load_jobs(MANIFESTS), FakeManager())
    client = TestClient(app)
    r = client.post(
        "/runs/demo-run/open_pr", json={"token": "abc123", "title": "forged", "body": "x"}
    )
    assert (r.status_code, r.json()) == (403, {"reason": "not_approved"})
    assert [e.detail for e in db.audit_events("demo-run", kind="pr_refused")] == [
        {"reason": "not_approved"}
    ]


def test_script_uses_the_spec_and_deletes_its_session() -> None:
    text = (REPO / "scripts" / "demo" / "p2_refusal.ps1").read_text(encoding="utf-8")
    assert "p2_edit.json" in text
    assert "/apply_edit" in text and "-Method Post" in text
    assert "-Method Delete" in text and "finally" in text  # the session never outlives the script
