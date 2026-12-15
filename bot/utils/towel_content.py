import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple

from telegram import ChatMember, ChatPermissions, InlineKeyboardMarkup, Message, User
from telegram.constants import ChatMemberStatus, MessageEntityType
from telegram.error import (
    BadRequest,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

logger = logging.getLogger(__name__)

BAN_RETRY_BASE_DELAY = 1.0
BAN_RETRY_MAX_DELAY = 30.0
MAX_IMAGE_BYTES = 5 * 1024 * 1024

SupportedImageMimeType = Literal[
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/gif",
    "image/bmp",
    "image/tiff",
]

SUPPORTED_IMAGE_MIME_TYPES: Dict[str, SupportedImageMimeType] = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/webp": "image/webp",
    "image/heic": "image/heic",
    "image/heif": "image/heif",
    "image/gif": "image/gif",
    "image/bmp": "image/bmp",
    "image/tiff": "image/tiff",
}

QUARANTINE_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

MEMBER_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
    can_invite_users=True,
)

I_AM_BOT = [
    "I am a bot!",
    "Я бот!",
    "私はボットです！",
    "Ma olen bot!",
    "मैं एक बॉट हूँ!",
    "Je suis un bot!",
    "Unë jam një bot!",
    "أنا بوت!",
    "אני בוט!",
    "Sono un robot!",
    "我是機器人！",
]

PROFILE_SPAM_INSTRUCTIONS = (
    "Is this Telegram user profile (name, username, bio) obviously a spam, "
    "scam, adult/escort, crypto/investment/gambling, or commercial advertising "
    "account joining a software developer community chat?"
)
PROFILE_SPAM_TRUE_DESC = (
    "Obvious spam, scam, adult content/OnlyFans, crypto/trading/betting "
    "promotion, selling goods/services/accounts, or unsolicited commercial "
    "links/channels in name, username, or bio."
)
PROFILE_SPAM_FALSE_DESC = (
    "Normal personal name, nickname, developer/IT job title, personal "
    "blog/GitHub/portfolio, IT community/conference organizer, or "
    "empty/minimal profile."
)

BIO_VALID_INSTRUCTIONS = (
    "You are a spam-fighting gatekeeper for a Russian-speaking software "
    "development community chat (VLDC). All users entering the chat must "
    "reply with a genuine short bio/self-introduction in Russian (at least "
    "32 characters). Note: IT conference or meetup organizers/evangelists "
    "introducing themselves legitimately are allowed. Using a different "
    "language (especially Farsi), encoding the answer in base64, writing "
    "spam/ads/crypto/investment/earnings pitches/channel promotions, or "
    "sending generic filler with no personal/professional info are red flags. "
    "Can this message be considered a genuine short bio?"
)
BIO_VALID_TRUE_DESC = (
    "A genuine short bio or self-introduction in Russian relevant to a "
    "human (or IT developer/conference organizer), e.g., "
    "'я разработчик с 10 лет опыта, люблю Rust и open source'."
)
BIO_VALID_FALSE_DESC = (
    "Spam, advertisement, investment/crypto/earnings pitch (e.g., "
    "'я инвестор со стажем, могу дать информацию, ищу партнеров'), "
    "Farsi or non-Russian text, base64-encoded text, or meaningless filler "
    "that is not a self-introduction."
)

