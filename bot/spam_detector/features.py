# pyright: basic
import re
import unicodedata
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

MAX_KEY_CHARS = 192
KEY_WORD_RE = re.compile(r"\w+")
KEY_VARIABLE_RE = re.compile(
    r"(?:https?://\S+|t\.me/\S+|@\w+|www\.\S+|\+?\d[\d ()-]{7,}\d|\d+)",
    re.IGNORECASE,
)

URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{3,}")
PRICE_RE = re.compile(
    r"(?:\d[\d\s.,]*\s*(?:₽|руб|р\.|usd|eur|€|\$|btc|eth|usdt)"
    r"|(?:₽|руб|usd|eur|€|\$)\s*\d)",
    re.IGNORECASE,
)
CONTACT_RE = re.compile(r"(?:t\.me/|@[A-Za-z0-9_]{3,}|\+?\d[\d\s()-]{8,}\d)")
EMOJI_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U00002600-\U000027bf"
    "\U0001f1e6-\U0001f1ff"
    "\U00002190-\U000021ff"
    "\U00002b00-\U00002bff"
    "]+"
)


def template_key(text: str) -> str:
    """Campaign wording with variable parts (links, handles, numbers) collapsed."""
    normalized = unicodedata.normalize("NFKC", (text or "")[:MAX_KEY_CHARS]).casefold()
    words = KEY_WORD_RE.findall(KEY_VARIABLE_RE.sub(" marker ", normalized))
    return " ".join(words[:16])


def exact_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", (text or "")[:MAX_KEY_CHARS]).casefold()
    return " ".join(normalized.split())


def _letters(text: str) -> list[str]:
    return [ch for ch in text if ch.isalpha()]


def _ratio(part: int, total: int) -> float:
    return float(part) / float(total) if total else 0.0


def _media_count(message: Any) -> int:
    if message is None:
        return 0
    names = (
        "photo",
        "video",
        "document",
        "audio",
        "voice",
        "sticker",
        "animation",
        "video_note",
    )
    return sum(1 for name in names if getattr(message, name, None) is not None)


def text_features(text: str, message: Optional[Any] = None) -> dict[str, float]:
    """Cheap, dependency-free message-shape features used by the risk model."""
    text = text or ""
    letters = _letters(text)
    upper = sum(1 for ch in letters if ch.isupper())
    emoji = sum(len(m.group(0)) for m in EMOJI_RE.finditer(text))
    entities = getattr(message, "entities", None)
    entity_links = 0
    entity_mentions = 0
    if entities:
        entity_links = sum(1 for e in entities if getattr(e, "type", "") == "url")
        entity_mentions = sum(
            1 for e in entities if getattr(e, "type", "") == "mention"
        )
    link_count = max(len(URL_RE.findall(text)), entity_links)
    mention_count = max(len(MENTION_RE.findall(text)), entity_mentions)
    has_contact = bool(CONTACT_RE.search(text) or mention_count or link_count)
    reply = getattr(message, "reply_to_message", None) if message is not None else None
    reply_user = getattr(reply, "from_user", None) if reply is not None else None
    own_user = getattr(message, "from_user", None) if message is not None else None
    reply_same = bool(
        reply_user is not None
        and own_user is not None
        and getattr(reply_user, "id", None) == getattr(own_user, "id", None)
    )
    return {
        "text_len": float(len(text)),
        "emoji_ratio": _ratio(emoji, len(text)),
        "uppercase_ratio": _ratio(upper, len(letters)),
        "link_count": float(link_count),
        "mention_count": float(mention_count),
        "has_price": float(bool(PRICE_RE.search(text))),
        "has_contact": float(has_contact),
        "has_media": float(bool(_media_count(message))),
        "media_types": float(_media_count(message)),
        "is_reply": float(reply is not None),
        "forwarded": float(
            getattr(message, "forward_origin", None) is not None
            if message is not None
            else False
        ),
        "newline_count": float(text.count("\n")),
        "reply_same_author": float(reply_same),
    }


def history_features(
    stats: Optional[Mapping[str, Any]],
    joined_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> dict[str, Optional[float]]:
    """Point-in-time counters. Missing history is NaN, never zero-fake age."""
    now = now or datetime.now()
    stats = stats or {}
    first_seen = stats.get("first_seen")
    last_seen = stats.get("last_seen")
    out: dict[str, Optional[float]] = {
        "prior_messages": float(stats.get("messages", 0)),
        "prior_age_h": (
            (now - first_seen).total_seconds() / 3600 if first_seen else None
        ),
        "prior_gap_h": (now - last_seen).total_seconds() / 3600 if last_seen else None,
        "prior_hour_messages": float(stats.get("hour_messages", 0)),
        "prior_link_messages": float(stats.get("links", 0)),
        "prior_media_messages": float(stats.get("media", 0)),
        "prior_reply_messages": float(stats.get("replies", 0)),
        "prior_spam_messages": float(stats.get("spam_verdicts", 0)),
        "prior_legit_messages": float(stats.get("legit_verdicts", 0)),
        "prior_replies_received": float(stats.get("replies_received", 0)),
        "seconds_since_join": (now - joined_at).total_seconds() if joined_at else None,
        "messages_since_join": float(stats.get("messages", 0)),
    }
    return out


def history_from_events(
    events: Sequence[Mapping[str, Any]],
    now: datetime,
    joined_at: Optional[datetime],
    replies_received: int,
) -> dict[str, Optional[float]]:
    """Deployable history: prior observed messages only, no model verdicts."""
    first_seen = events[0]["seen_at"] if events else joined_at
    hour = [row for row in events if (now - row["seen_at"]).total_seconds() < 3600]
    since_join = (
        [row for row in events if row["seen_at"] >= joined_at]
        if joined_at is not None
        else events
    )
    return {
        "prior_messages": float(len(events)),
        "prior_age_h": (
            (now - first_seen).total_seconds() / 3600
            if first_seen is not None
            else None
        ),
        "prior_gap_h": (
            (now - events[-1]["seen_at"]).total_seconds() / 3600 if events else None
        ),
        "prior_hour_messages": float(len(hour)),
        "prior_link_messages": float(sum(1 for row in events if row["link_count"])),
        "prior_media_messages": float(sum(1 for row in events if row["has_media"])),
        "prior_reply_messages": float(sum(1 for row in events if row["is_reply"])),
        "prior_spam_messages": None,
        "prior_legit_messages": None,
        "prior_replies_received": float(replies_received),
        "seconds_since_join": (
            (now - joined_at).total_seconds() if joined_at is not None else None
        ),
        "messages_since_join": float(len(since_join)),
    }


def live_features(
    text: str,
    message: Optional[Any],
    events: Sequence[Mapping[str, Any]],
    joined_at: Optional[datetime],
    replies_received: int,
    *,
    template_counts: tuple[int, int] = (0, 0),
    exact_counts: tuple[int, int] = (0, 0),
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    now = now or datetime.now()
    out = {
        **text_features(text, message),
        **history_from_events(events, now, joined_at, replies_received),
    }
    out.update(
        template_24h=float(template_counts[0]),
        template_authors_24h=float(template_counts[1]),
        exact_24h=float(exact_counts[0]),
        exact_authors_24h=float(exact_counts[1]),
    )
    return out
