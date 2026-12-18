"""Vote to ban: the chat votes in a poll, Nyan bans the target when it passes."""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import InputFile, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, PollAnswerHandler

from config import get_voteban_duration, get_voteban_votes
from db.sqlite import db
from handlers import ChatCommandHandler
from mode import cleanup_queue_update
from typing_utils import App, get_job_queue
from utils.time import get_duration

logger = logging.getLogger(__name__)

POLL_SECONDS = 300
MIN_BAN_TIME = timedelta(minutes=1)
MAX_BAN_TIME = timedelta(days=365)
BAN_OPTION_ID = 0
CLEANUP_SECONDS = 120
VOICE_PATH = Path(__file__).resolve().parents[2] / "audio" / "voteban.ogg"


@dataclass
class Vote:
    chat_id: int
    message_id: int
    target_id: int
    target_name: str
    duration: timedelta
    required: int
    voters: set[int] = field(default_factory=set[int])


_votes: dict[str, Vote] = {}


def add_voteban(app: App, handlers_group: int) -> None:
    logger.info("registering voteban handlers")
    app.add_handler(ChatCommandHandler("voteban", voteban), group=handlers_group)
    app.add_handler(PollAnswerHandler(vote_answer), group=handlers_group)


def format_duration(duration: timedelta) -> str:
    seconds = int(duration.total_seconds())
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts: list[str] = []
    for value, suffix in (
        (days, "д"),
        (hours, "ч"),
        (minutes, "мин"),
        (seconds, "сек"),
    ):
        if value:
            parts.append(f"{value}{suffix}")
    return " ".join(parts) or "0сек"


def parse_ban_duration(raw_args: list[str]) -> timedelta:
    duration = get_duration(" ".join(raw_args).strip() or get_voteban_duration())
    if duration <= timedelta(0):
        duration = get_duration(get_voteban_duration())
    return min(max(duration, MIN_BAN_TIME), MAX_BAN_TIME)


async def _send_vote_meme(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    if not VOICE_PATH.exists():
        logger.warning("voteban voice asset is missing: %s", VOICE_PATH)
        return False
    try:
        await context.bot.send_voice(chat_id, voice=InputFile(str(VOICE_PATH)))
        return True
    except TelegramError as err:
        logger.warning("can't send voteban voice: %s", err)
        return False


async def voteban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    chat = update.effective_chat
    if message is None or chat is None:
        return

    reply = message.reply_to_message
    target = reply.from_user if reply is not None else None
    if target is None:
        result = await message.reply_text(
            "😿 Ответь на сообщение того, кого предлагаешь забанить: "
            "/voteban [время]"
        )
        cleanup_queue_update(get_job_queue(context), message, result, CLEANUP_SECONDS)
        return

    if target.is_bot:
        await message.reply_text("😾 Ботов не баним, они и так в аду.")
        return

    for vote in _votes.values():
        if vote.chat_id == chat.id and vote.target_id == target.id:
            await message.reply_text("😼 За этого уже голосуют. Не суетись.")
            return

    duration = parse_ban_duration(context.args or [])
    initiator = update.effective_user

    if not db.has_voteban_target(target.id):
        sent = await _send_vote_meme(context, chat.id)
        if sent:
            db.add_voteban_target(
                target.id,
                initiator.id if initiator is not None else 0,
            )

    try:
        poll_message = await context.bot.send_poll(
            chat.id,
            f"🔨 Забанить {target.full_name} на {format_duration(duration)}?",
            ["🔨 Забанить", "😇 Пощадить"],
            is_anonymous=False,
            allows_multiple_answers=False,
            open_period=POLL_SECONDS,
        )
    except TelegramError as err:
        await message.reply_text(f"😿 не вышло, потому что: \n\n{err}")
        return

    poll = poll_message.poll
    if poll is None:
        return

    vote = Vote(
        chat_id=chat.id,
        message_id=poll_message.message_id,
        target_id=target.id,
        target_name=target.full_name,
        duration=duration,
        required=get_voteban_votes(),
    )
    _votes[poll.id] = vote

    queue = get_job_queue(context)
    if queue is not None:
        queue.run_once(
            _expire_vote,
            POLL_SECONDS,
            data=poll.id,
            name=f"voteban:{poll.id}",
            job_kwargs={"misfire_grace_time": None},
        )


async def vote_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    answer = update.poll_answer
    if answer is None:
        return

    vote = _votes.get(answer.poll_id)
    if vote is None:
        return

    voter = answer.user
    if voter is None or voter.id == vote.target_id:
        return

    if BAN_OPTION_ID in answer.option_ids:
        vote.voters.add(voter.id)
    else:
        vote.voters.discard(voter.id)

    if len(vote.voters) < vote.required:
        return

    del _votes[answer.poll_id]
    await _finish_vote(context, vote)


async def _finish_vote(context: ContextTypes.DEFAULT_TYPE, vote: Vote) -> None:
    try:
        await context.bot.stop_poll(vote.chat_id, vote.message_id)
    except TelegramError as err:
        logger.warning("can't stop voteban poll: %s", err)

    until = datetime.now(timezone.utc) + vote.duration
    try:
        await context.bot.ban_chat_member(
            vote.chat_id, vote.target_id, until_date=until
        )
    except TelegramError as err:
        await context.bot.send_message(
            vote.chat_id, f"😿 не вышло, потому что: \n\n{err}"
        )
        return

    await context.bot.send_message(
        vote.chat_id,
        f"🔨 {vote.target_name} забанен на {format_duration(vote.duration)}. "
        f"Голосов: {len(vote.voters)}/{vote.required}",
    )


async def _expire_vote(context: ContextTypes.DEFAULT_TYPE) -> None:
    poll_id = context.job.data if context.job is not None else None
    if not isinstance(poll_id, str):
        return

    vote = _votes.pop(poll_id, None)
    if vote is None:
        return

    await context.bot.send_message(
        vote.chat_id,
        f"😇 {vote.target_name} выжил: "
        f"{len(vote.voters)}/{vote.required} голосов за бан.",
    )
