import logging
from datetime import datetime, timezone
from typing import Any

from telegram import Update
from telegram.ext import Application, ContextTypes

from handlers import ChatCommandHandler

logger = logging.getLogger(__name__)

AOC_LEADERBOARD_ID = 458538


def get_aoc_leaderboard_link(now: datetime | None = None) -> str:
    current = now or datetime.now(timezone.utc)
    year = current.year if current.month >= 12 else current.year - 1
    return (
        f"https://adventofcode.com/{year}/leaderboard/private/view/"
        f"{AOC_LEADERBOARD_ID}"
    )


App = Application[Any, Any, Any, Any, Any, Any]


def add_tree(app: App, handlers_group: int):
    logger.info("registering tree handlers")
    app.add_handler(ChatCommandHandler("tree", tree), group=handlers_group)


async def tree(update: Update, context: ContextTypes.DEFAULT_TYPE):
    leaderboard_link = get_aoc_leaderboard_link()
    text = (
        f"🎄🎄🎄 Присоединяйся к ежегодному решению елки! 🎄🎄🎄 \n"
        f"👉👉👉 https://adventofcode.com/ 👈👈👈 \n"
        f"😼😼😼 VLDC leaderboard: {leaderboard_link} \n"
        f"Join Code: `458538-e2a0698b`"
    )

    if update.effective_chat is None:
        return
    await context.bot.send_message(update.effective_chat.id, text)
