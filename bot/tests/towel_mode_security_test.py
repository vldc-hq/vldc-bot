import asyncio
import os
import shutil
import tempfile
from datetime import timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import decisions as genai_decisions
from telegram import ChatPermissions, User
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, TelegramError

from utils.towel_content import extract_message_text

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


def _make_context(bot: MagicMock, bot_id: Optional[int] = 999) -> Any:
    bot_data: dict[str, Any] = {}
    if bot_id is not None:
        bot_data["bot_user_id"] = bot_id
    return cast(Any, SimpleNamespace(bot=bot, bot_data=bot_data))


def _make_message(
    message_id: int,
    user: User,
    *,
    text: Optional[str] = None,
    reply_to_message: Any = None,
) -> Any:
    return SimpleNamespace(
        message_id=message_id,
        from_user=user,
        text=text,
        caption=None,
        photo=(),
        document=None,
        reply_to_message=reply_to_message,
        reply_text=AsyncMock(),
    )


class TowelModeSecurityTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test_towel_security.db")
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

    async def test_cross_chat_updates_are_ignored(self):
        user = User(id=501, first_name="CrossChat", is_bot=False)
        bot = _make_bot()
        context = _make_context(bot)

        with patch("utils.towel_tg.get_group_chat_id", return_value="-100"):
            foreign_join = cast(
                Any,
                SimpleNamespace(
                    message=SimpleNamespace(new_chat_members=[user]),
                    effective_chat=SimpleNamespace(id=-200, type=ChatType.SUPERGROUP),
                ),
            )
            await towel_mode.catch_new_user(foreign_join, context)

            foreign_msg = _make_message(901, user, text="Spam in another group")
            foreign_reply = cast(
                Any,
                SimpleNamespace(
                    effective_user=user,
                    effective_message=foreign_msg,
                    message=foreign_msg,
                    edited_message=None,
                    effective_chat=SimpleNamespace(id=-200, type=ChatType.SUPERGROUP),
                ),
            )
            await towel_mode.catch_reply(foreign_reply, context)

            foreign_cb = cast(
                Any,
                SimpleNamespace(
                    effective_user=user,
                    effective_chat=SimpleNamespace(id=-200, type=ChatType.SUPERGROUP),
                    callback_query=SimpleNamespace(
                        id="cq", data=towel_mode.MAGIC_NUMBER
                    ),
                ),
            )
            await towel_mode.i_am_a_bot_btn(foreign_cb, context)

        self.assertIsNone(self.db.find_quarantine_user(501))
        self.assertIsNone(self.db.find_monitored_user(501))
        bot.send_message.assert_not_awaited()
        bot.ban_chat_member.assert_not_awaited()

        with patch("utils.towel_tg.get_group_chat_id", return_value="@vldc_chat"):
            self.mock_decisions_create.return_value = _make_decision_response(
                "is_profile_spam", 0.05
            )
            vldc_join = cast(
                Any,
                SimpleNamespace(
                    message=SimpleNamespace(new_chat_members=[user]),
                    effective_chat=SimpleNamespace(
                        id=-100, type=ChatType.SUPERGROUP, username="vldc_chat"
                    ),
                ),
            )
            await towel_mode.catch_new_user(vldc_join, context)
            self.assertIsNotNone(self.db.find_quarantine_user(501))

    async def test_challenge_rejects_unrelated_bot_message_and_screening_state(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.95
        )
        user = User(id=502, first_name="Sneaky", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        bot = _make_bot()
        context = _make_context(bot)

        # Screening state rejects any reply
        self.db.add_quarantine_user(502, 60, state="screening", generation="gen-screen")
        early_msg = _make_message(
            902,
            user,
            text="Я разработчик на Python из Владивостока с опытом.",
            reply_to_message=SimpleNamespace(message_id=500, from_user=bot_user),
        )
        early_update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=early_msg,
                message=early_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_reply(early_update, context)
        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=902)
        self.assertIsNotNone(self.db.find_quarantine_user(502))

        # Ready state with challenge_message_id=1001 rejects reply to unrelated msg 500
        self.db.set_quarantine_challenge(502, 1001, 60, generation="gen-screen")
        bot.delete_message.reset_mock()
        await towel_mode.catch_reply(early_update, context)
        bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=902)
        self.assertIsNotNone(self.db.find_quarantine_user(502))

        # Replying to actual challenge message 1001 succeeds
        valid_msg = _make_message(
            903,
            user,
            text="Я разработчик на Python из Владивостока с опытом.",
            reply_to_message=SimpleNamespace(message_id=1001, from_user=bot_user),
        )
        valid_update = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_message=valid_msg,
                message=valid_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_reply(valid_update, context)
        self.assertIsNone(self.db.find_quarantine_user(502))
        self.assertIsNotNone(self.db.find_monitored_user(502))

    async def test_failed_challenge_send_message_cleans_up_quarantine(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.05
        )
        user = User(id=503, first_name="DeliveryFail", is_bot=False)
        bot = _make_bot(bio="Developer")
        bot.send_message = AsyncMock(side_effect=TelegramError("FloodWait"))
        context = _make_context(bot)
        join_update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[user]),
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )

        with self.assertLogs(towel_mode.logger, level="ERROR"):
            await towel_mode.catch_new_user(join_update, context)

        self.assertIsNone(self.db.find_quarantine_user(503))
        self.assertEqual(bot.restrict_chat_member.await_count, 2)

    async def test_stale_ban_user_snapshot_does_not_ban_user_who_passed(self):
        self.db.add_quarantine_user(504, -5, state="ready", generation="gen-504")
        self.db.add_quarantine_user(505, -5, state="ready", generation="gen-505")
        bot = _make_bot()
        context = cast(
            Any,
            SimpleNamespace(
                bot=bot,
                bot_data={"bot_user_id": 999},
                job=SimpleNamespace(data={"chat_id": -100}),
            ),
        )

        async def _ban_with_concurrent_pass(chat_id: int, user_id: int) -> None:
            if user_id == 504:
                # While 504 is being banned, 505 passes the challenge
                self.db.delete_quarantine_user(505, generation="gen-505")

        bot.ban_chat_member = AsyncMock(side_effect=_ban_with_concurrent_pass)
        await towel_mode.ban_user(context)

        bot.ban_chat_member.assert_awaited_once_with(-100, 504)
        self.assertIsNone(self.db.find_quarantine_user(504))

    async def test_openai_async_fallback_strict_verdicts_and_disabled_ai(self):
        fake_async_openai = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock()))
        )
        with (
            patch("skills.towel_mode.GEMINI_ENABLED", False),
            patch("skills.towel_mode.OPENAI_ENABLED", True),
            patch("skills.towel_mode.openai_async_client", fake_async_openai),
        ):
            for bad_reply in ("", "I cannot judge this", "legitimately spam"):
                fake_async_openai.chat.completions.create.return_value = (
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(message=SimpleNamespace(content=bad_reply))
                        ]
                    )
                )
                with self.assertLogs(towel_mode.logger, level="WARNING"):
                    self.assertFalse(
                        await towel_mode.is_worthy(
                            "Я разработчик на Python с опытом 5 лет."
                        )
                    )

            fake_async_openai.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="legit"))]
            )
            self.assertTrue(
                await towel_mode.is_worthy("Я разработчик на Python с опытом 5 лет.")
            )

        with (
            patch("skills.towel_mode.GEMINI_ENABLED", False),
            patch("skills.towel_mode.OPENAI_ENABLED", False),
            patch("skills.towel_mode.ALLOW_WITHOUT_AI", False),
        ):
            with self.assertLogs(towel_mode.logger, level="WARNING"):
                self.assertFalse(
                    await towel_mode.is_worthy(
                        "Я разработчик на Python с опытом 5 лет."
                    )
                )

    async def test_cold_cache_get_me_and_batch_join_registers_all_upfront(self):
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_profile_spam", 0.05
        )
        u1 = User(id=506, first_name="First", is_bot=False)
        u2 = User(id=507, first_name="Second", is_bot=False)
        bot = _make_bot(bot_id=999, bio="Dev")
        context = _make_context(bot, bot_id=None)

        u2_seen_quarantined = False

        async def _check_u2_quarantined(chat_id: int) -> SimpleNamespace:
            nonlocal u2_seen_quarantined
            if chat_id == 506 and self.db.find_quarantine_user(507) is not None:
                u2_seen_quarantined = True
            return SimpleNamespace(id=chat_id, bio="Dev")

        bot.get_chat = AsyncMock(side_effect=_check_u2_quarantined)
        join_update = cast(
            Any,
            SimpleNamespace(
                message=SimpleNamespace(new_chat_members=[u1, u2]),
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_new_user(join_update, context)

        self.assertTrue(u2_seen_quarantined)
        self.assertEqual(context.bot_data["bot_user_id"], 999)
        self.assertIsNotNone(self.db.find_quarantine_user(506))
        self.assertIsNotNone(self.db.find_quarantine_user(507))

    async def test_preserves_group_permissions_on_unrestrict_and_mode_off(self):
        custom_perms = ChatPermissions(
            can_send_messages=True,
            can_send_photos=True,
            can_invite_users=False,
        )
        bot = _make_bot()
        context = _make_context(bot)
        context.bot_data["chat_metadata_cache"] = {
            -100: {"linked_chat_id": None, "permissions": custom_perms}
        }
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        user = User(id=508, first_name="CustomPerm", is_bot=False)

        # Restriction uses timezone-aware UTC until_date
        await towel_mode.quarantine_user(user, -100, context)
        until_arg = bot.restrict_chat_member.await_args.kwargs["until_date"]
        self.assertEqual(until_arg.tzinfo, timezone.utc)

        # Passing restores cached group permissions instead of hardcoded MEMBER_PERMISSIONS
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_valid_bio", 0.95
        )
        q = self.db.find_quarantine_user(508)
        assert q is not None
        msg = _make_message(
            904,
            user,
            text="Я бэкенд разработчик, пишу на Go и Python.",
            reply_to_message=SimpleNamespace(
                message_id=q["challenge_message_id"], from_user=bot_user
            ),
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
        self.assertEqual(
            bot.restrict_chat_member.await_args_list[-1].args,
            (-100, 508, custom_perms),
        )

        # Turning towel mode OFF restores permissions for remaining quarantined users
        bot.restrict_chat_member.reset_mock()
        self.db.add_quarantine_user(509, 60)
        app = cast(
            Any,
            SimpleNamespace(bot=bot, bot_data=context.bot_data),
        )
        with patch("skills.towel_mode.get_group_chat_id", return_value="-100"):
            clear_fn = towel_mode.mode.off_callback
            assert clear_fn is not None
            clear_fn(app)
            await asyncio.sleep(0)

        bot.restrict_chat_member.assert_awaited_once_with(-100, 509, custom_perms)

    async def test_admin_lookup_error_defers_and_promoted_admin_exempted_before_ban(
        self,
    ):
        unseen = User(id=510, first_name="LookupFail", is_bot=False)
        bot = _make_bot()
        bot.get_chat_member = AsyncMock(side_effect=TelegramError("timeout"))
        context = _make_context(bot)
        msg = _make_message(905, unseen, text="Обычное сообщение")
        update = cast(
            Any,
            SimpleNamespace(
                effective_user=unseen,
                effective_message=msg,
                message=msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(update, context)

        self.assertIsNone(self.db.find_monitored_user(510))
        self.mock_decisions_create.assert_not_awaited()

        # Promoted admin in monitored table is exempted before delete/ban
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.95
        )
        promoted = User(id=511, first_name="NewAdmin", is_bot=False)
        self.db.add_monitored_user(511, remaining_messages=5)
        bot.get_chat_member = AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
        )
        spam_msg = _make_message(906, promoted, text="Проверка рекламы от админа")
        spam_update = cast(
            Any,
            SimpleNamespace(
                effective_user=promoted,
                effective_message=spam_msg,
                message=spam_msg,
                edited_message=None,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
            ),
        )
        await towel_mode.catch_reply(spam_update, context)
        bot.delete_message.assert_not_awaited()
        bot.ban_chat_member.assert_not_awaited()
        self.assertIsNone(self.db.find_monitored_user(511))
        self.assertTrue(self.db.is_user_seen(511))

    async def test_manual_linked_channel_post_exempted_and_failed_ban_error_handling(
        self,
    ):
        bot = _make_bot()
        bot.get_chat = AsyncMock(
            return_value=SimpleNamespace(
                id=-100, linked_chat_id=-100777, permissions=None
            )
        )
        context = _make_context(bot)
        linked_msg = SimpleNamespace(
            message_id=907,
            from_user=User(id=136817688, first_name="Channel", is_bot=True),
            sender_chat=SimpleNamespace(
                id=-100777, title="VLDC Channel", username="vldc"
            ),
            is_automatic_forward=False,
            text="Ручной пост от канала",
            caption=None,
            photo=(),
            document=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        with patch("utils.towel_tg.get_group_chat_id", return_value="-100"):
            await towel_mode.catch_reply(
                cast(
                    Any,
                    SimpleNamespace(
                        effective_user=linked_msg.from_user,
                        effective_message=linked_msg,
                        message=linked_msg,
                        edited_message=None,
                        effective_chat=SimpleNamespace(
                            id=-100, type=ChatType.SUPERGROUP
                        ),
                    ),
                ),
                context,
            )

        self.mock_decisions_create.assert_not_awaited()
        bot.ban_chat_sender_chat.assert_not_awaited()

        # Failed ban_chat_sender_chat does not log false "Banned external sender_chat"
        self.mock_decisions_create.return_value = _make_decision_response(
            "is_spam", 0.95
        )
        bot.ban_chat_sender_chat = AsyncMock(
            side_effect=BadRequest("not enough rights")
        )
        ext_msg = SimpleNamespace(
            message_id=908,
            from_user=User(id=136817688, first_name="Channel", is_bot=True),
            sender_chat=SimpleNamespace(id=-100888, title="SpamChan", username="scam"),
            is_automatic_forward=False,
            text="Крипто сигналы",
            caption=None,
            photo=(),
            document=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        with self.assertLogs(towel_mode.logger, level="ERROR") as logs:
            await towel_mode.catch_reply(
                cast(
                    Any,
                    SimpleNamespace(
                        effective_user=ext_msg.from_user,
                        effective_message=ext_msg,
                        message=ext_msg,
                        edited_message=None,
                        effective_chat=SimpleNamespace(
                            id=-100, type=ChatType.SUPERGROUP
                        ),
                    ),
                ),
                context,
            )
        self.assertNotIn("Banned external sender_chat", "\n".join(logs.output))

    async def test_ai_outage_extends_quarantine_deadline(self):
        self.mock_decisions_create.side_effect = RuntimeError("Gemini unavailable")
        user = User(id=512, first_name="Outage", is_bot=False)
        bot_user = User(id=999, first_name="Nyan", is_bot=True)
        self.db.add_quarantine_user(512, 5, state="ready", generation="gen-512")
        self.db.set_quarantine_challenge(512, 1002, 5, generation="gen-512")
        before = self.db.find_quarantine_user(512)
        assert before is not None

        bot = _make_bot()
        context = _make_context(bot)
        msg = _make_message(
            909,
            user,
            text="Я инженер по разработке распределённых систем.",
            reply_to_message=SimpleNamespace(message_id=1002, from_user=bot_user),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.catch_reply(
                cast(
                    Any,
                    SimpleNamespace(
                        effective_user=user,
                        effective_message=msg,
                        message=msg,
                        edited_message=None,
                        effective_chat=SimpleNamespace(
                            id=-100, type=ChatType.SUPERGROUP
                        ),
                    ),
                ),
                context,
            )

        after = self.db.find_quarantine_user(512)
        self.assertIsNotNone(after)
        if after:
            self.assertGreater(
                after["datetime"],
                before["datetime"] + timedelta(minutes=10),
            )

    async def test_trap_button_ownership_and_callback_error_resilience(self):
        user = User(id=513, first_name="TrapTarget", is_bot=False)
        self.db.add_quarantine_user(513, 60, state="ready", generation="gen-513")
        self.db.set_quarantine_challenge(513, 1003, 60, generation="gen-513")
        bot = _make_bot()
        context = _make_context(bot)

        # Wrong token / wrong message does not ban
        wrong_cb = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
                callback_query=SimpleNamespace(
                    id="cq-wrong",
                    data=f"{towel_mode.MAGIC_NUMBER}:wrong-gen",
                    message=SimpleNamespace(message_id=999),
                ),
            ),
        )
        await towel_mode.i_am_a_bot_btn(wrong_cb, context)
        bot.ban_chat_member.assert_not_awaited()

        # Valid trap click still bans even if answer_callback_query raises BadRequest
        bot.answer_callback_query = AsyncMock(
            side_effect=BadRequest("Query is too old")
        )
        valid_cb = cast(
            Any,
            SimpleNamespace(
                effective_user=user,
                effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP),
                callback_query=SimpleNamespace(
                    id="cq-ok",
                    data=f"{towel_mode.MAGIC_NUMBER}:gen-513",
                    message=SimpleNamespace(message_id=1003),
                ),
            ),
        )
        with self.assertLogs(towel_mode.logger, level="WARNING"):
            await towel_mode.i_am_a_bot_btn(valid_cb, context)

        bot.ban_chat_member.assert_awaited_once_with(-100, 513)
        self.assertIsNone(self.db.find_quarantine_user(513))

    def test_extracts_document_filename_and_audio_metadata(self):
        msg = cast(
            Any,
            SimpleNamespace(
                text=None,
                caption=None,
                entities=(),
                caption_entities=(),
                quote=None,
                external_reply=None,
                forward_origin=None,
                poll=None,
                contact=None,
                story=None,
                reply_markup=None,
                document=SimpleNamespace(file_name="crypto_airdrop_guide.pdf"),
                audio=SimpleNamespace(
                    performer="VIP", title="Easy Money", file_name="promo.mp3"
                ),
                video=None,
                animation=None,
            ),
        )
        extracted = extract_message_text(msg)
        self.assertIn("crypto_airdrop_guide.pdf", extracted)
        self.assertIn("Easy Money", extracted)