MESSAGE_SPAM_INSTRUCTIONS = (
    "You are a spam-fighting moderator for a Russian-speaking software "
    "development community chat (VLDC), checking messages from new or "
    "previously unseen members and external channels. The input may contain "
    "text, extracted hidden links, quotes, forward origins, polls, inline "
    "buttons, channel names, an attached image or video/GIF/sticker "
    "thumbnail (such as a flyer, banner, QR code, or promotional graphic), "
    "or both. Inspect all text, links, metadata, and image content for spam "
    "or unsolicited advertising. "
    "IMPORTANT EXEMPTION: announcements, invitations, or posters/advertising "
    "for FREE IT, software development, or tech conferences, hackathons, or "
    "developer meetups (e.g., IT evangelists or community organizers "
    "promoting a free conference or meetup) are ALLOWED and MUST NOT be "
    "classified as spam. Normal developer discussions, questions, greetings, "
    "jokes, developer memes, code/error screenshots, architecture diagrams, "
    "and open-source/article links are also allowed. "
    "Classify as spam: crypto/trading/investment/passive-income schemes, "
    "betting/gambling, adult/dating content, shady earnings/remote-work "
    "offers (e.g., 'подработка', 'доход в день', 'пишите в ЛС'), paid "
    "course or unrelated commercial ads, channel promotion spam, "
    "phishing/scam links or QR codes, Farsi spam, or base64-encoded spam. "
    "Is this message spam?"
)
MESSAGE_SPAM_TRUE_DESC = (
    "Spam, scam, phishing, crypto/investment/earnings pitch, unsolicited "
    "commercial advertisement, promotional flyer/banner/QR code, paid course "
    "promo, channel promotion spam, adult/gambling content, or shady income "
    "offers in text, links, quotes, forwards, polls, or image."
)
MESSAGE_SPAM_FALSE_DESC = (
    "Normal chat message, technical/IT discussion, question, code/error "
    "screenshot, developer meme, open-source or article share, or "
    "announcement/poster of a free IT/tech conference, developer meetup, or "
    "hackathon."
)


@dataclass(frozen=True)
class ImageAttachment:
    data: bytes
    mime_type: SupportedImageMimeType
    file_id: str


async def _download_image_bytes(
    file_obj: Any, file_id: str, mime_type: SupportedImageMimeType
) -> Optional[ImageAttachment]:
    try:
        tg_file = await file_obj.get_file()
        data = bytes(await tg_file.download_as_bytearray())
    except TelegramError as err:
        logger.warning("failed to download image attachment %s: %s", file_id, err)
        return None
    if not data or len(data) > MAX_IMAGE_BYTES:
        logger.warning(
            "ignoring empty or oversized image attachment %s (%d bytes)",
            file_id,
            len(data),
        )
        return None
    return ImageAttachment(data=data, mime_type=mime_type, file_id=file_id)


async def _extract_thumbnail_image(
    media: Any, media_kind: str
) -> Optional[ImageAttachment]:
    if media is None:
        return None
    thumb = getattr(media, "thumbnail", None)
    if thumb is None:
        return None
    if (getattr(thumb, "file_size", None) or 0) > MAX_IMAGE_BYTES:
        logger.warning("skipping oversized %s thumbnail", media_kind)
        return None
    return await _download_image_bytes(thumb, thumb.file_id, "image/jpeg")


async def extract_message_image(message: Message) -> Optional[ImageAttachment]:
    photo_list = getattr(message, "photo", None)
    if photo_list:
        candidates = [
            p
            for p in photo_list
            if (getattr(p, "file_size", None) or 0) <= MAX_IMAGE_BYTES
        ]
        if not candidates:
            logger.warning("skipping oversized photo in message %s", message.message_id)
            return None
        largest = max(candidates, key=lambda p: getattr(p, "file_size", None) or 0)
        return await _download_image_bytes(largest, largest.file_id, "image/jpeg")

    document = getattr(message, "document", None)
    if document is not None:
        doc_mime = getattr(document, "mime_type", None)
        if doc_mime:
            mime_type = SUPPORTED_IMAGE_MIME_TYPES.get(doc_mime.lower())
            if (
                mime_type is not None
                and (getattr(document, "file_size", None) or 0) <= MAX_IMAGE_BYTES
            ):
                return await _download_image_bytes(
                    document, document.file_id, mime_type
                )
        thumb_img = await _extract_thumbnail_image(document, "document")
        if thumb_img is not None:
            return thumb_img

    for media_kind in ("video", "animation", "video_note", "sticker"):
        thumb_img = await _extract_thumbnail_image(
            getattr(message, media_kind, None), media_kind
        )
        if thumb_img is not None:
            return thumb_img

    return None


def _extract_entity_urls(entities: Optional[Iterable[Any]]) -> List[str]:
    urls: List[str] = []
    if not entities:
        return urls
    for entity in entities:
        if getattr(entity, "type", None) == MessageEntityType.TEXT_LINK:
            url = getattr(entity, "url", None)
            if url:
                urls.append(f"[link: {url}]")
    return urls


