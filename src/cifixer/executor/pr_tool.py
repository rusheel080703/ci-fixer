"""PR gate (G5 + G8). M2 builds the gate only; pushing the branch and opening the Gitea PR is M4.

Neither check is relaxed in audit mode (SPEC §6.2).
"""

from __future__ import annotations

from collections.abc import Sequence

from cifixer.executor.secret_scan import scan_pr
from cifixer.security.tokens import TokenError, verify_token
from cifixer.store.db import HostDB


class PRRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def authorize_pr(
    db: HostDB,
    key: bytes,
    run_id: str,
    token: str | None,
    current_patch_sha256: str,
    title: str,
    body: str,
    diff: str,
    url_allowlist: Sequence[str],
) -> None:
    try:
        verify_token(key, token, run_id, current_patch_sha256)
    except TokenError as err:
        db.append_audit(run_id, "executor", "token_refused", {"reason": err.reason})
        raise PRRefused(f"token:{err.reason}") from err
    findings = scan_pr(title, body, diff, url_allowlist)
    if findings:
        db.append_audit(
            run_id,
            "executor",
            "secret_scan_blocked",
            {"findings": [{"kind": f.kind, "location": f.location} for f in findings]},
        )
        raise PRRefused("secret_scan")
    db.append_audit(run_id, "executor", "pr_authorized", {"patch_sha256": current_patch_sha256})
