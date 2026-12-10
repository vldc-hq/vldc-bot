# pyright: reportPrivateUsage=false
# pylint: disable=protected-access
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from telegram import Update, User
from telegram.ext import Application

from db.sqlite import BotDB


def test_group_admin_switch_reaches_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKEN", "123:fake-token")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("CHAT_ID", "-100")
    from skills import spam_detector as skill  # pylint: disable=import-outside-toplevel

    db = BotDB(str(tmp_path / "dispatch.db"))
    monkeypatch.setattr(skill, "sqlite_db", db)
    app = Application.builder().token("123:fake-token").build()
    skill.add_spam_detector(app, 1)
    app._initialized = True
    object.__setattr__(
        app.bot, "_bot_user", User(123, "Bot", True, username="test_bot")
    )
    update = Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": -100, "type": "supergroup"},
                "from": {"id": 44, "first_name": "Admin", "is_bot": False},
                "text": "/spam_detector_jev",
                "entities": [{"type": "bot_command", "offset": 0, "length": 18}],
            },
        },
        app.bot,
    )
    send = AsyncMock()

    async def _dispatch() -> None:
        await app.process_update(update)
        for _ in range(3):
            await asyncio.sleep(0)

    with (
        patch("handlers.is_admin", AsyncMock(return_value=True)),
        patch.object(type(app.bot), "send_message", send),
    ):
        asyncio.run(_dispatch())
    assert send.await_args is not None
    assert "jev" in send.await_args.args[1]
