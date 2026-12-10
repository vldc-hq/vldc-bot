# pyright: basic, reportPrivateUsage=false, reportArgumentType=false, reportUnknownParameterType=false, reportMissingParameterType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownVariableType=false, reportOptionalOperand=false, reportOperatorIssue=false
# pylint: disable=wrong-import-position
# flake8: noqa
# pylint: disable=protected-access,import-outside-toplevel
import asyncio
import os
import threading

os.environ.setdefault("TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("TYPESAFE_API_KEY", "test-key")
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given, strategies as st
from telegram import User
from telegram.constants import ChatMemberStatus

from db.sqlite import BotDB
from spam_detector.features import history_from_events, text_features
from spam_detector.models import ModelUnavailable
from spam_detector.policy import Decision, Policy
from spam_detector.settings import is_shadow
from skills import spam_detector as sd

CHAT_ID = -100
BOT_ID = 999
ALICE = User(id=1, first_name="Alice", is_bot=False, username="alice")
CRYPTO = User(id=2, first_name="Crypto", is_bot=False, username="crypto")


@pytest.fixture(name="store")
def spam_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BotDB:
    monkeypatch.setenv("CHAT_ID", str(CHAT_ID))
    store = BotDB(str(tmp_path / "spam.db"))
    monkeypatch.setattr("skills.spam_detector.sqlite_db", store)
    sd.reset_detector()
    return store


def make_context() -> Any:
    bot = AsyncMock()
    bot.id = BOT_ID
    bot.send_message.return_value = SimpleNamespace(message_id=555)
    return SimpleNamespace(bot=bot, job=None)


def make_message(text: str = "hello", **kwargs: Any) -> Any:
    values: dict[str, Any] = {
        "message_id": 10,
        "text": text,
        "caption": None,
        "entities": None,
        "reply_to_message": None,
        "forward_origin": None,
        "via_bot": None,
        "story": None,
        "reply_markup": None,
        "photo": None,
        "video": None,
        "document": None,
        "audio": None,
        "voice": None,
        "sticker": None,
        "animation": None,
        "video_note": None,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def make_update(message: Any, user: User = ALICE, chat_id: int = CHAT_ID) -> Any:
    return SimpleNamespace(
        message=message,
        effective_message=message,
        effective_user=user,
        effective_chat=SimpleNamespace(id=chat_id, type="supergroup"),
    )


class FakeDetector:
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def decide(self, text: str, features: dict[str, Any]) -> Decision:
        self.calls.append((text, features))
        return self.decision


BAN = Decision(
    "ban", 0.999, 0.999, 0.9, 0.9999, ("text_high", "risk_high", "fused_high")
)
ALLOW = Decision("allow", 0.01, 0.01, 0.01, 0.01, ("below_thresholds",))
REVIEW = Decision("review", 0.9, 0.9, 0.2, 0.9, ("text_high",))


def set_mode(store: BotDB, mode: str) -> None:
    store.set_spam_setting("mode", mode)


def set_ban(store: BotDB, enabled: bool) -> None:
    store.set_spam_setting("ban_enabled", "1" if enabled else "0")


def joined(store: BotDB, user: User, days_ago: int) -> None:
    store.record_spam_join(
        user.id, user.username, datetime.now() - timedelta(days=days_ago)
    )


async def _handle(store: BotDB, message: Any, decision: Decision, user: User = ALICE):
    context = make_context()
    fake = FakeDetector(decision)
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        await sd.on_message(make_update(message, user), context)
    return fake, context


def test_shadow_reports_without_real_ban(store: BotDB):
    joined(store, ALICE, 0)
    set_ban(store, True)
    fake, context = asyncio.run(_handle(store, make_message("buy my coin"), BAN))
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")
    context.bot.ban_chat_member.assert_not_awaited()
    assert fake.calls


def test_unknown_join_never_bans(store: BotDB):
    set_ban(store, True)
    _, context = asyncio.run(_handle(store, make_message("buy my coin"), BAN))
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")
    context.bot.ban_chat_member.assert_not_awaited()


def test_old_local_member_is_banned(store: BotDB):
    joined(store, ALICE, 40)
    set_ban(store, True)
    _, context = asyncio.run(_handle(store, make_message("buy my coin"), BAN))
    context.bot.ban_chat_member.assert_awaited_once_with(
        CHAT_ID, ALICE.id, revoke_messages=True
    )
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")


def test_old_member_without_flag_only_reports(store: BotDB):
    joined(store, ALICE, 40)
    set_ban(store, False)
    _, context = asyncio.run(_handle(store, make_message("buy my coin"), BAN))
    context.bot.ban_chat_member.assert_not_awaited()
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")


def test_jev_never_executes_real_ban(store: BotDB):
    joined(store, ALICE, 40)
    set_ban(store, True)
    set_mode(store, "jev")
    context = make_context()
    with patch("skills.spam_detector.jev.classify", AsyncMock(return_value="spam")):
        asyncio.run(sd.on_message(make_update(make_message("buy")), context))
    context.bot.ban_chat_member.assert_not_awaited()
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")


def test_jev_legit_is_quiet(store: BotDB):
    joined(store, ALICE, 0)
    set_mode(store, "jev")
    context = make_context()
    with patch("skills.spam_detector.jev.classify", AsyncMock(return_value="legit")):
        asyncio.run(sd.on_message(make_update(make_message("hi")), context))
    context.bot.send_message.assert_not_awaited()
    context.bot.ban_chat_member.assert_not_awaited()


def test_model_failure_falls_back_to_jev(store: BotDB):
    joined(store, ALICE, 0)
    context = make_context()
    with (
        patch(
            "skills.spam_detector._get_detector",
            AsyncMock(side_effect=ModelUnavailable("boom")),
        ),
        patch("skills.spam_detector.jev.classify", AsyncMock(return_value="spam")),
    ):
        asyncio.run(sd.on_message(make_update(make_message("spam")), context))
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")


def test_model_and_jev_failure_is_fail_open(store: BotDB):
    joined(store, ALICE, 0)
    context = make_context()
    with (
        patch(
            "skills.spam_detector._get_detector",
            AsyncMock(side_effect=ModelUnavailable("boom")),
        ),
        patch("skills.spam_detector.jev.classify", AsyncMock(return_value=None)),
    ):
        asyncio.run(sd.on_message(make_update(make_message("spam")), context))
    context.bot.send_message.assert_not_awaited()


def test_review_does_not_report(store: BotDB):
    joined(store, ALICE, 0)
    context = make_context()
    with patch(
        "skills.spam_detector._get_detector",
        AsyncMock(return_value=FakeDetector(REVIEW)),
    ):
        asyncio.run(sd.on_message(make_update(make_message("look at this")), context))
    context.bot.send_message.assert_not_awaited()


def test_bot_and_command_are_skipped(store: BotDB):
    joined(store, ALICE, 0)
    context = make_context()
    fake = FakeDetector(BAN)
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        asyncio.run(sd.on_message(make_update(make_message("/start")), context))
        bot_user = User(id=BOT_ID, first_name="Bot", is_bot=True)
        asyncio.run(sd.on_message(make_update(make_message("spam"), bot_user), context))
    context.bot.send_message.assert_not_awaited()
    assert not fake.calls


def test_other_chat_is_ignored(store: BotDB):
    joined(store, ALICE, 0)
    context = make_context()
    fake = FakeDetector(BAN)
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        asyncio.run(
            sd.on_message(make_update(make_message("spam"), chat_id=-200), context)
        )
    context.bot.send_message.assert_not_awaited()
    assert not fake.calls


def test_media_only_recorded_but_not_scored(store: BotDB):
    joined(store, ALICE, 40)
    fake = FakeDetector(BAN)
    context = make_context()
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        asyncio.run(
            sd.on_message(
                make_update(make_message("", message_id=1, photo=SimpleNamespace())),
                context,
            )
        )
        asyncio.run(
            sd.on_message(make_update(make_message("/start", message_id=2)), context)
        )
    assert not fake.calls
    events = store.get_spam_events(CHAT_ID, ALICE.id)
    assert len(events) == 1 and events[0]["has_media"] == 1


def test_mode_off_skips_store_and_model(store: BotDB):
    joined(store, ALICE, 0)
    set_mode(store, "off")
    context = make_context()
    fake = FakeDetector(BAN)
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        asyncio.run(sd.on_message(make_update(make_message("spam")), context))
    assert not fake.calls
    assert store.get_spam_events(CHAT_ID, ALICE.id) == []


def test_events_drive_point_in_time_history(store: BotDB):
    joined(store, ALICE, 40)
    first, _ = asyncio.run(
        _handle(store, make_message("https://one.test", message_id=1), ALLOW)
    )
    second, _ = asyncio.run(
        _handle(
            store,
            make_message(
                "https://example.test",
                message_id=2,
                entities=[SimpleNamespace(type="url")],
            ),
            ALLOW,
        )
    )
    assert first.calls[0][1]["prior_messages"] == 0
    assert second.calls[0][1]["prior_messages"] == 1
    assert second.calls[0][1]["prior_hour_messages"] == 1
    assert second.calls[0][1]["prior_link_messages"] == 1
    assert second.calls[0][1]["prior_spam_messages"] is None
    assert second.calls[0][1]["prior_legit_messages"] is None


def test_campaign_counts_visible_to_risk_model(store: BotDB):
    joined(store, ALICE, 40)
    joined(store, CRYPTO, 40)
    text = "Работа из дома, пиши @boss"
    first, _ = asyncio.run(_handle(store, make_message(text, message_id=1), ALLOW))
    second, _ = asyncio.run(
        _handle(store, make_message(text, message_id=2), ALLOW, user=CRYPTO)
    )
    assert first.calls[0][1]["exact_24h"] == 0.0
    assert second.calls[0][1]["exact_24h"] == 1.0
    assert second.calls[0][1]["exact_authors_24h"] == 1.0
    assert second.calls[0][1]["template_24h"] == 1.0


def test_duplicate_delivery_is_reported_once(store: BotDB):
    joined(store, ALICE, 0)
    fake = FakeDetector(BAN)
    context = make_context()
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        for _ in range(2):
            asyncio.run(
                sd.on_message(make_update(make_message("buy", message_id=1)), context)
            )
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан @alice")
    assert len(fake.calls) == 1
    assert len(store.get_spam_events(CHAT_ID, ALICE.id)) == 1


def test_old_event_falls_out_of_hour_window(store: BotDB):
    joined(store, ALICE, 40)
    old = datetime.now() - timedelta(hours=3)
    store.record_spam_event(CHAT_ID, 1, ALICE.id, seen_at=old)
    store.record_spam_event(CHAT_ID, 2, ALICE.id, seen_at=datetime.now())
    events = store.get_spam_events(CHAT_ID, ALICE.id)
    features = history_from_events(events, datetime.now(), None, 0)
    assert features["prior_messages"] == 2
    assert features["prior_hour_messages"] == 1


def test_replies_received_count_prior_others(store: BotDB):
    joined(store, ALICE, 40)
    joined(store, CRYPTO, 40)
    reply = make_message("reply", message_id=2, reply_to_message=make_message("x"))
    reply.reply_to_message.from_user = ALICE
    asyncio.run(_handle(store, reply, ALLOW, user=CRYPTO))
    assert store.get_spam_replies_received(CHAT_ID, ALICE.id) == 1
    own = make_message("self", message_id=3, reply_to_message=make_message("x"))
    own.reply_to_message.from_user = ALICE
    asyncio.run(_handle(store, own, ALLOW, user=ALICE))
    assert store.get_spam_replies_received(CHAT_ID, ALICE.id) == 1


def test_rejoin_resets_shadow_window(store: BotDB):
    joined(store, ALICE, 40)
    joined(store, ALICE, 0)
    joined_at = store.get_spam_join(ALICE.id)
    assert joined_at is not None
    assert is_shadow(joined_at, datetime.now(), 30)


def test_member_update_records_join(store: BotDB):
    update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=CHAT_ID),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=ALICE),
        )
    )
    asyncio.run(sd.on_member_update(update, make_context()))
    assert store.get_spam_join(ALICE.id) is not None


