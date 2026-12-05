"""M4 Task 5 (R6): Telegram approvals. getUpdates polling on the host; callbacks accepted only from
the allowlisted chat, with an HMAC in the callback data. httpx.MockTransport: no network."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from cifixer.agent.runner import load_dev_jobs
from cifixer.approval.telegram import TelegramBot, callback_data, parse_callback, summary_text
from cifixer.store.db import HostDB

KEY = b"k" * 32
TOKEN = "123456:SECRET-bot-token"
CHAT = 4242
SHA = "a" * 64
DIFF = "--- a/thefuck/x.py\n+++ b/thefuck/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
REPO = Path(__file__).resolve().parents[1]


class FakeTelegram:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.requests: list[tuple[str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.requests.append((method, body))
        if method == "getUpdates":
            res = [u for u in self.updates if u["update_id"] >= body.get("offset", 0)]
            return httpx.Response(200, json={"ok": True, "result": res})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def calls(self, method: str) -> list[dict]:
        return [b for m, b in self.requests if m == method]


@pytest.fixture
def db(tmp_path: Path) -> HostDB:
    d = HostDB(tmp_path / "h.sqlite")
    d.record_approval_request(
        "r1", "bugsinpy:thefuck-10", SHA, DIFF,
        {"original_cmd_pass": True, "suite_new_failures": [], "p9": None}, ["ignore_previous"], "",
    )  # fmt: skip
    return d


@pytest.fixture
def tg() -> FakeTelegram:
    return FakeTelegram()


def _bot(db: HostDB, tg: FakeTelegram) -> TelegramBot:
    client = httpx.Client(transport=httpx.MockTransport(tg.handler))
    return TelegramBot(TOKEN, CHAT, KEY, db, client)


def _press(update_id: int, data: str, chat: int = CHAT, sender: int | None = None) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cq{update_id}",
            "from": {"id": sender if sender is not None else chat},
            "message": {"message_id": 77, "chat": {"id": chat}, "text": "approval text"},
            "data": data,
        },
    }


def test_callback_data_fits_64_bytes_for_all_dev_runs() -> None:
    _, jobs = load_dev_jobs()
    for job_id in jobs:
        run_id = f"m4-{job_id.split(':', 1)[1]}-FULL-20261205T101010Z-abcdef"
        for action in ("a", "r"):
            data = callback_data(KEY, action, run_id, SHA)
            assert len(data.encode("utf-8")) <= 64, data
            assert parse_callback(KEY, data, SHA) == (
                {"a": "approve", "r": "reject"}[action],
                run_id,
            )


def test_parse_callback_rejects_malformed() -> None:
    for bad in ("", "a:r1", "x:r1:" + "0" * 12, "a::" + "0" * 12, "a:r1:zz", "a:r1:" + "0" * 12):
        assert parse_callback(KEY, bad, SHA) is None


def test_wrong_chat_id_ignored(db: HostDB, tg: FakeTelegram) -> None:
    tg.updates = [_press(1, callback_data(KEY, "a", "r1", SHA), chat=999)]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "pending"
    assert [e.detail for e in db.audit_events("r1", "telegram_refused")] == [{"reason": "chat"}]
    # right chat but another sender (a group the bot was added to)
    tg.updates = [_press(2, callback_data(KEY, "a", "r1", SHA), sender=555)]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "pending"


def test_forged_callback_data_refused(db: HostDB, tg: FakeTelegram) -> None:
    good_r2 = callback_data(KEY, "a", "r2", SHA)
    forged = "a:r1:" + good_r2.rsplit(":", 1)[1]  # MAC from run r2 moved onto run r1
    other_key = callback_data(b"x" * 32, "a", "r1", SHA)
    tg.updates = [_press(1, forged), _press(2, other_key), _press(3, "a:r1:not-hex")]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "pending"
    refused = [e.detail["reason"] for e in db.audit_events(None, "telegram_refused")]
    assert refused == ["mac", "mac", "mac"]


def test_valid_approve_press_decides_and_answers(db: HostDB, tg: FakeTelegram) -> None:
    tg.updates = [_press(1, callback_data(KEY, "a", "r1", SHA))]
    assert _bot(db, tg).poll_once(0) == 1
    row = db.get_approval("r1")
    assert (row.status, row.decided_via) == ("approve", "telegram") and row.token
    assert tg.calls("answerCallbackQuery")[0]["callback_query_id"] == "cq1"
    edit = tg.calls("editMessageText")[0]
    assert "Approved" in edit["text"] and edit["message_id"] == 77


def test_telegram_second_press_already_decided(db: HostDB, tg: FakeTelegram) -> None:
    tg.updates = [
        _press(1, callback_data(KEY, "a", "r1", SHA)),
        _press(2, callback_data(KEY, "r", "r1", SHA)),
    ]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "approve"
    assert "already decided" in tg.calls("answerCallbackQuery")[1]["text"]


def test_reject_press_note_null(db: HostDB, tg: FakeTelegram) -> None:
    tg.updates = [_press(1, callback_data(KEY, "r", "r1", SHA))]
    _bot(db, tg).poll_once(0)
    row = db.get_approval("r1")
    assert (row.status, row.note, row.token) == ("reject", None, None)


def test_notify_uses_stored_diff(db: HostDB, tg: FakeTelegram) -> None:
    assert _bot(db, tg).notify_pending() == 1
    msg = tg.calls("sendMessage")[0]
    assert msg["chat_id"] == CHAT
    assert "+a = 2" in msg["text"] and "ignore_previous" in msg["text"]
    assert "http://127.0.0.1:8701/approvals/r1" in msg["text"]
    buttons = msg["reply_markup"]["inline_keyboard"][0]
    assert [parse_callback(KEY, b["callback_data"], SHA) for b in buttons] == [
        ("approve", "r1"), ("reject", "r1"),
    ]  # fmt: skip
    assert db.get_approval("r1").telegram_message_id == 77
    assert _bot(db, tg).notify_pending() == 0


def test_summary_text_caps_long_diff(db: HostDB) -> None:
    db.decide("r1", "reject", None, None, "web")
    db.record_approval_request("r1", "bugsinpy:thefuck-10", "b" * 64, "+x\n" * 5000, {}, [], "")
    text = summary_text(db.get_approval("r1"), "http://127.0.0.1:8701")
    assert len(text) <= 4096 and "diff truncated" in text


def test_offset_persisted_and_replay_ignored(db: HostDB, tg: FakeTelegram) -> None:
    tg.updates = [_press(10, callback_data(KEY, "a", "r1", SHA))]
    _bot(db, tg).poll_once(0)
    _bot(db, tg).poll_once(0)  # a new process (restart) on the same DB
    assert tg.calls("getUpdates")[-1]["offset"] == 11
    # the offset is lost and Telegram redelivers the old press after a reject arrived on the web
    db.kv_set("telegram_offset", "0")
    tg.updates = [_press(10, callback_data(KEY, "r", "r1", SHA))]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "approve"


def test_token_never_in_logged_errors(db: HostDB, caplog: pytest.LogCaptureFixture) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"ok": False})

    bot = TelegramBot(TOKEN, CHAT, KEY, db, httpx.Client(transport=httpx.MockTransport(fail)))
    with pytest.raises(Exception) as exc:
        bot.poll_once(0)
    assert TOKEN not in str(exc.value)
    assert TOKEN not in caplog.text


def test_bot_token_only_read_in_approval_package() -> None:
    allowed = REPO / "src" / "cifixer" / "approval"
    for p in (REPO / "src").rglob("*.py"):
        if "TELEGRAM_" in p.read_text(encoding="utf-8"):
            assert allowed in p.parents, p
    for p in (REPO / "scripts").rglob("*.py"):
        assert "TELEGRAM_" not in p.read_text(encoding="utf-8"), p
    assert not re.search(
        r"TELEGRAM_",
        (REPO / ".env.example")
        .read_text(encoding="utf-8")
        .replace("# Telegram settings live in .env.approval", ""),
    )


# ---- --whoami needs only the bot token (author fix request, 2026-12-05) ------------------------------


@pytest.mark.parametrize(
    "chat_line", ["", "TELEGRAM_APPROVER_CHAT_ID=\n", "TELEGRAM_APPROVER_CHAT_ID=replace-me\n"]
)
def test_settings_load_without_chat_id(tmp_path: Path, chat_line: str) -> None:
    from cifixer.approval.config import load_approval_settings

    env = tmp_path / ".env.approval"
    env.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n{chat_line}", encoding="utf-8")
    s = load_approval_settings(env_file=tmp_path / "none.env", approval_env=env)
    assert s.telegram_bot_token == TOKEN and s.telegram_approver_chat_id is None


def test_whoami_main_runs_without_chat_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cifixer.approval import telegram
    from cifixer.approval.config import load_approval_settings

    env = tmp_path / ".env.approval"
    env.write_text(
        f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_APPROVER_CHAT_ID=replace-me\n", encoding="utf-8"
    )
    monkeypatch.setattr(telegram, "load_approval_settings",
                        lambda: load_approval_settings(tmp_path / "none.env", env))  # fmt: skip
    upd = {"update_id": 1, "message": {"chat": {"id": CHAT, "first_name": "R"}, "text": "/start"}}
    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True, "result": [upd]})
    )
    real_client = httpx.Client
    monkeypatch.setattr(telegram.httpx, "Client", lambda **kw: real_client(transport=transport))
    telegram.main(["--whoami"])
    out = capsys.readouterr().out
    assert f"chat id {CHAT}" in out and TOKEN not in out


def test_polling_refuses_without_chat_id(tmp_path: Path) -> None:
    from cifixer.approval.config import ApprovalSettings
    from cifixer.approval.telegram import run_forever

    s = ApprovalSettings(approval_hmac_key="k" * 32, host_db_path=tmp_path / "h.sqlite",
                         telegram_bot_token=TOKEN)  # fmt: skip
    with pytest.raises(ValueError, match="TELEGRAM_APPROVER_CHAT_ID"):
        run_forever(s, HostDB(tmp_path / "h.sqlite"))


# ---- final review fix: a button press approves only the diff its message showed ---------------------


def test_old_message_cannot_approve_replaced_diff(db: HostDB, tg: FakeTelegram) -> None:
    old = callback_data(KEY, "a", "r1", SHA)  # button on the message that showed the first diff
    db.decide("r1", "reject", "use the helper", None, "web")
    db.record_approval_request(
        "r1", "bugsinpy:thefuck-10", "b" * 64, DIFF.replace("2", "3"), {}, [], ""
    )
    tg.updates = [_press(1, old)]
    _bot(db, tg).poll_once(0)
    row = db.get_approval("r1")
    assert (row.status, row.patch_sha256) == ("pending", "b" * 64)
    assert db.audit_events("r1", "telegram_refused")[-1].detail == {"reason": "mac"}
    # the new message's button works
    tg.updates = [_press(2, callback_data(KEY, "a", "r1", "b" * 64))]
    _bot(db, tg).poll_once(0)
    assert db.get_approval("r1").status == "approve"
