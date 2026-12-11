import logging
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key
from http import HTTPStatus
from typing import Any

import requests
from telegram import Update, Bot, ChatPermissions
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import get_group_chat_id, get_aoc_session
from db.sqlite import db
from mode import Mode, ON
from typing_utils import App, JobQueueT

logger = logging.getLogger(__name__)


AOC_LEADERBOARD_ID = 458538
AOC_DAYS = 25
AOC_UPDATE_INTERVAL = timedelta(minutes=15)
AOC_STALE_COOKIE_ALERT_INTERVAL = timedelta(hours=24)
JOB_AOC_UPDATE = "aoc_update_job"
STALE_COOKIE_STATUS_CODES = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
    }
)
STALE_COOKIE_ALERT_MESSAGE = (
    "⚠️ Advent of Code session cookie is stale or invalid. "
    "Please update AOC_SESSION!"
)

# AoC leaderboard name (lowercase) -> Telegram user id.
# Being the first to solve a day earns shame and a mute instead of praise.
AI_CHEATERS: dict[str, int] = {
    "amadest": 209108399,
}
AI_CHEATER_MUTE_DURATION = timedelta(days=1)

_last_stale_cookie_alert_at: datetime | None = None


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_aoc_endpoint(year: int) -> str:
    return (
        f"https://adventofcode.com/{year}/leaderboard/private/view/"
        f"{AOC_LEADERBOARD_ID}.json"
    )


def get_aoc_start_time(year: int) -> datetime:
    return datetime(
        year=year,
        month=12,
        day=1,
        hour=5,
        minute=0,
        second=0,
        microsecond=0,
        tzinfo=timezone.utc,
    )


def is_aoc_period(dt: datetime) -> bool:
    dt_utc = _to_utc(dt)
    start_time = get_aoc_start_time(dt_utc.year)
    end_time = start_time + timedelta(days=AOC_DAYS)
    return start_time <= dt_utc < end_time


mode = Mode(
    mode_name="aoc_mode",
    default=ON,
    on_callback=lambda app: start_aoc_handlers(app.job_queue),
    off_callback=lambda app: stop_aoc_handlers(app.job_queue),
)


def start_aoc_handlers(queue: JobQueueT | None):
    logger.info("registering aoc handlers")
    if queue is None:
        return
    if queue.get_jobs_by_name(JOB_AOC_UPDATE):
        return
    queue.run_repeating(
        update_aoc_data,
        AOC_UPDATE_INTERVAL,
        first=0,
        name=JOB_AOC_UPDATE,
    )


def stop_aoc_handlers(queue: JobQueueT | None):
    if queue is None:
        return
    jobs = queue.get_jobs_by_name(JOB_AOC_UPDATE)
    for job in jobs:
        job.schedule_removal()


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None:
        return
    await context.bot.send_message(chat_id=update.effective_chat.id, text="test")


@mode.add
def add_aoc_mode(app: App, handlers_group: int):
    start_aoc_handlers(app.job_queue)


def aoc_day_from_datetime(dt: datetime) -> float:
    dt_utc = _to_utc(dt)
    return (dt_utc - get_aoc_start_time(dt_utc.year)) / timedelta(days=1)


def aoc_time_since_day_start(dt: datetime) -> timedelta:
    dt_utc = _to_utc(dt)
    start_time = get_aoc_start_time(dt_utc.year)
    return dt_utc - (
        start_time + int(aoc_day_from_datetime(dt_utc)) * timedelta(days=1)
    )


def cmp(_x: tuple[Any, Any], _y: tuple[Any, Any]) -> int:
    x = _x[1]
    y = _y[1]

    def inner_cmp(x: Any, y: Any) -> int:
        if x < y:
            return -1
        if y < x:
            return 1
        return 0

    if len(x) == len(y) == 2:
        return inner_cmp(x[1], y[1])
    if len(x) >= 1 and len(y) >= 1:
        return inner_cmp(x[0], y[0])
    return 0


def calculate_solved_by(
    members: dict[str, Any], current_day: int
) -> dict[str, list[datetime]]:
    new_day_solved_by: dict[str, list[datetime]] = {}

    for memberId, member in members.items():
        if str(current_day) not in member["completion_day_level"]:
            continue
        tasks = member["completion_day_level"][str(current_day)]
        solved = []
        task = None

        if len(tasks) == 1:
            task = tasks["1"]
            solved = [datetime.fromtimestamp(task["get_star_ts"], tz=timezone.utc)]
        elif len(tasks) == 2:
            task1, task = tasks["1"], tasks["2"]
            solved = [
                datetime.fromtimestamp(task1["get_star_ts"], tz=timezone.utc),
                datetime.fromtimestamp(task["get_star_ts"], tz=timezone.utc),
            ]

        if task is None:
            continue

        new_day_solved_by[memberId] = solved
    return dict(sorted(new_day_solved_by.items(), key=cmp_to_key(cmp)))