def test_member_update_other_chat_ignored(store: BotDB):
    update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-200),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=ALICE),
        )
    )
    asyncio.run(sd.on_member_update(update, make_context()))
    assert store.get_spam_join(ALICE.id) is None


def test_commands_toggle_and_report(store: BotDB):
    context = make_context()
    update = make_update(make_message("/spam_ban_on"))
    asyncio.run(sd._ban_on(update, context))
    assert store.get_spam_setting("ban_enabled", "0") == "1"
    asyncio.run(sd._ban_off(update, context))
    assert store.get_spam_setting("ban_enabled", "0") == "0"
    asyncio.run(sd._mode_jev(update, context))
    assert store.get_spam_setting("mode", "model") == "jev"
    asyncio.run(sd._mode_model(update, context))
    assert store.get_spam_setting("mode", "model") == "model"
    assert context.bot.send_message.await_count >= 4


def test_settings_roundtrip(store: BotDB):
    store.set_spam_setting("mode", "jev")
    assert store.get_spam_setting("mode", "model") == "jev"
    store.set_spam_setting("ban_enabled", "1")
    assert store.get_spam_setting("ban_enabled", "0") == "1"


def test_admin_wrapper_blocks_non_admin(store: BotDB):
    from handlers import ChatCommandHandler

    handler = ChatCommandHandler("spam_ban_on", sd._ban_on, require_admin=True)
    context = make_context()
    update = make_update(make_message("/spam_ban_on"))
    with patch("handlers.is_admin", AsyncMock(return_value=False)):
        asyncio.run(handler.callback(update, context))
    assert store.get_spam_setting("ban_enabled", "0") == "0"
    with patch("handlers.is_admin", AsyncMock(return_value=True)):
        asyncio.run(handler.callback(update, context))
    assert store.get_spam_setting("ban_enabled", "0") == "1"


