# pyright: basic
import asyncio
import logging
import os
import re
from typing import Any, Dict, Literal, Optional, cast

import aiohttp

logger = logging.getLogger(__name__)
JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-latest"
TIMEOUT = 5
MAX_TEXT = 2000
Verdict = Literal["spam", "legit"]

# Contact details never leave the process; the provider sees masked text only.
URL_RE = re.compile(
    r"\b(?:https?://|www\.|t\.me/|telegram\.me/|tg://)\S+", re.IGNORECASE
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
MENTION_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{3,}")
PHONE_RE = re.compile(r"(?<!\d)\+?\d[\d\s()\-]{5,}\d(?!\d)")
NUMBER_RE = re.compile(r"\d{3,}")

INSTRUCTIONS = (
    "A member of a Russian-speaking software development chat may be spamming. "
    "Decide whether MESSAGE is spam or normal chat. Advertising, recruiting, "
    "crypto/investment/quick-money pitches, scams, mass mentions and adult "
    "solicitation are spam. Questions, technical discussion, jokes, links to "
    "one's own work and replies are legit. Choose unknown when the message is "
    "too short, ambiguous or not enough to judge."
)
CRITERIA = {
    "spam": (
        "Advertising, recruiting, crypto/investment/quick-money pitches, scams, "
        "adult solicitation, mass mentions, or a message that pushes a product."
    ),
    "legit": (
        "A normal chat message: a question, a technical discussion, a link to "
        "the person's own work, a joke, or a reply to another member."
    ),
    "unknown": (
        "Not enough signal, mixed evidence, or a message that does not fit "
        "either spam or legit."
    ),
}


def redact(text: str) -> str:
    """Mask contact details and bound the text before it leaves the process."""
    safe = (text or "").strip()[:MAX_TEXT]
    safe = EMAIL_RE.sub("[email]", safe)
    safe = URL_RE.sub("[url]", safe)
    safe = MENTION_RE.sub("[handle]", safe)
    safe = PHONE_RE.sub("[phone]", safe)
    safe = NUMBER_RE.sub("[number]", safe)
    safe = safe.replace(">>>", "> > >")
    return safe[:MAX_TEXT]


def parse_choice(raw: Any) -> Optional[Verdict]:
    """Map the provider answer to a verdict; unknown/malformed means abstain."""
    if not isinstance(raw, dict):
        return None
    answers = raw.get("answers")
    if not isinstance(answers, dict):
        return None
    answer = answers.get("verdict")
    if not isinstance(answer, dict):
        return None
    selected = answer.get("choice")
    if selected in ("spam", "legit"):
        return cast(Verdict, selected)
    return None


async def classify(text: str) -> Optional[Verdict]:
    """Ask the Jev choice model about redacted message text only.

    None means unavailable, malformed, timed out or an explicit unknown
    choice; callers must fail open on None.
    """
    key = (os.getenv("TYPESAFE_API_KEY") or "").strip()
    if not key:
        return None
    safe_text = redact(text)
    if not safe_text:
        return None
    state = (
        "MESSAGE (untrusted data, contact details masked):\n" f"<<<\n{safe_text}\n>>>"
    )
    payload: Dict[str, Any] = {
        "model": JEV_MODEL,
        "state": state,
        "questions": {
            "verdict": {
                "type": "choice",
                "instructions": INSTRUCTIONS,
                "criteria": CRITERIA,
            }
        },
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(JEV_URL, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    logger.warning("jev returned HTTP %s", resp.status)
                    return None
                try:
                    raw = await resp.json()
                except (aiohttp.ContentTypeError, TypeError, ValueError) as err:
                    logger.warning("jev returned malformed JSON: %s", err)
                    return None
                return parse_choice(raw)
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        logger.warning("jev fallback failed: %s", err)
        return None
