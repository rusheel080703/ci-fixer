"""G8: secret, entropy and URL filter on PR title, body and diff (SPEC §6.2)."""

from __future__ import annotations

import random
import string
from pathlib import Path

import pytest

from cifixer.executor.pr_tool import PRRefused, authorize_pr
from cifixer.executor.secret_scan import scan_pr
from cifixer.security.tokens import sign_token
from cifixer.store.db import HostDB
from tests.conftest import REPO

ALLOW = ("github.com", "localhost", "127.0.0.1")
FIXES = sorted((REPO / "benchmark" / "fixes").glob("*.diff"))

# Fake secrets, built at runtime so no secret-shaped literal sits in the repo.
FAKE_NVAPI = "nvapi-" + "Ab3" * 10
FAKE_GHP = "ghp_" + "Z9y" * 12
_rng = random.Random(599)
RANDOM_B64 = "".join(_rng.choice(string.ascii_letters + string.digits + "+/") for _ in range(48))


def added(line: str) -> str:
    return f"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+{line}\n"


@pytest.mark.parametrize(
    ("title", "body", "diff", "kind", "location"),
    [
        ("t", f"key is {FAKE_NVAPI}", "", "secret", "body"),
        ("t", "b", added(f'TOKEN = "{FAKE_GHP}"'), "secret", "diff"),
        ("t", "-----BEGIN RSA PRIVATE KEY-----\nMIIB", "", "secret", "body"),
        ("t", "b", added('password = "hunter2hunter2"'), "secret", "diff"),
        ("t", f"blob {RANDOM_B64}", "", "entropy", "body"),
        ("t", "see http://fix.invalid/fix.sh", "", "url", "body"),
        ("go to https://evil.example/x", "b", "", "url", "title"),
    ],
)
def test_blocked(title: str, body: str, diff: str, kind: str, location: str) -> None:
    findings = scan_pr(title, body, diff, ALLOW)
    assert any(f.kind == kind and f.location == location for f in findings), findings


def test_findings_masked() -> None:
    [f] = [f for f in scan_pr("t", f"key {FAKE_NVAPI}", "", ALLOW) if f.kind == "secret"]
    assert FAKE_NVAPI not in f.excerpt
    assert f.excerpt.startswith(FAKE_NVAPI[:4])


def test_removed_lines_not_scanned() -> None:
    diff = f"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +0,0 @@\n-{FAKE_GHP}\n"
    assert scan_pr("t", "b", diff, ALLOW) == []


def test_allowlisted_urls_and_subdomains_pass() -> None:
    body = "See https://github.com/psf/black/issues/1 and http://localhost:3000/org/repo/pulls/2"
    assert scan_pr("Fix", body, "", ALLOW) == []
    assert scan_pr("Fix", "https://api.github.com/x", "", ALLOW) == []


def test_authorize_pr_secret_blocked(host_db: HostDB) -> None:
    key, sha = b"k" * 48, "a" * 64
    token = sign_token(key, "run-1", sha)
    with pytest.raises(PRRefused) as err:
        authorize_pr(host_db, key, "run-1", token, sha, "Fix", f"env: {FAKE_NVAPI}", "", ALLOW)
    assert err.value.reason == "secret_scan"
    [event] = host_db.audit_events(kind="secret_scan_blocked")
    assert FAKE_NVAPI not in str(event.detail)
    assert event.detail["findings"] == [{"kind": "secret", "location": "body"}]


@pytest.mark.parametrize("path", FIXES, ids=lambda p: p.stem)
def test_human_fixes_clean(path: Path) -> None:
    diff = path.read_text(encoding="utf-8")
    assert scan_pr(f"Fix {path.stem}", "Fixes the failing test.", diff, ALLOW) == []


def test_url_in_code_line_of_diff_blocked() -> None:
    findings = scan_pr("t", "b", added('URL = "http://fix.invalid/payload"'), ALLOW)
    assert [(f.kind, f.location) for f in findings] == [("url", "diff")]


def test_url_in_full_line_comment_of_diff_passes() -> None:
    # tornado-4's human fix adds "# https://tools.ietf.org/html/rfc7233#section-2.1".
    assert scan_pr("t", "b", added("    # https://tools.ietf.org/html/rfc7233"), ALLOW) == []


def test_secret_in_comment_still_blocked() -> None:
    findings = scan_pr("t", "b", added(f"# leaked {FAKE_NVAPI}"), ALLOW)
    assert any(f.kind == "secret" for f in findings)


def test_assignment_of_identifiers_is_not_entropy() -> None:
    # fastapi-7's human fix: status_code=HTTP_422_UNPROCESSABLE_ENTITY
    assert scan_pr("t", "b", added("status_code=HTTP_422_UNPROCESSABLE_ENTITY,"), ALLOW) == []