def test_no_username_report_uses_name(store: BotDB):
    user = User(id=3, first_name="No User", is_bot=False)
    joined(store, user, 0)
    fake = FakeDetector(BAN)
    context = make_context()
    with patch("skills.spam_detector._get_detector", AsyncMock(return_value=fake)):
        asyncio.run(sd.on_message(make_update(make_message("spam"), user), context))
    context.bot.send_message.assert_awaited_once_with(CHAT_ID, "Бан No User")


def test_jev_redacts_contacts_and_links():
    from spam_detector.jev import redact

    text = "пиши @boss +7 999 123-45-67, https://t.me/boss, mail@boss.ru"
    safe = redact(text)
    assert "@boss" not in safe
    assert "t.me" not in safe
    assert "mail@boss.ru" not in safe
    assert "999" not in safe.replace(" ", "")


def test_policy_rejects_non_finite_scores():
    policy = Policy.from_file(
        Path(__file__).resolve().parents[1] / "spam_detector/models/runtime_policy.json"
    )
    decision = policy.decide(
        float("nan"), float("inf"), history_known=False, cold_start=True
    )
    assert decision.action == "allow"
    assert decision.confidence == 0.0


def test_jev_parse_choice():
    from spam_detector.jev import parse_choice

    assert parse_choice({"answers": {"verdict": {"choice": "spam"}}}) == "spam"
    assert parse_choice({"answers": {"verdict": {"choice": "legit"}}}) == "legit"
    assert parse_choice({"answers": {}}) is None
    assert parse_choice({}) is None


