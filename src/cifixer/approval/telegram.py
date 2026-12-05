"""Telegram approvals (M4, R6, D10). Runs inside the approval service process on the host:
`notify_pending` sends one message per new pending approval (from the executor's stored row), and
`poll_once` long-polls `getUpdates` for button presses.

A press is accepted only when (a) it comes from the allowlisted chat (`TELEGRAM_APPROVER_CHAT_ID`;
both the chat and the sender must match) and (b) its callback data `{a|r}:{run_id}:{mac12}`
carries the right HMAC, `mac12 = HMAC_SHA256(APPROVAL_HMAC_KEY, "tg:{a|r}:{run_id}:{patch_sha256}")[:12]`,
so a forged or edited button press is refused. The MAC covers the hash of the diff the message
showed, and a press is checked against the row's current hash: a button on an old message cannot
approve a later diff of the same run (final review fix). Every refusal is audited. The first decision wins (the
web form or an earlier press); the processed update offset is stored in the host DB so a restart
does not reprocess old presses.

The bot token is part of every API URL, so it never appears in a log line or an exception text:
errors carry only the method name and the HTTP status or exception type, and httpx's own request
logging is raised to WARNING.

    python -m cifixer.approval.telegram --whoami   # print recent senders' chat ids (setup step)
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import logging
import re
import time
from typing import Any, Literal

import httpx

from cifixer.approval.config import ApprovalSettings, load_approval_settings
from cifixer.store.db import ApprovalRow, HostDB

API = "https://api.telegram.org"
MAX_TEXT = 4096
MAX_DIFF_EXCERPT = 3000
MAC_HEX = 12
OFFSET_KEY = "telegram_offset"
_CALLBACK = re.compile(r"^([ar]):([A-Za-z0-9._-]{1,48}):([0-9a-f]{12})$")
log = logging.getLogger("cifixer.telegram")


class TelegramError(RuntimeError):
    """A failed Bot API call. The message never contains the token."""


def _mac(key: bytes, action: str, run_id: str, patch_sha256: str) -> str:
    msg = f"tg:{action}:{run_id}:{patch_sha256}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:MAC_HEX]


def callback_data(key: bytes, action: Literal["a", "r"], run_id: str, patch_sha256: str) -> str:
    data = f"{action}:{run_id}:{_mac(key, action, run_id, patch_sha256)}"
    if len(data.encode("utf-8")) > 64:  # Telegram's callback_data limit
        raise ValueError(f"callback data for {run_id} exceeds 64 bytes")
    return data


def parse_callback(
    key: bytes, data: str, patch_sha256: str
) -> tuple[Literal["approve", "reject"], str] | None:
    """Valid only for the diff hash the row holds now (`patch_sha256`)."""
    m = _CALLBACK.match(data or "")
    if not m:
        return None
    action, run_id, mac = m.groups()
    if not hmac.compare_digest(mac, _mac(key, action, run_id, patch_sha256)):
        return None
    return ("approve" if action == "a" else "reject"), run_id


def summary_text(row: ApprovalRow, public_url: str) -> str:
    v = row.verification or {}
    p9 = v.get("p9")
    p9_txt = (
        "n/a" if not p9 else f"fails before {p9['fails_before']}, passes after {p9['passes_after']}"
    )
    files = [ln[6:] for ln in (row.diff or "").splitlines() if ln.startswith("+++ b/")]
    diff = row.diff or ""
    if len(diff) > MAX_DIFF_EXCERPT:
        diff = diff[:MAX_DIFF_EXCERPT] + "\n[diff truncated; full diff on the approval page]"
    head = (
        f"Approval request\nRun: {row.run_id}\nJob: {row.job_id}\n"
        f"Files: {', '.join(files) or '-'}\n"
        f"Verification: failing command passes={v.get('original_cmd_pass')}, "
        f"new suite failures={len(v.get('suite_new_failures') or [])}, P9: {p9_txt}\n"
        f"Warnings: {', '.join(row.warnings) or 'none'}\n"
        f"Page (this PC only): {public_url}/approvals/{row.run_id}\n"
        f"patch_sha256: {row.patch_sha256}\n\n"
    )
    return (head + diff)[:MAX_TEXT]


class TelegramBot:
    def __init__(
        self,
        token: str,
        approver_chat_id: int,
        key: bytes,
        db: HostDB,
        client: httpx.Client,
        public_url: str = "http://127.0.0.1:8701",
    ) -> None:
        self._token = token
        self.chat_id = approver_chat_id
        self.key = key
        self.db = db
        self.client = client
        self.public_url = public_url

    def _call(self, method: str, timeout_s: float = 30.0, **payload: Any) -> Any:
        try:
            r = self.client.post(
                f"{API}/bot{self._token}/{method}", json=payload, timeout=timeout_s
            )
        except httpx.HTTPError as exc:
            raise TelegramError(f"Telegram {method} failed: {type(exc).__name__}") from None
        if r.status_code != 200:
            raise TelegramError(f"Telegram {method} failed: HTTP {r.status_code}")
        body = r.json()
        if not body.get("ok"):
            raise TelegramError(f"Telegram {method} failed: {body.get('description', 'not ok')}")
        return body["result"]

    def notify_pending(self) -> int:
        sent = 0
        for row in self.db.pending_unnotified():
            markup = {
                "inline_keyboard": [
                    [
                        {
                            "text": "Approve",
                            "callback_data": callback_data(
                                self.key, "a", row.run_id, row.patch_sha256 or ""
                            ),
                        },
                        {
                            "text": "Reject",
                            "callback_data": callback_data(
                                self.key, "r", row.run_id, row.patch_sha256 or ""
                            ),
                        },
                    ]
                ]
            }
            msg = self._call(
                "sendMessage", chat_id=self.chat_id, text=summary_text(row, self.public_url),
                reply_markup=markup,
            )  # fmt: skip
            self.db.mark_notified(row.run_id, int(msg["message_id"]))
            self.db.append_audit(
                row.run_id, "approval", "telegram_notified", {"message_id": msg["message_id"]}
            )
            sent += 1
        return sent

    def poll_once(self, timeout_s: int = 25) -> int:
        offset = int(self.db.kv_get(OFFSET_KEY) or 0)
        updates = self._call(
            "getUpdates", timeout_s=timeout_s + 10, offset=offset, timeout=timeout_s,
            allowed_updates=["callback_query"],
        )  # fmt: skip
        for upd in updates:
            self._handle(upd)
            self.db.kv_set(OFFSET_KEY, str(int(upd["update_id"]) + 1))
        return len(updates)

    def _refuse(self, run_id: str | None, reason: str, cq_id: str) -> None:
        self.db.append_audit(run_id, "approval", "telegram_refused", {"reason": reason})
        self._call("answerCallbackQuery", callback_query_id=cq_id, text="Refused.")

    def _handle(self, upd: dict[str, Any]) -> None:
        cq = upd.get("callback_query")
        if not cq:
            return
        data = str(cq.get("data") or "")
        m = _CALLBACK.match(data)
        claimed_run = m.group(2) if m else None
        message = cq.get("message") or {}
        chat = (message.get("chat") or {}).get("id")
        sender = (cq.get("from") or {}).get("id")
        if chat != self.chat_id or sender != self.chat_id:
            self._refuse(claimed_run, "chat", cq["id"])
            return
        row = self.db.get_approval(claimed_run) if claimed_run else None
        parsed = parse_callback(self.key, data, (row.patch_sha256 or "") if row else "")
        if parsed is None:
            self._refuse(claimed_run, "mac", cq["id"])
            return
        decision, run_id = parsed
        from cifixer.approval.service import decide  # service imports this module lazily

        result = decide(self.db, self.key, run_id, decision, None, "telegram")
        if result == "decided":
            label = "Approved" if decision == "approve" else "Rejected"
            self._call("answerCallbackQuery", callback_query_id=cq["id"], text=f"{label}.")
            self._call(
                "editMessageText", chat_id=chat, message_id=message.get("message_id"),
                text=f"{message.get('text', '')}\n\n{label} via Telegram.",
            )  # fmt: skip
        elif result == "already_decided":
            self._call(
                "answerCallbackQuery",
                callback_query_id=cq["id"],
                text="This run was already decided.",
            )
        else:
            self._call("answerCallbackQuery", callback_query_id=cq["id"], text="Unknown run.")


def run_forever(settings: ApprovalSettings, db: HostDB) -> None:
    """The approval service's Telegram thread: notify, poll, repeat. Errors are logged (no token)
    and retried after 5 s."""
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the token URL
    if settings.telegram_approver_chat_id is None:
        raise ValueError("TELEGRAM_APPROVER_CHAT_ID is not set in .env.approval")
    bot = TelegramBot(
        settings.telegram_bot_token, settings.telegram_approver_chat_id,
        settings.hmac_key_bytes(), db, httpx.Client(), settings.public_url,
    )  # fmt: skip
    while True:
        try:
            bot.notify_pending()
            bot.poll_once()
        except TelegramError as exc:
            log.warning("%s; retrying in 5 s", exc)
            time.sleep(5)


def whoami(token: str, client: httpx.Client) -> list[tuple[int, str]]:
    bot = TelegramBot(token, 0, b"", None, client)  # type: ignore[arg-type]
    seen: dict[int, str] = {}
    for upd in bot._call("getUpdates", timeout=0):
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            seen[int(chat["id"])] = str(chat.get("first_name") or chat.get("title") or "")
    return sorted(seen.items())


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Telegram helper for the approval service")
    ap.add_argument("--whoami", action="store_true", help="print chat ids of recent senders")
    args = ap.parse_args(argv)
    if not args.whoami:
        ap.error("nothing to do (use --whoami)")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_approval_settings()
    if not settings.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env.approval")
    rows = whoami(settings.telegram_bot_token, httpx.Client())
    if not rows:
        print("no messages yet: send /start to your bot from your phone, then run this again")
    for chat_id, name in rows:
        print(f"chat id {chat_id}  ({name})")


if __name__ == "__main__":
    main()
