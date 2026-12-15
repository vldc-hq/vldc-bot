import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast

from telegram import Chat, ChatPermissions, Update, User
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import get_group_chat_id
from permissions import ADMIN_STATUSES
from typing_utils import App
from utils.towel_content import (
    ImageAttachment,
    MEMBER_PERMISSIONS,
    QUARANTINE_PERMISSIONS,
    extract_message_image,
    extract_message_text,
    format_monitored_content_summary,
    get_ban_retry_delay,
    is_intermittent_ban_error,
)

logger = logging.getLogger(__name__)


def is_configured_group_chat(
    chat: Optional[Chat], context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if chat is None:
        return False
    chat_type = getattr(chat, "type", None)
    if chat_type is not None and chat_type not in {
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    }:
        return False

    group_chat_id = get_group_chat_id() or ""
    if not group_chat_id:
        return True
    if group_chat_id.lstrip("-").isdigit():
        return chat.id == int(group_chat_id)

    cached_id = context.bot_data.get("group_chat_id_resolved")
    if isinstance(cached_id, int):
        return chat.id == cached_id

    chat_username = (getattr(chat, "username", None) or "").lstrip("@").lower()
    return bool(chat_username) and chat_username == group_chat_id.lstrip("@").lower()


async def get_bot_user_id(context: ContextTypes.DEFAULT_TYPE) -> int:
    bot_user_id = context.bot_data.get("bot_user_id")
    if isinstance(bot_user_id, int):
        return bot_user_id
    bot_user = await context.bot.get_me()
    context.bot_data["bot_user_id"] = bot_user.id
    return bot_user.id


async def safe_delete_message(
    chat_id: int, message_id: int, context: ContextTypes.DEFAULT_TYPE
) -> None:
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError as err:
        logger.info("can't delete msg %s: %s", message_id, err)


async def delete_rel_messages_list(
    chat_id: int, rel_messages: List[int], context: ContextTypes.DEFAULT_TYPE
) -> None:
    for msg_id in rel_messages:
        await safe_delete_message(chat_id, msg_id, context)


async def safe_answer_callback(
    context: ContextTypes.DEFAULT_TYPE, query_id: str, text: str
) -> None:
    try:
        await context.bot.answer_callback_query(query_id, text, show_alert=True)
    except TelegramError as err:
        logger.info("can't answer callback query %s: %s", query_id, err)


async def cleanup_cleared_quarantine_users(
    app: App, quarantined: List[Dict[str, Any]], group_chat_id: str
) -> None:
    bot = getattr(app, "bot", None)
    if bot is None:
        return
    try:
        if group_chat_id.strip().lstrip("-").isdigit():
            chat_id = int(group_chat_id.strip())
        else:
            chat_info = await bot.get_chat(chat_id=group_chat_id)
            chat_id = chat_info.id
    except TelegramError as err:
        logger.warning("can't resolve chat_id on towel_mode_off cleanup: %s", err)
        return

    bot_data = cast(Dict[str, Any], getattr(app, "bot_data", {}) or {})
    raw_cache = bot_data.get("chat_metadata_cache")
    target_perms = MEMBER_PERMISSIONS
    if isinstance(raw_cache, dict):
        entry = cast(Dict[int, Dict[str, Any]], raw_cache).get(chat_id)
        if isinstance(entry, dict) and isinstance(
            entry.get("permissions"), ChatPermissions
        ):
            target_perms = cast(ChatPermissions, entry["permissions"])

    for entry in quarantined:
        user_id = int(entry["_id"])
        try:
            await bot.restrict_chat_member(chat_id, user_id, target_perms)
        except TelegramError as err:
            logger.info("can't unrestrict user %s on towel_mode_off: %s", user_id, err)


async def get_chat_metadata(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[Optional[int], Optional[ChatPermissions]]:
    raw_cache = context.bot_data.setdefault("chat_metadata_cache", {})
    cache = cast(Dict[int, Dict[str, Any]], raw_cache)
    if chat_id in cache:
        entry = cache[chat_id]
        return entry.get("linked_chat_id"), entry.get("permissions")

    try:
        chat_info = await context.bot.get_chat(chat_id=chat_id)
    except TelegramError as err:
        logger.warning("failed to fetch chat metadata for %s: %s", chat_id, err)
        return None, None

    raw_linked = getattr(chat_info, "linked_chat_id", None)
    linked_chat_id = raw_linked if isinstance(raw_linked, int) else None
    raw_perms = getattr(chat_info, "permissions", None)
    permissions = raw_perms if isinstance(raw_perms, ChatPermissions) else None
    cache[chat_id] = {
        "linked_chat_id": linked_chat_id,
        "permissions": permissions,
    }
    if linked_chat_id is not None:
        context.bot_data["linked_chat_id"] = linked_chat_id
    return linked_chat_id, permissions


async def get_linked_chat_id(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE
) -> Optional[int]:
    cached_linked = context.bot_data.get("linked_chat_id")
    if isinstance(cached_linked, int):
        return cached_linked
    linked_chat_id, _ = await get_chat_metadata(chat_id, context)
    return linked_chat_id


async def restrict_quarantined_user(
    chat_id: int,
    user_id: int,
    quarantine_minutes: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    try:
        until = datetime.now(timezone.utc) + timedelta(minutes=quarantine_minutes)
        await context.bot.restrict_chat_member(
            chat_id, user_id, QUARANTINE_PERMISSIONS, until_date=until
        )
        return True
    except TelegramError as err:
        logger.info("can't restrict quarantined user %s: %s", user_id, err)
        return False


async def restore_member_permissions(
    chat_id: int,
    user_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    max_retries: int = 2,
) -> bool:
    raw_cache = context.bot_data.get("chat_metadata_cache")
    target_perms = MEMBER_PERMISSIONS
    if isinstance(raw_cache, dict):
        entry = cast(Dict[int, Dict[str, Any]], raw_cache).get(chat_id)
        if isinstance(entry, dict) and isinstance(
            entry.get("permissions"), ChatPermissions
        ):
            target_perms = cast(ChatPermissions, entry["permissions"])

    for attempt in range(max_retries + 1):
        try:
            await context.bot.restrict_chat_member(chat_id, user_id, target_perms)
            return True
        except TelegramError as err:
            if not is_intermittent_ban_error(err) or attempt == max_retries:
                logger.warning("can't unrestrict user %s: %s", user_id, err)
                return False
            await asyncio.sleep(get_ban_retry_delay(err, attempt))
    return False


async def check_admin_status(
    chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE
) -> Optional[bool]:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
    except TelegramError as err:
        logger.warning(
            "admin check failed for user %s in chat %s: %s", user_id, chat_id, err
        )
        return None
    return member.status in ADMIN_STATUSES


async def get_user_bio(
    user_id: int, context: ContextTypes.DEFAULT_TYPE
) -> Optional[str]:
    try:
        chat_info = await context.bot.get_chat(user_id)
    except TelegramError as err:
        logger.debug("failed to fetch user bio for %s: %s", user_id, err)
        return None
    return chat_info.bio


async def resolve_group_chat_id(
    group_chat_id: int | str, context: ContextTypes.DEFAULT_TYPE
) -> int:
    cached = context.bot_data.get("group_chat_id_resolved")
    if isinstance(cached, int):
        return cached
    if isinstance(group_chat_id, int):
        context.bot_data["group_chat_id_resolved"] = group_chat_id
        return group_chat_id
    stripped = group_chat_id.strip()
    if stripped.lstrip("-").isdigit():
        resolved = int(stripped)
        context.bot_data["group_chat_id_resolved"] = resolved
        return resolved
    chat_info = await context.bot.get_chat(chat_id=group_chat_id)
    context.bot_data["group_chat_id_resolved"] = chat_info.id
    raw_linked = getattr(chat_info, "linked_chat_id", None)
    linked_chat_id = raw_linked if isinstance(raw_linked, int) else None
    raw_perms = getattr(chat_info, "permissions", None)
    permissions = raw_perms if isinstance(raw_perms, ChatPermissions) else None
    raw_cache = context.bot_data.setdefault("chat_metadata_cache", {})
    cast(Dict[int, Dict[str, Any]], raw_cache)[chat_info.id] = {
        "linked_chat_id": linked_chat_id,
        "permissions": permissions,
    }
    if linked_chat_id is not None:
        context.bot_data["linked_chat_id"] = linked_chat_id
    return chat_info.id


async def notify_ban_failure(
    chat_id: int,
    user: User,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    err: Optional[TelegramError],
    retries: int,
    monitored_count: int,
) -> None:
    if retries > 0:
        msg = (
            f"Не удалось забанить {user.name} (id={user.id}) после {retries} "
            f"попыток: {err}. Продолжаю следить за следующими "
            f"{monitored_count} сообщениями."
        )
    else:
        msg = (
            f"Не удалось забанить {user.name} (id={user.id}): {err}. "
            f"Продолжаю следить за следующими "
            f"{monitored_count} сообщениями."
        )
    try:
        await context.bot.send_message(chat_id, msg)
    except TelegramError as send_err:
        logger.error(
            "Failed to notify chat %s about ban failure for %s: %s",
            chat_id,
            user.id,
            send_err,
        )


async def handle_sender_chat_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sender_chat: Chat,
    *,
    spam_check: Callable[
        [str, Optional[ImageAttachment]], Awaitable[Tuple[bool, Optional[float]]]
    ],
    towel_logger: logging.Logger,
) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return

    body_text = extract_message_text(message)
    header_parts: List[str] = []
    if getattr(sender_chat, "title", None):
        header_parts.append(f"Channel: {sender_chat.title}")
    if getattr(sender_chat, "username", None):
        header_parts.append(f"Channel username: @{sender_chat.username}")
    if body_text:
        header_parts.append(body_text)
    combined_text = "\n".join(header_parts)
    image = await extract_message_image(message)
    if not combined_text and image is None:
        return

    spam, prob = await spam_check(combined_text, image)
    if spam:
        content_summary = format_monitored_content_summary(combined_text, image)
        await safe_delete_message(chat.id, message.message_id, context)
        try:
            await context.bot.ban_chat_sender_chat(chat.id, sender_chat.id)
        except TelegramError as err:
            towel_logger.error(
                "Failed to ban sender_chat %s (%s) in chat %s: %s",
                sender_chat.id,
                getattr(sender_chat, "title", None),
                chat.id,
                err,
            )
            return
        towel_logger.warning(
            "Banned external sender_chat %s (%s) for spam (prob=%s): %s",
            sender_chat.id,
            getattr(sender_chat, "title", None),
            prob,
            content_summary,
        )
        return

    towel_logger.info(
        "External channel message %s from %s (%s) clean (prob=%s)",
        message.message_id,
        sender_chat.id,
        getattr(sender_chat, "title", None),
        prob,
    )
