# pyright: basic
# pylint: disable=broad-exception-caught,too-many-return-statements,too-many-locals
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Optional

from telegram import Update, User
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import ChatMemberHandler, ContextTypes, MessageHandler, filters

from config import get_group_chat_id
from db.sqlite import db as sqlite_db
from handlers import ChatCommandHandler
from spam_detector import jev
from spam_detector.features import (
    exact_key,
    live_features,
    template_key,
    text_features,
)
from spam_detector.models import LocalScorer
from spam_detector.policy import Decision
from spam_detector.settings import (
    SHADOW_DAYS,
    get_ban_enabled,
    get_mode,
    is_shadow,
    set_ban_enabled,
    set_mode,
)
from tg_filters import group_chat_filter
from typing_utils import App

logger = logging.getLogger(__name__)
_detector: Optional[LocalScorer] = None
_detector_lock: Optional[asyncio.Lock] = None


async def _get_detector() -> LocalScorer:
    """Load the local model once, even when updates arrive as a burst."""
    global _detector, _detector_lock
    if _detector is not None:
        return _detector
    if _detector_lock is None:
        _detector_lock = asyncio.Lock()
    async with _detector_lock:
        if _detector is None:
            _detector = await asyncio.to_thread(LocalScorer)
    return _detector


def reset_detector() -> None:
    """Test hook: drop the cached model."""
    global _detector, _detector_lock
    _detector = None
    _detector_lock = None


def report_target(user: User) -> str:
    if getattr(user, "username", None):
        return f"@{user.username}"
    name = (getattr(user, "full_name", None) or str(user.id)).replace("\n", " ").strip()
    return name or str(user.id)


def _jev_decision(verdict: Optional[str]) -> Optional[Decision]:
    """Jev is a fallback judge: it may report a ban, it never executes one."""
    if verdict == "spam":
        return Decision("ban", 0.0, 0.0, None, 0.0, ("jev", "jev_spam"))
    if verdict == "legit":
        return Decision("allow", 0.0, 0.0, None, 0.0, ("jev", "jev_legit"))
    return None


async def _ask_jev(text: str) -> Optional[Decision]:
    try:
        return _jev_decision(await jev.classify(text))
    except Exception as err:  # noqa: BLE001 - fail open is the contract
        logger.warning("jev fallback failed: %s", err)
        return None


async def _classify(
    text: str, features: dict[str, Any], mode: str
) -> Optional[Decision]:
    if mode == "jev":
        return await _ask_jev(text)
    try:
        detector = await _get_detector()
        return await detector.decide(text, features)
    except Exception as err:  # noqa: BLE001 - fallback is the contract
        logger.warning("local spam model failed, falling back to jev: %s", err)
        return await _ask_jev(text)


def _in_target_chat(chat_id: int) -> bool:
    configured = get_group_chat_id()
    if not configured:
        return False
    try:
        return chat_id == int(configured)
    except ValueError:
        return True


def _reply_author(message: Any, user_id: int) -> Optional[int]:
    reply = getattr(message, "reply_to_message", None)
    reply_user = getattr(reply, "from_user", None) if reply is not None else None
    author = getattr(reply_user, "id", None) if reply_user is not None else None
    return int(author) if author is not None and author != user_id else None


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if getattr(user, "is_bot", False) or not _in_target_chat(int(chat.id)):
        return
    text = (message.text or message.caption or "").strip()
    if text.startswith("/"):
        return
    mode = get_mode(sqlite_db)
    if mode == "off":
        return

    now = datetime.now()
    joined_at = sqlite_db.get_spam_join(user.id)
    events = sqlite_db.get_spam_events(int(chat.id), user.id)
    if any(int(row["message_id"]) == int(message.message_id) for row in events):
        return
    if not text:
        shape = text_features("", message)
        sqlite_db.record_spam_event(
            int(chat.id),
            int(message.message_id),
            user.id,
            has_media=bool(shape["has_media"]),
            is_reply=bool(shape["is_reply"]),
            reply_to_user_id=_reply_author(message, user.id),
            seen_at=now,
        )
        return
    template = template_key(text)
    exact = exact_key(text)
    since = now - timedelta(hours=24)
    features = live_features(
        text,
        message,
        events,
        joined_at,
        sqlite_db.get_spam_replies_received(int(chat.id), user.id),
        template_counts=sqlite_db.get_spam_template_counts("template", template, since),
        exact_counts=sqlite_db.get_spam_template_counts("exact", exact, since),
        now=now,
    )
    decision = await _classify(text, features, mode)
    sqlite_db.record_spam_template(
        "template", template, user.id, int(message.message_id), now
    )
    sqlite_db.record_spam_template(
        "exact", exact, user.id, int(message.message_id), now
    )
    sqlite_db.record_spam_event(
        int(chat.id),
        int(message.message_id),
        user.id,
        link_count=int(features["link_count"]),
        has_media=bool(features["has_media"]),
        is_reply=bool(features["is_reply"]),
        reply_to_user_id=_reply_author(message, user.id),
        seen_at=now,
    )
    if decision is None:
        return
    if decision.action != "ban":
        logger.info(
            "spam check for %s: %s %s",
            user.id,
            decision.action,
            ",".join(decision.reasons),
        )
        return

    target = report_target(user)
    shadow = is_shadow(joined_at, now, SHADOW_DAYS)
    local = "jev" not in decision.reasons
    if not shadow and local and get_ban_enabled(sqlite_db):
        try:
            await context.bot.ban_chat_member(chat.id, user.id, revoke_messages=True)
        except TelegramError as err:
            logger.error("can't ban %s: %s", user.id, err)
    await context.bot.send_message(chat.id, f"Бан {target}")
    logger.info(
        "ban report: %s shadow=%s local=%s %s",
        target,
        shadow,
        local,
        ",".join(decision.reasons),
    )


