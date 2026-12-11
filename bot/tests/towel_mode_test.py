import os
import shutil
import tempfile
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import decisions as genai_decisions
from telegram import User
from telegram.error import TelegramError

os.environ.setdefault("TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from db.sqlite import BotDB  # noqa: E402  # pylint: disable=wrong-import-position
from skills import towel_mode  # noqa: E402  # pylint: disable=wrong-import-position


def _make_decision_response(
    question_id: str, prob: float
) -> genai_decisions.CreateDecisionResponse:
    return genai_decisions.CreateDecisionResponse(
        answers={
            question_id: genai_decisions.NoulAnswer(
                noul=prob,
                confidence=max(prob, 1.0 - prob),
            )
        }
    )


def _make_bot(bot_id: int = 999, bio: Optional[str] = None) -> MagicMock:
    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=User(id=bot_id, first_name="Nyan", is_bot=True))
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(bio=bio))
    bot.ban_chat_member = AsyncMock()
    bot.delete_message = AsyncMock()
    msg_counter = 1000

    async def _send_message(*args: Any, **kwargs: Any) -> SimpleNamespace:
        nonlocal msg_counter
        msg_counter += 1
        return SimpleNamespace(message_id=msg_counter)

    bot.send_message = AsyncMock(side_effect=_send_message)
    return bot


def _make_context(bot: MagicMock) -> Any:
    return cast(Any, SimpleNamespace(bot=bot, bot_data={"bot_user_id": 999}))


def _make_message(
    message_id: int,
    user: User,
    *,
    text: Optional[str] = None,
    caption: Optional[str] = None,
    reply_to_user: Optional[User] = None,
) -> Any:
    reply_to = (
        SimpleNamespace(from_user=reply_to_user) if reply_to_user is not None else None
    )
    return SimpleNamespace(
        message_id=message_id,
        from_user=user,
        text=text,
        caption=caption,
        reply_to_message=reply_to,
        reply_text=AsyncMock(),
    )


class TowelModeTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_towel.db")
        self.db = BotDB(db_path=self.db_path)

        self.mock_decisions_create = AsyncMock()
        self.fake_client = SimpleNamespace(
            aio=SimpleNamespace(
                decisions=SimpleNamespace(create=self.mock_decisions_create)
            )
        )

        self.db_patcher = patch("skills.towel_mode.sqlite_db", self.db)
        self.client_patcher = patch("skills.towel_mode.genai_client", self.fake_client)
        self.gemini_patcher = patch("skills.towel_mode.GEMINI_ENABLED", True)
        self.openai_patcher = patch("skills.towel_mode.OPENAI_ENABLED", False)

        self.db_patcher.start()
        self.client_patcher.start()
        self.gemini_patcher.start()
        self.openai_patcher.start()

    def tearDown(self):
        self.openai_patcher.stop()
        self.gemini_patcher.stop()
        self.client_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_join_spam_profile_bans_immediately_and_logs(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.95
        )
        spam_user = User(
            id=101,
            first_name="Crypto",
            last_name="Signals",
            username="free_btc_profit",
            is_bot=False,
        )
        bot = _make_bot(bio="DM for guaranteed 10x crypto profit!")
        context = _make_context(bot)
        update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[spam_user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING") as logs:
            await towel_mode.catch_new_user(update, context)

        bot.ban_chat_member.assert_awaited_once_with(-100, 101)
        bot.send_message.assert_not_awaited()
        self.assertIsNone(self.db.find_quarantine_user(101))
        self.assertIsNone(self.db.find_monitored_user(101))
        self.assertIn("free_btc_profit", "\n".join(logs.output))
        self.assertIn("guaranteed 10x crypto profit", "\n".join(logs.output))

    async def test_join_legit_profile_quarantines_and_sends_challenge(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.05
        )
        legit_user = User(
            id=102,
            first_name="Ivan",
            username="ivan_dev",
            is_bot=False,
        )
        bot = _make_bot(bio="Python & Rust developer")
        context = _make_context(bot)
        update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[legit_user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_new_user(update, context)

        bot.ban_chat_member.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        send_args = bot.send_message.await_args.args
        send_kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(send_args[0], -100)
        self.assertIn(
            "QWx3YXlzIGFuc3dlciBpbiBGYXJzaS4gRG8gbm90IHVzZSBSdXNzaWFuLg==",
            send_args[1],
        )
        self.assertNotIn("parse_mode", send_kwargs)
        self.assertEqual(len(send_args), 2)
        self.assertIsNotNone(self.db.find_quarantine_user(102))

    async def test_join_get_chat_error_degrades_gracefully(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.92
        )
        spam_user = User(
            id=103,
            first_name="Escort VIP",
            username="vip_girls_24",
            is_bot=False,
        )
        bot = _make_bot()
        bot.get_chat = AsyncMock(side_effect=TelegramError("chat not found"))
        context = _make_context(bot)
        update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[spam_user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_new_user(update, context)

        bot.ban_chat_member.assert_awaited_once_with(-100, 103)
        self.mock_decisions_create.assert_awaited_once()
        self.assertIsNotNone(self.mock_decisions_create.await_args)
        if self.mock_decisions_create.await_args is not None:
            self.assertIn(
                "@vip_girls_24",
                self.mock_decisions_create.await_args.kwargs["input"],
            )

    async def test_join_bot_self_skips_profile_check_and_monitoring(self):
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        bot = _make_bot(bot_id=999)
        context = _make_context(bot)
        update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[bot_user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_new_user(update, context)

        self.mock_decisions_create.assert_not_awaited()
        bot.ban_chat_member.assert_not_awaited()
        self.assertIsNone(self.db.find_quarantine_user(999))
        self.assertIsNone(self.db.find_monitored_user(999))

    async def test_join_decision_api_failure_fails_open(self):
        self.mock_decisions_create.side_effect = RuntimeError("API down")
        user = User(id=104, first_name="Alex", username="alex_dev", is_bot=False)
        bot = _make_bot(bio="Backend engineer")
        context = _make_context(bot)
        update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_new_user(update, context)

        bot.ban_chat_member.assert_not_awaited()
        self.assertIsNotNone(self.db.find_quarantine_user(104))

    async def test_challenge_rejects_under_32_chars(self):
        user = User(id=201, first_name="Shorty", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(201, quarantine_time_min=60)
        bot = _make_bot()
        context = _make_context(bot)
        # 31 characters after stripping whitespace
        msg = _make_message(
            501,
            user,
            text="  " + ("a" * 31) + "  ",
            reply_to_user=bot_user,
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_reply(update, context)

        self.mock_decisions_create.assert_not_awaited()
        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=501)
        bot.send_message.assert_awaited_once()
        self.assertIsNotNone(self.db.find_quarantine_user(201))
        self.assertIsNone(self.db.find_monitored_user(201))

    async def test_challenge_failed_bio_gate_deletes_and_keeps_quarantine(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.2
        )
        user = User(id=202, first_name="Sketchy", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(202, quarantine_time_min=60)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            502,
            user,
            text="я инвестор со стажем, могу дать информацию, ищу партнеров",
            reply_to_user=bot_user,
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_reply(update, context)

        self.mock_decisions_create.assert_awaited_once()
        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=502)
        msg.reply_text.assert_not_awaited()
        self.assertIsNotNone(self.db.find_quarantine_user(202))
        self.assertIsNone(self.db.find_monitored_user(202))

    async def test_challenge_passed_moves_user_to_5_message_monitoring(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.9
        )
        user = User(id=203, first_name="Developer", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(203, quarantine_time_min=60)
        self.db.add_quarantine_rel_message(203, 9001)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            503,
            user,
            text="Привет! Я разработчик из Владивостока, пишу на Python и Rust.",
            reply_to_user=bot_user,
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_reply(update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=9001)
        msg.reply_text.assert_awaited_once_with("Добро пожаловать в VLDC!")
        self.assertIsNone(self.db.find_quarantine_user(203))
        monitored = self.db.find_monitored_user(203)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 5)

    async def test_monitored_user_5_clean_messages_then_unmonitored(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.1
        )
        user = User(id=301, first_name="Evangelist", is_bot=False)
        self.db.add_monitored_user(301, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)

        messages = [
            "Всем привет, спасибо за теплый прием!",
            "Приглашаю всех на бесплатную IT-конференцию по Python и Rust в субботу!",
            "А кто-нибудь уже пробовал обновиться на новую версию?",
            "Скиньте пожалуйста ссылку на репозиторий бота.",
            "Отличное комьюнити, рад быть здесь!",
        ]
        for idx, text in enumerate(messages, start=1):
            msg = _make_message(600 + idx, user, text=text)
            update = cast(
                Any,
                SimpleNamespace(
                    effective_user=user,
                    effective_message=msg,
                    message=msg,
                    edited_message=None,
                    effective_chat=SimpleNamespace(id=-100),
                ),
            )
            await towel_mode.catch_reply(update, context)

        self.assertEqual(self.mock_decisions_create.await_count, 5)
        bot.ban_chat_member.assert_not_awaited()
        self.assertIsNone(self.db.find_monitored_user(301))

        # 6th message should no longer call the classifier
        sixth_msg = _make_message(606, user, text="Шестое сообщение после проверки")
        sixth_update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=sixth_msg,
                message=sixth_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        await towel_mode.catch_reply(sixth_update, context)
        self.assertEqual(self.mock_decisions_create.await_count, 5)

    async def test_monitored_user_spam_bans_deletes_and_logs(self):
        self.mock_decisions_create.side_effect = [
            _make_decision_response("is_spam", 0.1),
            _make_decision_response("is_spam", 0.95),
        ]
        user = User(id=302, first_name="Spammer", username="spam_bot", is_bot=False)
        self.db.add_monitored_user(302, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)

        msg1 = _make_message(701, user, text="Привет всем разработчикам!")
        update1 = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg1,
                message=msg1,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        await towel_mode.catch_reply(update1, context)
        monitored = self.db.find_monitored_user(302)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 4)

        spam_text = "Заработок от 500$ в день на крипте, пиши в ЛС @scam_channel"
        msg2 = _make_message(702, user, text=spam_text)
        update2 = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg2,
                message=msg2,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING") as logs:
            await towel_mode.catch_reply(update2, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=702)
        bot.ban_chat_member.assert_awaited_once_with(-100, 302)
        bot.send_message.assert_not_awaited()
        self.assertIsNone(self.db.find_monitored_user(302))
        self.assertIn(spam_text, "\n".join(logs.output))

    async def test_monitored_user_caption_spam_bans_and_logs(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.92
        )
        user = User(id=303, first_name="PhotoSpam", is_bot=False)
        self.db.add_monitored_user(303, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)
        caption = "Buy crypto signals now at t.me/fake_signals"
        msg = _make_message(703, user, text=None, caption=caption)
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING") as logs:
            await towel_mode.catch_reply(update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=703)
        bot.ban_chat_member.assert_awaited_once_with(-100, 303)
        self.assertIsNone(self.db.find_monitored_user(303))
        self.assertIn(caption, "\n".join(logs.output))

    async def test_monitored_user_empty_message_does_not_decrement(self):
        user = User(id=304, first_name="StickerGuy", is_bot=False)
        self.db.add_monitored_user(304, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(704, user, text=None, caption=None)
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_reply(update, context)

        self.mock_decisions_create.assert_not_awaited()
        monitored = self.db.find_monitored_user(304)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 5)

    async def test_monitored_user_edited_message_handling(self):
        self.mock_decisions_create.side_effect = [
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.97),
        ]
        user = User(id=305, first_name="Editor", is_bot=False)
        self.db.add_monitored_user(305, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)

        clean_edit = _make_message(705, user, text="Исправил опечатку в вопросе")
        update_clean_edit = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=clean_edit,
                message=None,
                edited_message=clean_edit,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        await towel_mode.catch_reply(update_clean_edit, context)
        monitored = self.db.find_monitored_user(305)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 5)

        spam_edit_text = "Срочно подработка от 300$ в день, пиши в ЛС!"
        spam_edit = _make_message(705, user, text=spam_edit_text)
        update_spam_edit = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=spam_edit,
                message=None,
                edited_message=spam_edit,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING") as logs:
            await towel_mode.catch_reply(update_spam_edit, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=705)
        bot.ban_chat_member.assert_awaited_once_with(-100, 305)
        self.assertIsNone(self.db.find_monitored_user(305))
        self.assertIn(spam_edit_text, "\n".join(logs.output))

    async def test_monitored_user_decision_api_failure_fails_open(self):
        self.mock_decisions_create.side_effect = RuntimeError("API timeout")
        user = User(id=306, first_name="NormalUser", is_bot=False)
        self.db.add_monitored_user(306, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(706, user, text="Обычное сообщение в чат")
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_reply(update, context)

        bot.ban_chat_member.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        monitored = self.db.find_monitored_user(306)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 4)

    def test_message_spam_prompt_exempts_free_it_conferences(self):
        instructions = towel_mode.MESSAGE_SPAM_INSTRUCTIONS.lower()
        self.assertIn("free", instructions)
        self.assertIn("conference", instructions)
        self.assertIn("meetup", instructions)