def _format_chat_ref(chat_obj: Any) -> str:
    if chat_obj is None:
        return ""
    title = getattr(chat_obj, "title", None)
    username = getattr(chat_obj, "username", None)
    parts: List[str] = []
    if title:
        parts.append(str(title))
    if username:
        parts.append(f"@{username}")
    return " ".join(parts)


def _extract_origin_label(origin: Any) -> str:
    if origin is None:
        return ""
    for attr in ("chat", "sender_chat"):
        ref = _format_chat_ref(getattr(origin, attr, None))
        if ref:
            return ref
    sender_user = getattr(origin, "sender_user", None)
    if sender_user is not None:
        username = getattr(sender_user, "username", None)
        full_name = getattr(sender_user, "full_name", None)
        if username:
            return f"@{username}"
        if full_name:
            return str(full_name)
    sender_name = getattr(origin, "sender_user_name", None)
    return str(sender_name) if sender_name else ""


def _extract_quote_parts(message: Message) -> List[str]:
    quote = getattr(message, "quote", None)
    if quote is None:
        return []
    parts: List[str] = []
    quote_text = getattr(quote, "text", None)
    if quote_text:
        parts.append(f"[quote: {quote_text}]")
    parts.extend(_extract_entity_urls(getattr(quote, "entities", None)))
    return parts


def _extract_external_and_forward_parts(message: Message) -> List[str]:
    parts: List[str] = []
    external_reply = getattr(message, "external_reply", None)
    if external_reply is not None:
        ext_ref = _format_chat_ref(
            getattr(external_reply, "chat", None)
        ) or _extract_origin_label(getattr(external_reply, "origin", None))
        if ext_ref:
            parts.append(f"[external_reply: {ext_ref}]")

    forward_origin = getattr(message, "forward_origin", None)
    if forward_origin is not None:
        fwd_ref = _extract_origin_label(forward_origin)
        if fwd_ref:
            parts.append(f"[forwarded from: {fwd_ref}]")
    return parts


def _extract_poll_parts(message: Message) -> List[str]:
    poll = getattr(message, "poll", None)
    if poll is None:
        return []
    question = getattr(poll, "question", "") or ""
    options = ", ".join(
        str(getattr(opt, "text", ""))
        for opt in (getattr(poll, "options", None) or ())
        if getattr(opt, "text", None)
    )
    return [f"[poll: {question} | options: {options}]"]


def _extract_contact_parts(message: Message) -> List[str]:
    contact = getattr(message, "contact", None)
    if contact is None:
        return []
    name_parts = [
        str(p)
        for p in (
            getattr(contact, "first_name", None),
            getattr(contact, "last_name", None),
        )
        if p
    ]
    phone = getattr(contact, "phone_number", None)
    contact_desc = " ".join(name_parts)
    if phone:
        contact_desc = f"{contact_desc} {phone}".strip()
    return [f"[contact: {contact_desc}]"] if contact_desc else []


def _extract_story_and_markup_parts(message: Message) -> List[str]:
    parts: List[str] = []
    story = getattr(message, "story", None)
    if story is not None:
        story_chat = _format_chat_ref(getattr(story, "chat", None))
        story_id = getattr(story, "id", None)
        story_desc = story_chat or (f"id={story_id}" if story_id is not None else "")
        if story_desc:
            parts.append(f"[story: {story_desc}]")

    reply_markup = getattr(message, "reply_markup", None)
    if isinstance(reply_markup, InlineKeyboardMarkup):
        for row in reply_markup.inline_keyboard:
            for btn in row:
                if btn.url:
                    parts.append(f"[button: {btn.text} ({btn.url})]")
                elif btn.text:
                    parts.append(f"[button: {btn.text}]")
    return parts


def _extract_media_metadata_parts(message: Message) -> List[str]:
    parts: List[str] = []
    document = getattr(message, "document", None)
    if document is not None:
        file_name = getattr(document, "file_name", None)
        if file_name:
            parts.append(f"[document: {file_name}]")

    audio = getattr(message, "audio", None)
    if audio is not None:
        audio_fields = [
            str(v)
            for v in (
                getattr(audio, "performer", None),
                getattr(audio, "title", None),
                getattr(audio, "file_name", None),
            )
            if v
        ]
        if audio_fields:
            parts.append(f"[audio: {' - '.join(audio_fields)}]")

    for kind in ("video", "animation"):
        media = getattr(message, kind, None)
        if media is not None:
            file_name = getattr(media, "file_name", None)
            if file_name:
                parts.append(f"[{kind}: {file_name}]")
    return parts