async def on_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_chat is None:
        return
    if not _in_target_chat(int(update.effective_chat.id)):
        return
    for user in update.message.new_chat_members:
        if not getattr(user, "is_bot", False):
            sqlite_db.record_spam_join(user.id, user.username)


async def on_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    member = update.chat_member
    if member is None or not _in_target_chat(int(member.chat.id)):
        return
    old = member.old_chat_member.status
    new = member.new_chat_member.status
    if old in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) and new in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
        ChatMemberStatus.RESTRICTED,
    ):
        user = member.new_chat_member.user
        sqlite_db.record_spam_join(user.id, user.username)


async def _status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None:
        return
    await context.bot.send_message(
        update.effective_chat.id,
        f"spam detector: {get_mode(sqlite_db)}; real ban: "
        f"{'ON' if get_ban_enabled(sqlite_db) else 'OFF'}; shadow: {SHADOW_DAYS}d",
    )


async def _set_mode(
    update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str
) -> None:
    set_mode(sqlite_db, mode)
    await _status(update, context)


async def _mode_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_mode(update, context, "model")


async def _mode_jev(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_mode(update, context, "jev")


async def _mode_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_mode(update, context, "off")


async def _ban_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    set_ban_enabled(sqlite_db, True)
    await _status(update, context)


async def _ban_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    set_ban_enabled(sqlite_db, False)
    await _status(update, context)


def add_spam_detector(app: App, handlers_group: int) -> None:
    logger.info("registering spam-detector handlers")
    # Commands first: PTB runs only the first matching handler in a group.
    app.add_handler(ChatCommandHandler("spam_detector", _status), group=handlers_group)
    app.add_handler(
        ChatCommandHandler("spam_detector_model", _mode_model, require_admin=True),
        group=handlers_group,
    )
    app.add_handler(
        ChatCommandHandler("spam_detector_jev", _mode_jev, require_admin=True),
        group=handlers_group,
    )
    app.add_handler(
        ChatCommandHandler("spam_detector_off", _mode_off, require_admin=True),
        group=handlers_group,
    )
    app.add_handler(ChatCommandHandler("spam_ban", _status), group=handlers_group)
    app.add_handler(
        ChatCommandHandler("spam_ban_on", _ban_on, require_admin=True),
        group=handlers_group,
    )
    app.add_handler(
        ChatCommandHandler("spam_ban_off", _ban_off, require_admin=True),
        group=handlers_group,
    )
    app.add_handler(
        MessageHandler(
            group_chat_filter()
            & filters.ChatType.GROUPS
            & ~filters.StatusUpdate.ALL
            & ~filters.UpdateType.EDITED_MESSAGE,
            on_message,
            block=False,
        ),
        group=handlers_group,
    )
    app.add_handler(
        ChatMemberHandler(on_member_update, ChatMemberHandler.CHAT_MEMBER, block=False),
        group=handlers_group,
    )
    app.add_handler(
        MessageHandler(
            group_chat_filter() & filters.StatusUpdate.NEW_CHAT_MEMBERS,
            on_new_members,
            block=False,
        ),
        group=handlers_group,
    )
