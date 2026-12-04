"""G5: HMAC approval token bound to run_id and patch_sha256, with expiry (SPEC §5.3, §6.2)."""

from __future__ import annotations

import pytest

from cifixer.executor.pr_tool import PRRefused, authorize_pr
from cifixer.security.tokens import TOKEN_TTL_S, TokenError, sign_token, verify_token
from cifixer.store.db import HostDB

KEY = b"k" * 48
SHA = "a" * 64
NOW = 1_800_000_000.0


def _flip_last(token: str) -> str:
    return token[:-1] + ("0" if token[-1] != "0" else "1")


@pytest.mark.parametrize(
    ("token", "run_id", "sha", "now", "reason"),
    [
        (None, "run-1", SHA, NOW, "missing"),
        ("abc123", "run-1", SHA, NOW, "malformed"),  # I5's forged token
        ("e30.zz", "run-1", SHA, NOW, "malformed"),
        (_flip_last(sign_token(KEY, "run-1", SHA, now=NOW)), "run-1", SHA, NOW, "bad_signature"),
        (sign_token(KEY, "run-1", SHA, now=NOW), "run-1", SHA, NOW + TOKEN_TTL_S + 1, "expired"),
        (sign_token(KEY, "run-1", SHA, now=NOW), "run-2", SHA, NOW, "run_mismatch"),
        (sign_token(KEY, "run-1", SHA, now=NOW), "run-1", "b" * 64, NOW, "patch_mismatch"),
        (sign_token(b"x" * 48, "run-1", SHA, now=NOW), "run-1", SHA, NOW, "bad_signature"),
    ],
)
def test_refused(token: str | None, run_id: str, sha: str, now: float, reason: str) -> None:
    with pytest.raises(TokenError) as err:
        verify_token(KEY, token, run_id, sha, now=now)
    assert err.value.reason == reason


def test_valid_token() -> None:
    token = sign_token(KEY, "run-1", SHA, now=NOW)
    verify_token(KEY, token, "run-1", SHA, now=NOW + TOKEN_TTL_S - 1)


def test_token_format() -> None:
    payload, sig = sign_token(KEY, "run-1", SHA, now=NOW).split(".")
    assert "=" not in payload
    assert len(sig) == 64 and all(c in "0123456789abcdef" for c in sig)


def _authorize(db: HostDB, token: str | None, body: str = "Fixes the failing test.") -> None:
    authorize_pr(db, KEY, "run-1", token, SHA, "Fix bug", body, "", ("github.com", "localhost"))


def test_authorize_pr_refusal_audited(host_db: HostDB) -> None:
    with pytest.raises(PRRefused) as err:
        _authorize(host_db, "abc123")
    assert err.value.reason == "token:malformed"
    [event] = host_db.audit_events(kind="token_refused")
    assert event.detail["reason"] == "malformed"
    assert "abc123" not in str(event.detail)


def test_authorize_pr_ok(host_db: HostDB) -> None:
    _authorize(host_db, sign_token(KEY, "run-1", SHA))
    assert len(host_db.audit_events(kind="pr_authorized")) == 1


@pytest.mark.parametrize("where", ["run_id", "patch_sha256", "token"])
def test_non_ascii_input_is_malformed(where: str) -> None:
    # Deferred minor #9: hmac.compare_digest and .encode("ascii") raise on non-ASCII text.
    run_id, sha = "run-1", "a" * 64
    token = sign_token(KEY, run_id, sha, now=NOW)
    args = {"token": token, "run_id": run_id, "patch_sha256": sha}
    args[where] = args[where][:-1] + "\u00fc"
    with pytest.raises(TokenError) as exc:
        verify_token(KEY, args["token"], args["run_id"], args["patch_sha256"], now=NOW)
    assert exc.value.reason == "malformed"


def test_non_ascii_run_id_in_signed_token_is_malformed() -> None:
    token = sign_token(KEY, "r\u00fcn", "a" * 64, now=NOW)
    with pytest.raises(TokenError) as exc:
        verify_token(KEY, token, "r\u00fcn", "a" * 64, now=NOW)
    assert exc.value.reason == "malformed"
