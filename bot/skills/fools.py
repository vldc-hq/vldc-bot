import logging
import os
from asyncio import to_thread
from time import time
from typing import Any, Callable, cast
from telegram import Message, Update, User
from telegram.constants import MessageLimit
from telegram.error import BadRequest, TelegramError
from telegram.ext import MessageHandler, ContextTypes, filters

from db.sqlite import db
from tg_filters import group_chat_filter
from mode import Mode, OFF
from typing_utils import App

logger = logging.getLogger(__name__)

try:
    from google.cloud import translate
except Exception as exc:  # pylint: disable=broad-except
    translate = None
    logger.warning("google translate unavailable; fools mode disabled: %s", exc)

mode = Mode(mode_name="fools_mode", default=OFF)


@mode.add
def _add_global_fools_mode(app: App, handlers_group: int) -> None:
    if translate is None:
        logger.warning("fools mode disabled: google translate not available")
        return
    logger.info("registering fools handlers")

    group_filter = group_chat_filter()
    app.add_handler(
        MessageHandler(
            ~filters.StatusUpdate.ALL & group_filter,
            mesaĝa_traduko,
            block=False,
        ),
        group=handlers_group,
    )


class _RollFoolsFilter(filters.MessageFilter):
    def filter(self, message: Message) -> bool:
        user = message.from_user
        return (
            user is not None
            and not user.is_bot
            and message.sender_chat is None
            and db.is_roll_fools_active(message.chat_id, user.id, int(time()))
        )


def add_fools_mode(app: App, handlers_group: int) -> None:
    _add_global_fools_mode(app, handlers_group)
    if translate is None:
        return
    # The global handler is appended to the same group when enabled.
    # PTB runs the first matching handler, so each message is translated once.
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE
            & filters.ChatType.GROUPS
            & filters.TEXT
            & ~filters.COMMAND
            & _RollFoolsFilter(),
            _translate_roll_fools,
            block=False,
        ),
        group=handlers_group,
    )


def _fools_style(user: User) -> tuple[str, str]:
    if user.name == "@KittyHawk1":
        return "he", "🧘‍♂️"
    magia_nombro = sum(ord(c) for c in user.full_name)
    lingvoj = ["ro", "uk", "sr", "sk", "sl", "uz", "bg", "mn", "kk"]
    return lingvoj[magia_nombro % len(lingvoj)], chr(ord("😀") + magia_nombro % 75)


async def _translate_roll_fools(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message, user = update.message, update.effective_user
    if message is None or user is None or not message.text:
        return
    lingvo, emoji = _fools_style(user)
    try:
        translated = await to_thread(traduki, message.text, lingvo)
    except Exception as err:  # pylint: disable=broad-exception-caught
        logger.warning("roll fools translation failed: %s", err)
        return
    text = f"{emoji} {user.full_name}: {translated}"
    if not translated.strip() or len(text) > MessageLimit.MAX_TEXT_LENGTH:
        return
    try:
        await message.delete()
        await message.reply_text(text, do_quote=False, parse_mode=None)
    except TelegramError as err:
        logger.info("roll fools could not replace original: %s", err)


async def mesaĝa_traduko(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None or update.effective_chat is None:
        return
    message = update.message
    text = message.text or ""
    user: User | None = update.effective_user
    if user is None:
        return
    chat_id = update.effective_chat.id

    try:
        await context.bot.delete_message(chat_id, message.message_id)
    except (BadRequest, TelegramError) as err:
        logger.info("can't delete msg: %s", err)

    # akiri avataron kaj lingvon por uzanto kiel Jedajo
    lingvo, emoji = _fools_style(user)
    try:
        translated = traduki(text, lingvo)
    except Exception as err:  # pylint: disable=broad-except
        logger.warning("translation failed, sending original: %s", err)
        translated = text
    try:
        await context.bot.send_message(
            chat_id, f"{emoji} {user.full_name}: {translated}"
        )
    except TelegramError as err:
        logger.info("can't translate msg: %s, because of: %s", text, err)


def f(text: str, lingvo: str) -> str:
    if translate is None:
        raise RuntimeError("google translate is not available")
    project_id = os.getenv("GOOGLE_PROJECT_ID")
    if not project_id:
        raise RuntimeError("GOOGLE_PROJECT_ID is not set")

    client = cast(Any, translate.TranslationServiceClient())

    parent = client.common_location_path(project_id, "global")

    response = client.translate_text(
        parent=parent,
        contents=[text],
        mime_type="text/plain",
        source_language_code="ru",
        target_language_code=lingvo,
    )

    return response.translations[0].translated_text


def _make_traduki(func: Callable[[str, str], str]) -> Callable[[str, str], str]:
    def tr(string: str, lang: str) -> str:
        if len(string) < 1:
            raise ValueError("nothing to translate")
        return func(string, lang)

    return tr


traduki = _make_traduki(f)