async def process_aoc_update(
    data: dict[str, Any], bot: Bot, now: datetime | None = None
) -> None:
    cached_data: dict[str, Any] = db.get_aoc_data() or {"members": {}}
    if data.get("event") and cached_data.get("event") != data.get("event"):
        cached_data = {"members": {}}

    # It is okay for a first mode run, just store this one
    db.update_aoc_data(data)

    now = now or _now_utc()
    current_day = int(aoc_day_from_datetime(now)) + 1
    logger.info("Current AOC day is %d", current_day)

    day_solved_by = calculate_solved_by(cached_data.get("members", {}), current_day)
    updated_day_solved_by = calculate_solved_by(data.get("members", {}), current_day)

    solved_both = any(len(tasks) == 2 for tasks in day_solved_by.values())

    logger.info(day_solved_by)
    logger.info(updated_day_solved_by)

    if len(updated_day_solved_by) > 0 and solved_both is False:
        # someone has done both current day task
        # find out who was first from sorted array
        first_one = None

        for memberId, tasks in updated_day_solved_by.items():
            if len(tasks) == 2:
                first_one = (memberId, tasks)
                break

        logger.info(first_one)
        if first_one is not None:
            member = data["members"][first_one[0]]
            cheater_tg_id = AI_CHEATERS.get(str(member.get("name") or "").lower())
            message = _first_solver_message(
                member, current_day, first_one[1], cheater_tg_id is not None
            )

            group_chat_id = get_group_chat_id()
            if group_chat_id:
                await bot.send_message(group_chat_id, message)
                if cheater_tg_id is not None:
                    await _mute_ai_cheater(bot, group_chat_id, cheater_tg_id, now)
            else:
                logger.warning("CHAT_ID is empty; skipping AOC notification")


def _first_solver_message(
    member: dict[str, Any],
    current_day: int,
    solved_at: list[datetime],
    is_ai_cheater: bool,
) -> str:
    if is_ai_cheater:
        return (
            "Fuuuuuu!!! 🦀🦀🦀🦀 We don't respect AI cheaters here!!!!"
            f" @{member['name']}"
        )
    max_delta = max(aoc_time_since_day_start(ts) for ts in solved_at)
    return (
        f"Wow! @{member['name']} just solves Day {current_day}"
        f" problem in {str(max_delta)}, gaining {member['stars']} ⭐️!"
        " Gut Gemacht! 🔥🔥🔥"
    )


async def _mute_ai_cheater(bot: Bot, chat_id: str, user_id: int, now: datetime) -> None:
    until = now + AI_CHEATER_MUTE_DURATION
    try:
        await bot.restrict_chat_member(
            chat_id, user_id, ChatPermissions.no_permissions(), until_date=until
        )
        logger.info("AI cheater %d muted until %s", user_id, until)
    except TelegramError as err:
        logger.error("can't mute AI cheater %d: %s", user_id, err)


async def _notify_stale_cookie(bot: Bot, now: datetime) -> None:
    global _last_stale_cookie_alert_at
    if (
        _last_stale_cookie_alert_at is not None
        and now - _last_stale_cookie_alert_at < AOC_STALE_COOKIE_ALERT_INTERVAL
    ):
        return

    group_chat_id = get_group_chat_id()
    if group_chat_id:
        await bot.send_message(group_chat_id, STALE_COOKIE_ALERT_MESSAGE)
        _last_stale_cookie_alert_at = now
    else:
        logger.warning("CHAT_ID is empty; skipping AOC stale cookie alert")


async def update_aoc_data(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_stale_cookie_alert_at
    now = _now_utc()
    if not is_aoc_period(now):
        return

    bot = context.bot
    aoc_session = get_aoc_session()

    if not aoc_session:
        logger.error("AOC session was not set in environment")
        return

    endpoint = get_aoc_endpoint(now.year)
    try:
        response = requests.get(
            endpoint,
            cookies={"session": aoc_session},
            allow_redirects=False,
            timeout=3,
        )
    except requests.RequestException as err:
        logger.error("AOC request failed: %s", err)
        return

    if response.status_code in STALE_COOKIE_STATUS_CODES:
        logger.error(
            "AOC session cookie appears stale (%d) for %s",
            response.status_code,
            endpoint,
        )
        await _notify_stale_cookie(bot, now)
        return

    if response.status_code != HTTPStatus.OK:
        logger.error("AOC response error %d %s", response.status_code, response.text)
        return

    try:
        data: dict[str, Any] = response.json()
    except ValueError as err:
        logger.error("AOC response is not valid JSON (possible stale cookie): %s", err)
        await _notify_stale_cookie(bot, now)
        return

    _last_stale_cookie_alert_at = None
    logger.info(data)

    await process_aoc_update(data, bot, now=now)
