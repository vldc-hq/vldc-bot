# pylint: disable=wrong-import-position
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.error import BadRequest
from telegram.ext import ApplicationBuilder, MessageHandler

os.environ.setdefault("TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from db.sqlite import BotDB  # noqa: E402
from skills.fools import add_fools_mode  # noqa: E402
from skills.roll import (  # noqa: E402
    FALSE_STARTS_KEY,
    LAST_ROLLER_KEY,
    REPEAT_ROLL_MUTE,
    _handle_false_start,  # pyright: ignore[reportPrivateUsage]
    _register_roll_attempt,  # pyright: ignore[reportPrivateUsage]
    roll,
)
from typing_utils import App  # noqa: E402


class RollTurnTest(TestCase):
    def test_users_must_take_turns(self):
        context = cast(Any, SimpleNamespace(chat_data={}))

        self.assertEqual(_register_roll_attempt(context, 1), 0)
        self.assertEqual(_register_roll_attempt(context, 1), 1)
        self.assertEqual(_register_roll_attempt(context, 1), 2)
        self.assertEqual(_register_roll_attempt(context, 2), 0)
        self.assertEqual(_register_roll_attempt(context, 1), 0)
        self.assertEqual(_register_roll_attempt(context, 1), 1)

    def test_turns_are_tracked_per_chat(self):
        first_chat = cast(Any, SimpleNamespace(chat_data={}))
        second_chat = cast(Any, SimpleNamespace(chat_data={}))

        self.assertEqual(_register_roll_attempt(first_chat, 1), 0)
        self.assertEqual(_register_roll_attempt(first_chat, 1), 1)
        self.assertEqual(_register_roll_attempt(second_chat, 1), 0)


class RepeatRollTest(IsolatedAsyncioTestCase):
    async def test_first_false_start_warns_and_second_one_mutes(self):
        user = User(id=1, first_name="Impatient", is_bot=False)
        message = SimpleNamespace(message_id=10)
        update = cast(
            Any,
            SimpleNamespace(
                message=message,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        bot = AsyncMock()
        context = cast(Any, SimpleNamespace(bot=bot, job_queue=None))

        with (
            patch("skills.roll.mute_user_for_time", new=AsyncMock()) as mute,
            patch("skills.roll.cleanup_queue_update") as cleanup,
        ):
            await _handle_false_start(update, context, user, 1)
            mute.assert_not_awaited()
            self.assertIn("Придержи лапу", bot.send_message.await_args.args[1])

            await _handle_false_start(update, context, user, 2)

        mute.assert_awaited_once_with(update, context, user, REPEAT_ROLL_MUTE)
        self.assertEqual(REPEAT_ROLL_MUTE.total_seconds(), 5 * 60)
        self.assertIn(
            "без почестей и гусарских дней", bot.send_message.await_args.args[1]
        )
        self.assertEqual(cleanup.call_count, 2)
        for cleanup_call in cleanup.call_args_list:
            self.assertEqual(cleanup_call.args[0], context.job_queue)
            self.assertIs(cleanup_call.args[1], message)
            self.assertEqual(cleanup_call.args[3], 120)
            self.assertEqual(
                cleanup_call.kwargs,
                {"remove_cmd": True, "remove_reply": False},
            )

    async def test_repeat_roll_does_not_touch_barrel_or_hussar_stats(self):
        user = User(id=1, first_name="Impatient", is_bot=False)
        message = SimpleNamespace(message_id=10)
        update = cast(
            Any,
            SimpleNamespace(
                message=message,
                effective_chat=SimpleNamespace(id=-100),
                effective_user=user,
            ),
        )
        context = cast(
            Any,
            SimpleNamespace(
                chat_data={LAST_ROLLER_KEY: user.id, FALSE_STARTS_KEY: 0},
                bot=AsyncMock(),
            ),
        )

        with (
            patch("skills.roll._handle_false_start", new=AsyncMock()) as handle,
            patch("skills.roll._shot") as shot,
            patch("skills.roll.db") as database,
        ):
            await roll(update, context)

        handle.assert_awaited_once_with(update, context, user, 1)
        shot.assert_not_called()
        database.find_hussar.assert_not_called()


class AdminRollTest(IsolatedAsyncioTestCase):
    async def test_only_a_lethal_admin_roll_starts_personal_fools(self):
        chat = Chat(-100, "supergroup")
        bot = AsyncMock()
        with TemporaryDirectory() as temp_dir:
            database = BotDB(str(Path(temp_dir) / "roll.db"))
            for user_id, status, hit in (
                (1, "administrator", True),
                (2, "creator", True),
                (3, "member", True),
                (4, "administrator", False),
            ):
                with self.subTest(status=status, hit=hit):
                    user = User(user_id, "Hussar", False)
                    update = Update(
                        user_id,
                        message=Message(
                            user_id, datetime.now(timezone.utc), chat, from_user=user
                        ),
                    )
                    bot.get_chat_member.return_value = SimpleNamespace(status=status)
                    context = cast(
                        Any, SimpleNamespace(bot=bot, chat_data={}, job_queue=None)
                    )
                    with (
                        patch("skills.roll.db", database),
                        patch("skills.roll.time", return_value=1000),
                        patch("skills.roll._shot", return_value=(hit, 4)),
                        patch(
                            "skills.roll.mute_user_for_time", new=AsyncMock()
                        ) as mute,
                    ):
                        await roll(update, context)

                    personal = hit and status in ("administrator", "creator")
                    record = database.find_hussar(user_id)
                    assert record is not None
                    self.assertEqual(record["dead_counter"], int(hit))
                    self.assertEqual(
                        record["total_time_in_club"],
                        32 * 3600 if hit and not personal else 0,
                    )
                    self.assertEqual(mute.await_count, int(hit and not personal))
                    reopened = BotDB(database.db_path)
                    self.assertEqual(
                        reopened.is_roll_fools_active(chat.id, user_id, 1000), personal
                    )
                    self.assertFalse(reopened.is_roll_fools_active(-101, user_id, 1000))
                    self.assertFalse(
                        reopened.is_roll_fools_active(
                            chat.id, user_id, 1000 + 32 * 3600
                        )
                    )
                    if personal:
                        self.assertNotIn("boom!", bot.send_message.await_args.args[1])

    async def test_personal_fools_routes_text_and_keeps_original_on_error(self):
        app = cast(App, cast(Any, ApplicationBuilder()).token("123:test-token").build())
        chat = Chat(-100, "supergroup")
        now = datetime.now(timezone.utc)
        admin = User(1, "Hussar", False)
        message = Message(10, now, chat, from_user=admin, text="Привет")
        update = Update(1, message=message)
        bot = AsyncMock()
        message.set_bot(bot)
        with TemporaryDirectory() as temp_dir:
            store = BotDB(str(Path(temp_dir) / "roll.db"))
            store.set_roll_fools(chat.id, admin.id, 1060)
            with (
                patch("skills.fools.db", store),
                patch("skills.fools.time", return_value=1000) as clock,
                patch(
                    "skills.fools.traduki",
                    side_effect=[RuntimeError(), "Salut", "Salut"],
                ) as translate,
            ):
                add_fools_mode(app, 1)
                handler = app.handlers[1][-1]
                assert isinstance(handler, MessageHandler)
                self.assertTrue(handler.check_update(update))
                for other in (
                    Message(
                        11, now, chat, from_user=User(2, "Other", False), text="Привет"
                    ),
                    Message(
                        12,
                        now,
                        Chat(-101, "supergroup"),
                        from_user=admin,
                        text="Привет",
                    ),
                    Message(13, now, chat, from_user=admin),
                    Message(
                        14,
                        now,
                        chat,
                        from_user=admin,
                        text="/roll",
                        entities=[MessageEntity("bot_command", 0, 5)],
                    ),
                ):
                    self.assertFalse(
                        handler.check_update(Update(other.message_id, message=other))
                    )
                clock.return_value = 1060
                self.assertFalse(handler.check_update(update))
                clock.return_value = 1000

                context = cast(Any, SimpleNamespace(bot=bot))
                await handler.callback(update, context)
                bot.send_message.assert_not_awaited()
                bot.delete_message.assert_not_awaited()

                bot.delete_message.side_effect = BadRequest("cannot delete")
                await handler.callback(update, context)
                bot.send_message.assert_not_awaited()
                bot.reset_mock(side_effect=True)

                await handler.callback(update, context)
                self.assertEqual(translate.call_count, 3)
                self.assertIn(
                    "Hussar: Salut", bot.send_message.await_args.kwargs["text"]
                )
                bot.delete_message.assert_awaited_once()
                self.assertLess(
                    next(
                        i
                        for i, call in enumerate(bot.mock_calls)
                        if call[0] == "delete_message"
                    ),
                    next(
                        i
                        for i, call in enumerate(bot.mock_calls)
                        if call[0] == "send_message"
                    ),
                )
