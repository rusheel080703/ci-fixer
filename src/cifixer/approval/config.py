"""Approval service settings (M4). The Telegram bot token and approver chat id come only from
`.env.approval` (gitignored), read here and nowhere else: the executor, the runner and the sandbox
never see them. The G5 signing key and the host DB path come from the main `.env`.
`dotenv_values` is used, not `load_dotenv`, so the token never enters `os.environ`."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from cifixer.config import MIN_HMAC_KEY_BYTES, REPO_ROOT

APPROVAL_ENV = REPO_ROOT / ".env.approval"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8701


@dataclass(frozen=True)
class ApprovalSettings:
    approval_hmac_key: str = field(repr=False)
    host_db_path: Path
    telegram_bot_token: str = field(default="", repr=False)
    telegram_approver_chat_id: int | None = None
    port: int = DEFAULT_PORT

    def hmac_key_bytes(self) -> bytes:
        key = self.approval_hmac_key.encode("utf-8")
        if len(key) < MIN_HMAC_KEY_BYTES:
            raise ValueError(f"APPROVAL_HMAC_KEY must be at least {MIN_HMAC_KEY_BYTES} bytes")
        return key

    @property
    def public_url(self) -> str:
        return f"http://{DEFAULT_HOST}:{self.port}"


def load_approval_settings(
    env_file: Path | None = None, approval_env: Path | None = None
) -> ApprovalSettings:
    main = {**dotenv_values(env_file or REPO_ROOT / ".env"), **os.environ}
    tg = dotenv_values(approval_env or APPROVAL_ENV)
    # Unset or a placeholder -> None: `--whoami` (the setup step that finds the id) needs only the
    # token; the polling thread refuses to start without a numeric id (telegram.run_forever).
    chat = (tg.get("TELEGRAM_APPROVER_CHAT_ID") or "").strip()
    if not chat.lstrip("-").isdigit():
        chat = ""
    return ApprovalSettings(
        approval_hmac_key=main.get("APPROVAL_HMAC_KEY") or "",
        host_db_path=Path(main.get("HOST_DB_PATH") or REPO_ROOT / "data" / "host.sqlite"),
        telegram_bot_token=(tg.get("TELEGRAM_BOT_TOKEN") or "").strip(),
        telegram_approver_chat_id=int(chat) if chat else None,
    )
