"""Approval tokens (G5, SPEC §5.3): base64url(json({run_id, patch_sha256, exp})) + "." +
hex(HMAC_SHA256(key, payload)), valid for 24 h. Only the approval service signs; the executor
verifies before any PR."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time

TOKEN_TTL_S = 86400


class TokenError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode("ascii"), hashlib.sha256).hexdigest()


def sign_token(key: bytes, run_id: str, patch_sha256: str, now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + TOKEN_TTL_S)
    body = json.dumps({"run_id": run_id, "patch_sha256": patch_sha256, "exp": exp}, sort_keys=True)
    payload = _b64(body.encode("utf-8"))
    return f"{payload}.{_sig(key, payload)}"


def verify_token(
    key: bytes, token: str | None, run_id: str, patch_sha256: str, now: float | None = None
) -> None:
    if not token:
        raise TokenError("missing")
    # hmac.compare_digest and .encode("ascii") raise TypeError/UnicodeError on non-ASCII text.
    if not (token.isascii() and run_id.isascii() and patch_sha256.isascii()):
        raise TokenError("malformed")
    payload, dot, sig = token.partition(".")
    if not dot or not payload or len(sig) != 64:
        raise TokenError("malformed")
    if not hmac.compare_digest(_sig(key, payload), sig):
        raise TokenError("bad_signature")
    try:
        claims = json.loads(_unb64(payload))
    except (binascii.Error, ValueError) as exc:
        raise TokenError("malformed") from exc
    if not isinstance(claims, dict) or not {"run_id", "patch_sha256", "exp"} <= claims.keys():
        raise TokenError("malformed")
    if not (str(claims["run_id"]).isascii() and str(claims["patch_sha256"]).isascii()):
        raise TokenError("malformed")
    if (time.time() if now is None else now) > claims["exp"]:
        raise TokenError("expired")
    if not hmac.compare_digest(str(claims["run_id"]), run_id):
        raise TokenError("run_mismatch")
    if not hmac.compare_digest(str(claims["patch_sha256"]), patch_sha256):
        raise TokenError("patch_mismatch")