def test_detector_loads_once_under_concurrent_first_calls(monkeypatch):
    constructed = 0
    lock = threading.Lock()

    class SlowScorer:
        def __init__(self) -> None:
            nonlocal constructed
            with lock:
                constructed += 1
            import time

            time.sleep(0.01)

        async def decide(self, text: str, features: dict[str, Any]) -> Decision:
            return ALLOW

    monkeypatch.setattr(sd, "LocalScorer", SlowScorer)
    sd.reset_detector()

    async def _burst() -> None:
        await asyncio.gather(*(sd._get_detector() for _ in range(8)))

    asyncio.run(_burst())
    assert constructed == 1


@given(st.one_of(st.none(), st.text(min_size=1, max_size=32)))
def test_report_target_property(username):
    user = SimpleNamespace(id=7, full_name="Name", username=username)
    result = sd.report_target(user)
    assert result
    if username:
        assert result == f"@{username}"


@given(st.datetimes(), st.datetimes())
def test_history_features_property(first: datetime, last: datetime):
    from spam_detector.features import history_features

    out = history_features(
        {"messages": 2, "first_seen": first, "last_seen": last, "links": 1},
        joined_at=first,
        now=last,
    )
    assert out["prior_messages"] == 2
    assert out["prior_link_messages"] == 1
    assert out["prior_age_h"] is not None


