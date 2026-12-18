# pylint: disable=wrong-import-position
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import User

os.environ.setdefault("TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from db.sqlite import BotDB  # noqa: E402
from skills import voteban as voteban_skill  # noqa: E402
from skills.voteban import (  # noqa: E402
    POLL_SECONDS,
    _expire_vote,  # pyright: ignore[reportPrivateUsage]
    _votes,  # pyright: ignore[reportPrivateUsage]
    format_duration,
    parse_ban_duration,
    voteban,
    vote_answer,
)

ALICE = User(1, "Alice", False)
BOB = User(2, "Bob", False)
CAROL = User(3, "Carol", False)
CHAT_ID = -100


@pytest.fixture(name="store", autouse=True)
def vote_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[BotDB]:
    store = BotDB(str(tmp_path / "vote.db"))
    monkeypatch.setattr(voteban_skill, "db", store)
    monkeypatch.delenv("VOTEBAN_VOTES", raising=False)
    monkeypatch.delenv("VOTEBAN_DURATION", raising=False)
    _votes.clear()
    yield store
    _votes.clear()


def make_context() -> Any:
    bot = AsyncMock()
    bot.send_poll.return_value = SimpleNamespace(
        message_id=42, poll=SimpleNamespace(id="poll-1")
    )
    return SimpleNamespace(
        bot=bot,
        job_queue=SimpleNamespace(run_once=Mock()),
        args=[],
    )


def make_command_update(target: User = BOB) -> Any:
    command = SimpleNamespace(
        message_id=10,
        reply_to_message=SimpleNamespace(message_id=9, from_user=target),
        reply_text=AsyncMock(),
    )
    return cast(
        Any,
        SimpleNamespace(
            message=command,
            effective_chat=SimpleNamespace(id=CHAT_ID),
            effective_user=ALICE,
        ),
    )


def make_answer(user: User, option_ids: list[int]) -> Any:
    return cast(
        Any,
        SimpleNamespace(
            poll_answer=SimpleNamespace(
                poll_id="poll-1", user=user, option_ids=option_ids
            )
        ),
    )


def test_first_vote_sends_meme_and_poll(store: BotDB):
    context = make_context()
    update = make_command_update()

    asyncio.run(voteban(update, context))

    context.bot.send_voice.assert_awaited_once()
    context.bot.send_poll.assert_awaited_once()
    poll_args = context.bot.send_poll.await_args
    assert poll_args.args[0] == CHAT_ID
    assert poll_args.args[1] == "🔨 Забанить Bob на 1д?"
    assert poll_args.kwargs["is_anonymous"] is False
    assert poll_args.kwargs["open_period"] == POLL_SECONDS
    assert store.has_voteban_target(BOB.id)
    vote = _votes["poll-1"]
    assert vote.required == 5
    context.job_queue.run_once.assert_called_once()


def test_second_vote_for_same_target_skips_meme(store: BotDB):
    first = make_context()
    asyncio.run(voteban(make_command_update(), first))
    _votes.clear()

    second = make_context()
    asyncio.run(voteban(make_command_update(), second))

    second.bot.send_voice.assert_not_awaited()
    second.bot.send_poll.assert_awaited_once()
    assert store.has_voteban_target(BOB.id)


def test_enough_votes_bans_target(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VOTEBAN_VOTES", "2")
    context = make_context()
    context.args = ["2h"]
    asyncio.run(voteban(make_command_update(), context))

    asyncio.run(vote_answer(make_answer(ALICE, [0]), context))
    context.bot.ban_chat_member.assert_not_awaited()

    asyncio.run(vote_answer(make_answer(CAROL, [0]), context))

    context.bot.stop_poll.assert_awaited_once_with(CHAT_ID, 42)
    ban_args = context.bot.ban_chat_member.await_args
    assert ban_args.args == (CHAT_ID, BOB.id)
    until = ban_args.kwargs["until_date"]
    left = (until - datetime.now(timezone.utc)).total_seconds()
    assert 2 * 3600 - 10 < left <= 2 * 3600
    text = context.bot.send_message.await_args.args[1]
    assert "Bob забанен на 2ч" in text
    assert "2/2" in text
    assert not _votes


def test_target_vote_and_retraction_do_not_count(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VOTEBAN_VOTES", "2")
    context = make_context()
    asyncio.run(voteban(make_command_update(), context))

    asyncio.run(vote_answer(make_answer(BOB, [0]), context))
    asyncio.run(vote_answer(make_answer(ALICE, [0]), context))
    asyncio.run(vote_answer(make_answer(ALICE, []), context))

    context.bot.ban_chat_member.assert_not_awaited()
    assert _votes["poll-1"].voters == set()

    asyncio.run(vote_answer(make_answer(ALICE, [0]), context))
    asyncio.run(vote_answer(make_answer(CAROL, [0]), context))
    context.bot.ban_chat_member.assert_awaited_once()


def test_expired_vote_reports_failure():
    context = make_context()
    asyncio.run(voteban(make_command_update(), context))
    context.job = SimpleNamespace(data="poll-1")

    asyncio.run(_expire_vote(context))

    assert not _votes
    text = context.bot.send_message.await_args.args[1]
    assert "Bob выжил" in text
    assert "0/5" in text
    context.bot.ban_chat_member.assert_not_awaited()


def test_voteban_requires_a_reply():
    message = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
    update = cast(
        Any,
        SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=CHAT_ID),
            effective_user=ALICE,
        ),
    )

    asyncio.run(voteban(update, make_context()))

    text = message.reply_text.await_args.args[0]
    assert "/voteban" in text


def test_duration_parsing_and_clamps(monkeypatch: pytest.MonkeyPatch):
    assert parse_ban_duration(["2h 30m"]) == timedelta(hours=2, minutes=30)
    assert parse_ban_duration([]) == timedelta(days=1)
    assert parse_ban_duration(["1s"]) == timedelta(minutes=1)
    assert parse_ban_duration(["400d"]) == timedelta(days=365)
    assert parse_ban_duration(["php sucks!"]) == timedelta(days=1)

    monkeypatch.setenv("VOTEBAN_DURATION", "3d")
    assert parse_ban_duration([]) == timedelta(days=3)


def test_format_duration():
    assert format_duration(timedelta(days=2, hours=3, minutes=4)) == "2д 3ч 4мин"
    assert format_duration(timedelta(seconds=5)) == "5сек"
