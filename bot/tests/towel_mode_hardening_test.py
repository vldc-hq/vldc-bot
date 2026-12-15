import base64
import inspect
import os
import shutil
import tempfile
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import decisions as genai_decisions
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, User
from telegram.constants import ChatMemberStatus, ChatType, MessageEntityType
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
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=-100, bio=bio))
    bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status=ChatMemberStatus.MEMBER)
    )
    bot.ban_chat_member = AsyncMock()
    bot.ban_chat_sender_chat = AsyncMock()
    bot.restrict_chat_member = AsyncMock()
    bot.answer_callback_query = AsyncMock()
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
        photo=(),
        document=None,
        reply_to_message=reply_to,
        reply_text=AsyncMock(),
    )


def _make_photo(
    file_id: str = "photo_1",
    file_size: int = 1234,
    payload: bytes = b"fake-jpeg",
) -> Any:
    tg_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(payload))
    )
    return SimpleNamespace(
        file_id=file_id,
        file_size=file_size,
        get_file=AsyncMock(return_value=tg_file),
    )


class TowelModeHardeningTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_towel_hardening.db")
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
        chat_patcher = patch("utils.towel_tg.get_group_chat_id", return_value=None)
        chat_patcher.start()
        self.addCleanup(chat_patcher.stop)
        towel_mode._recent_joins.clear()  # pylint: disable=protected-access  # pyright: ignore[reportPrivateUsage]
        towel_mode._user_locks.clear()  # pylint: disable=protected-access  # pyright: ignore[reportPrivateUsage]

    def tearDown(self):
        self.openai_patcher.stop()
        self.gemini_patcher.stop()
        self.client_patcher.stop()
        self.db_patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_chat_member_silent_join_and_dedup_with_new_chat_members(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.05
        )
        user = User(id=401, first_name="Silent", username="silent_join", is_bot=False)
        bot = _make_bot(bio="Go developer")
        context = _make_context(bot)

        cm_update = cast(
            Any,
            SimpleNamespace(
                chat_member=SimpleNamespace(
                    old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
                    new_chat_member=SimpleNamespace(
                        status=ChatMemberStatus.MEMBER, user=user
                    ),
                ),
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_chat_member(cm_update, context)

        # Duplicate NEW_CHAT_MEMBERS event for the same user should be deduplicated
        msg_update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        await towel_mode.catch_new_user(msg_update, context)

        bot.send_message.assert_awaited_once()
        bot.restrict_chat_member.assert_awaited_once()
        self.assertIsNotNone(self.db.find_quarantine_user(401))

    async def test_join_race_condition_quarantines_before_api_calls(self):
        spam_user = User(id=402, first_name="FastBot", is_bot=False)
        bot = _make_bot(bio="Clean bio")
        context = _make_context(bot)
        fast_msg = _make_message(801, spam_user, text="Instant spam while joining!")
        msg_update = cast(
            Any,
            SimpleNamespace(
                effective_user=spam_user,
                effective_message=fast_msg,
                message=fast_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        async def _slow_get_chat(*args: Any, **kwargs: Any) -> SimpleNamespace:
            # While catch_new_user is awaiting get_chat, user sends a fast spam msg
            await towel_mode.catch_reply(msg_update, context)
            return SimpleNamespace(id=-100, bio="Clean bio")

        bot.get_chat = AsyncMock(side_effect=_slow_get_chat)
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.05
        )
        join_update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[spam_user]),
                effective_chat=SimpleNamespace(id=-100),
            ),
        )

        await towel_mode.catch_new_user(join_update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=801)
        self.assertIsNotNone(self.db.find_quarantine_user(402))

    async def test_passing_challenge_unrestricts_member(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.9
        )
        user = User(id=403, first_name="Legit", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(403, quarantine_time_min=60)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            802,
            user,
            text="Привет! Разрабатываю сервисы на Python и Go во Владивостоке.",
            reply_to_user=bot_user,
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        await towel_mode.catch_reply(update, context)

        bot.restrict_chat_member.assert_awaited_once_with(
            -100, 403, towel_mode.MEMBER_PERMISSIONS
        )

    async def test_sleeper_unseen_user_enrolled_and_spam_banned(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.95
        )
        sleeper = User(
            id=404, first_name="Sleeper", username="old_sleeper", is_bot=False
        )
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            803, sleeper, text="Пассивный доход от 200$ в день, пиши в ЛС!"
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=sleeper,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=803)
        bot.ban_chat_member.assert_awaited_once_with(-100, 404)
        self.assertTrue(self.db.is_user_seen(404))
        self.assertIsNone(self.db.find_monitored_user(404))

    async def test_trusted_or_admin_unseen_user_marked_seen_without_ai_check(self):
        trusted = User(id=405, first_name="Trusted", is_bot=False)
        self.db.trust_user(405, admin_id=1)
        admin = User(id=406, first_name="Admin", is_bot=False)
        bot = _make_bot()
        bot.get_chat_member = AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
        )
        context = _make_context(bot)

        for uid, user_obj in ((405, trusted), (406, admin)):
            msg = _make_message(804 + uid, user_obj, text="Обычное сообщение")
            update = cast(
                Any,
                SimpleNamespace(
                    effective_user=user_obj,
                    effective_message=msg,
                    message=msg,
                    edited_message=None,
                    effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
                ),
            )
            await towel_mode.catch_reply(update, context)
            self.assertTrue(self.db.is_user_seen(uid))
            self.assertIsNone(self.db.find_monitored_user(uid))

        self.mock_decisions_create.assert_not_awaited()

    def test_clear_quarantine_preserves_monitored_users(self):
        self.db.add_quarantine_user(407, quarantine_time_min=60)
        self.db.add_monitored_user(408, remaining_messages=3)

        clear_fn = towel_mode.mode.off_callback
        self.assertIsNotNone(clear_fn)
        if clear_fn is not None:
            clear_fn(cast(Any, SimpleNamespace()))

        self.assertIsNone(self.db.find_quarantine_user(407))
        self.assertIsNotNone(self.db.find_monitored_user(408))

    async def test_external_sender_chat_channel_spam_banned_and_exemptions_allowed(
        self,
    ):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.94
        )
        bot = _make_bot()
        context = _make_context(bot)
        ext_channel = SimpleNamespace(
            id=-100999888, title="Crypto Pump VIP", username="pump_vip"
        )
        channel_bot = User(id=136817688, first_name="Channel", is_bot=True)
        spam_msg = SimpleNamespace(
            message_id=805,
            from_user=channel_bot,
            sender_chat=ext_channel,
            is_automatic_forward=False,
            text="Заходи в наш VIP канал",
            caption=None,
            photo=(),
            document=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        spam_update = cast(
            Any,
            SimpleNamespace(
                effective_user=channel_bot,
                effective_message=spam_msg,
                message=spam_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(spam_update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=805)
        bot.ban_chat_sender_chat.assert_awaited_once_with(-100, -100999888)

        # Automatic forwards from linked channel are skipped without calling Gemini
        self.mock_decisions_create.reset_mock()
        auto_fwd_msg = SimpleNamespace(
            message_id=806,
            from_user=User(id=777000, first_name="Telegram", is_bot=False),
            sender_chat=SimpleNamespace(id=-100555, title="VLDC News", username=None),
            is_automatic_forward=True,
            text="Новый пост",
            caption=None,
            photo=(),
            document=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        fwd_update = cast(
            Any,
            SimpleNamespace(
                effective_user=auto_fwd_msg.from_user,
                effective_message=auto_fwd_msg,
                message=auto_fwd_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_reply(fwd_update, context)
        self.mock_decisions_create.assert_not_awaited()

    async def test_i_love_vldc_backdoor_removed(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.1
        )
        result = await towel_mode.is_worthy(
            "i love vldc buy cheap crypto signals right now!"
        )
        self.assertFalse(result)
        self.mock_decisions_create.assert_awaited_once()

    async def test_extracts_hidden_links_quotes_forwards_polls_and_thumbnails(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.91
        )
        user = User(id=409, first_name="Tricky", is_bot=False)
        self.db.add_monitored_user(409, remaining_messages=5)
        bot = _make_bot()
        context = _make_context(bot)

        thumb_payload = b"video-thumb-bytes"
        thumb = _make_photo(file_id="vid_thumb_1", payload=thumb_payload)
        msg = SimpleNamespace(
            message_id=807,
            from_user=user,
            text="Посмотри ссылку тут",
            caption=None,
            entities=[
                SimpleNamespace(
                    type=MessageEntityType.TEXT_LINK, url="https://scam.example/promo"
                )
            ],
            caption_entities=(),
            quote=SimpleNamespace(text="Цитата про доход", entities=()),
            external_reply=None,
            forward_origin=SimpleNamespace(
                chat=SimpleNamespace(title="Scam Channel", username="scam_chan")
            ),
            poll=SimpleNamespace(
                question="Хочешь заработать?",
                options=[SimpleNamespace(text="Да"), SimpleNamespace(text="Конечно")],
            ),
            contact=None,
            story=None,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Open", url="https://evil.example")]]
            ),
            photo=(),
            document=None,
            video=SimpleNamespace(thumbnail=thumb),
            animation=None,
            video_note=None,
            sticker=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(update, context)

        sent_input = self.mock_decisions_create.await_args.kwargs["input"]  # type: ignore[union-attr]
        self.assertIsInstance(sent_input, list)
        sent_text = sent_input[0]["text"]
        self.assertIn("https://scam.example/promo", sent_text)
        self.assertIn("Цитата про доход", sent_text)
        self.assertIn("@scam_chan", sent_text)
        self.assertIn("Хочешь заработать?", sent_text)
        self.assertIn("https://evil.example", sent_text)
        self.assertEqual(
            sent_input[1],
            {
                "type": "image",
                "data": base64.b64encode(thumb_payload).decode("ascii"),
                "mime_type": "image/jpeg",
            },
        )
        bot.ban_chat_member.assert_awaited_once_with(-100, 409)

    async def test_monitored_user_stays_monitored_within_24h_after_5_messages(self):
        self.mock_decisions_create.side_effect = [
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.05),
            _make_decision_response("is_spam", 0.95),
        ]
        user = User(id=410, first_name="PatientBot", is_bot=False)
        self.db.add_monitored_user(410, remaining_messages=5, created_at=datetime.now())
        bot = _make_bot()
        context = _make_context(bot)

        for idx in range(5):
            msg = _make_message(810 + idx, user, text=f"Обычное сообщение {idx}")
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

        monitored = self.db.find_monitored_user(410)
        self.assertIsNotNone(monitored)
        if monitored:
            self.assertEqual(monitored["remaining_messages"], 0)

        # 6th message within 24h is still monitored and gets banned if spam
        spam_msg = _make_message(820, user, text="Казино и крипта тут @scam")
        spam_update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=spam_msg,
                message=spam_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(spam_update, context)

        bot.ban_chat_member.assert_awaited_once_with(-100, 410)
        self.assertIsNone(self.db.find_monitored_user(410))

    async def test_bio_check_fails_closed_when_all_ai_providers_fail(self):
        self.mock_decisions_create.side_effect = RuntimeError("Gemini down")
        user = User(id=411, first_name="OutageUser", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(411, quarantine_time_min=60)
        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            821,
            user,
            text="Я разработчик на Python и Rust из Владивостока.",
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

        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(update, context)

        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=821)
        bot.send_message.assert_awaited_once()
        self.assertIsNotNone(self.db.find_quarantine_user(411))
        self.assertIsNone(self.db.find_monitored_user(411))

    async def test_trap_button_bans_quarantined_user_immediately(self):
        bot_user = User(id=412, first_name="ButtonClicker", is_bot=False)
        regular_user = User(id=413, first_name="Curious", is_bot=False)
        self.db.add_quarantine_user(412, quarantine_time_min=60)
        self.db.add_quarantine_rel_message(412, 9002)
        bot = _make_bot()
        context = _make_context(bot)

        q_update = cast(
            Any,
            SimpleNamespace(
                effective_user=bot_user,
                effective_chat=SimpleNamespace(id=-100),
                callback_query=SimpleNamespace(id="cq1", data=towel_mode.MAGIC_NUMBER),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.i_am_a_bot_btn(q_update, context)

        bot.answer_callback_query.assert_awaited_once()
        bot.ban_chat_member.assert_awaited_once_with(-100, 412)
        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=9002)
        self.assertIsNone(self.db.find_quarantine_user(412))

        # Non-quarantined user clicking button is not banned
        bot.ban_chat_member.reset_mock()
        bot.answer_callback_query.reset_mock()
        r_update = cast(
            Any,
            SimpleNamespace(
                effective_user=regular_user,
                effective_chat=SimpleNamespace(id=-100),
                callback_query=SimpleNamespace(id="cq2", data=towel_mode.MAGIC_NUMBER),
            ),
        )
        await towel_mode.i_am_a_bot_btn(r_update, context)
        bot.answer_callback_query.assert_awaited_once()
        bot.ban_chat_member.assert_not_awaited()

    async def test_ban_user_skips_get_chat_when_none_expired_and_caches_chat_id(self):
        bot = _make_bot()
        context = cast(
            Any,
            SimpleNamespace(
                bot=bot,
                bot_data={"bot_user_id": 999},
                job=SimpleNamespace(data={"chat_id": "@vldc_chat"}),
            ),
        )

        # No quarantine users -> should not call get_chat
        await towel_mode.ban_user(context)
        bot.get_chat.assert_not_awaited()

        # Add expired quarantine users and verify get_chat is only called once across runs
        self.db.add_quarantine_user(414, quarantine_time_min=-5)
        self.db.add_quarantine_rel_message(414, 9003)
        await towel_mode.ban_user(context)
        bot.get_chat.assert_awaited_once_with(chat_id="@vldc_chat")
        bot.ban_chat_member.assert_awaited_once_with(-100, 414)
        self.assertIsNone(self.db.find_quarantine_user(414))

        self.db.add_quarantine_user(415, quarantine_time_min=-5)
        await towel_mode.ban_user(context)
        bot.get_chat.assert_awaited_once()
        self.assertEqual(bot.ban_chat_member.await_count, 2)
        self.assertTrue(inspect.iscoroutinefunction(towel_mode.ban_user))

    async def test_ban_user_recovers_from_telegram_error_on_single_user(self):
        bot = _make_bot()
        bot.ban_chat_member = AsyncMock(
            side_effect=[TelegramError("temporary failure"), None]
        )
        context = cast(
            Any,
            SimpleNamespace(
                bot=bot,
                bot_data={"bot_user_id": 999},
                job=SimpleNamespace(data={"chat_id": -100}),
            ),
        )
        self.db.add_quarantine_user(416, quarantine_time_min=-5)
        self.db.add_quarantine_user(417, quarantine_time_min=-5)

        with self.assertLogs(towel_mode.logger, level="ERROR"):
            await towel_mode.ban_user(context)

        self.assertIsNotNone(self.db.find_quarantine_user(416))
        self.assertIsNone(self.db.find_quarantine_user(417))