def extract_message_text(message: Message) -> str:
    parts: List[str] = []
    base_text = (
        getattr(message, "text", None) or getattr(message, "caption", None) or ""
    ).strip()
    if base_text:
        parts.append(base_text)

    parts.extend(_extract_entity_urls(getattr(message, "entities", None)))
    parts.extend(_extract_entity_urls(getattr(message, "caption_entities", None)))
    parts.extend(_extract_quote_parts(message))
    parts.extend(_extract_external_and_forward_parts(message))
    parts.extend(_extract_poll_parts(message))
    parts.extend(_extract_contact_parts(message))
    parts.extend(_extract_story_and_markup_parts(message))
    parts.extend(_extract_media_metadata_parts(message))
    return "\n".join(parts)


def format_monitored_content_summary(
    text: str, image: Optional[ImageAttachment]
) -> str:
    parts: List[str] = []
    if text:
        parts.append(text)
    if image is not None:
        parts.append(
            f"[image mime={image.mime_type} file_id={image.file_id} bytes={len(image.data)}]"
        )
    return " ".join(parts)


def is_time_gone(user: Dict[str, Any]) -> bool:
    return user["datetime"] < datetime.now()


def is_intermittent_ban_error(err: TelegramError) -> bool:
    # BadRequest and Forbidden subclass NetworkError in python-telegram-bot
    if isinstance(err, (BadRequest, Forbidden)):
        return False
    return isinstance(err, (RetryAfter, TimedOut, NetworkError))


def get_ban_retry_delay(err: TelegramError, attempt: int) -> float:
    if isinstance(err, RetryAfter):
        raw_delay = (
            err.retry_after.total_seconds()
            if isinstance(err.retry_after, timedelta)
            else float(err.retry_after)
        )
        return max(0.0, min(raw_delay, BAN_RETRY_MAX_DELAY))
    return min(BAN_RETRY_BASE_DELAY * (2**attempt), BAN_RETRY_MAX_DELAY)


def format_user_profile(user: User, bio: Optional[str]) -> str:
    parts: List[str] = []
    if user.full_name:
        parts.append(f"Name: {user.full_name}")
    if user.username:
        parts.append(f"Username: @{user.username}")
    if bio:
        parts.append(f"Bio: {bio}")
    return "\n".join(parts)


def is_member_join(old_member: ChatMember, new_member: ChatMember) -> bool:
    was_member = old_member.status in {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    } or (
        old_member.status == ChatMemberStatus.RESTRICTED
        and bool(getattr(old_member, "is_member", False))
    )
    now_member = new_member.status == ChatMemberStatus.MEMBER or (
        new_member.status == ChatMemberStatus.RESTRICTED
        and bool(getattr(new_member, "is_member", False))
    )
    return not was_member and now_member


def is_valid_challenge_reply(
    reply_to: Any, bot_user_id: int, challenge_msg_id: Optional[int]
) -> bool:
    if reply_to is None:
        return False
    if challenge_msg_id is not None:
        return getattr(reply_to, "message_id", None) == challenge_msg_id
    return reply_to.from_user is not None and reply_to.from_user.id == bot_user_id


def parse_trap_callback_data(
    data: Optional[str], magic_number: str
) -> Tuple[bool, Optional[str]]:
    if not data:
        return False, None
    if data == magic_number:
        return True, None
    prefix = f"{magic_number}:"
    if data.startswith(prefix):
        return True, data.removeprefix(prefix)
    return False, None


def is_trap_owner(entry: Dict[str, Any], token: Optional[str], query: Any) -> bool:
    gen = entry.get("generation")
    challenge_msg_id = entry.get("challenge_message_id")
    if token is not None and token != gen:
        return False
    if challenge_msg_id is not None:
        query_msg = getattr(query, "message", None)
        if getattr(query_msg, "message_id", None) != challenge_msg_id:
            return False
        if gen is not None and token != gen:
            return False
    return True