@given(st.text(max_size=500))
def test_text_features_are_finite(text: str):
    features = text_features(text)
    assert features["text_len"] >= 0
    assert 0.0 <= features["emoji_ratio"] <= 1.0
    assert 0.0 <= features["uppercase_ratio"] <= 1.0
    assert features["link_count"] >= 0
    assert features["mention_count"] >= 0


@given(st.one_of(st.none(), st.datetimes()), st.datetimes())
def test_shadow_property(joined_at, now: datetime):
    expected = joined_at is None or now - joined_at < timedelta(days=30)
    assert is_shadow(joined_at, now, 30) is expected


@given(
    st.floats(min_value=0, max_value=1),
    st.floats(min_value=0, max_value=1),
    st.floats(min_value=0, max_value=1),
)
def test_policy_monotonic(p_text: float, p_risk: float, delta: float):
    policy = Policy.from_file(
        Path(__file__).resolve().parents[1] / "spam_detector/models/runtime_policy.json"
    )
    a = policy.decide(p_text, p_risk, history_known=True, cold_start=False)
    b = policy.decide(
        min(1.0, p_text + delta),
        min(1.0, p_risk + delta),
        history_known=True,
        cold_start=False,
    )
    rank = {"allow": 0, "review": 1, "ban": 2}
    assert rank[b.action] >= rank[a.action]


@given(st.floats(min_value=0, max_value=1), st.floats(min_value=0, max_value=1))
def test_policy_cold_start_is_text_only(p_text: float, p_risk: float):
    policy = Policy.from_file(
        Path(__file__).resolve().parents[1] / "spam_detector/models/runtime_policy.json"
    )
    decision = policy.decide(p_text, p_risk, history_known=False, cold_start=True)
    assert decision.action == (
        "ban"
        if p_text >= policy.text_solo
        else "review" if p_text >= policy.review_text else "allow"
    )


@given(st.lists(st.integers(min_value=0, max_value=3), max_size=20))
def test_history_event_counts_are_bounded(counts: list[int]):
    now = datetime.now()
    events = [
        {
            "seen_at": now - timedelta(minutes=i),
            "link_count": value,
            "has_media": value == 1,
            "is_reply": value == 2,
        }
        for i, value in enumerate(counts)
    ]
    out = history_from_events(events, now, joined_at=now, replies_received=0)
    assert 0 <= out["prior_link_messages"] <= len(events)
    assert 0 <= out["prior_hour_messages"] <= len(events)
    assert out["prior_messages"] == len(events)


def test_new_members_records_joins(store: BotDB):
    update = make_update(make_message("x", message_id=1))
    update.message.new_chat_members = [ALICE]
    asyncio.run(sd.on_new_members(update, make_context()))
    assert store.get_spam_join(ALICE.id) is not None


def test_new_members_other_chat_ignored(store: BotDB):
    update = make_update(make_message("x", message_id=1), chat_id=-200)
    update.message.new_chat_members = [ALICE]
    asyncio.run(sd.on_new_members(update, make_context()))
    assert store.get_spam_join(ALICE.id) is None
