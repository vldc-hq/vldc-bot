import os
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from telegram import ChatPermissions
from telegram.error import TelegramError

os.environ.setdefault("TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from skills import aoc_mode, tree  # noqa: E402  # pylint: disable=wrong-import-position


class AocScheduleAndTimeTest(TestCase):
    def test_tree_leaderboard_link_updates_in_runtime(self):
        self.assertEqual(
            tree.get_aoc_leaderboard_link(
                datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc)
            ),
            "https://adventofcode.com/2025/leaderboard/private/view/458538",
        )
        self.assertEqual(
            tree.get_aoc_leaderboard_link(
                datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
            ),
            "https://adventofcode.com/2026/leaderboard/private/view/458538",
        )

    def test_runtime_endpoint_and_start_time(self):
        self.assertEqual(
            aoc_mode.get_aoc_endpoint(2025),
            "https://adventofcode.com/2025/leaderboard/private/view/458538.json",
        )
        self.assertEqual(
            aoc_mode.get_aoc_endpoint(2027),
            "https://adventofcode.com/2027/leaderboard/private/view/458538.json",
        )
        self.assertEqual(
            aoc_mode.get_aoc_start_time(2026),
            datetime(2026, 12, 1, 5, 0, 0, tzinfo=timezone.utc),
        )

    def test_is_aoc_period_boundaries(self):
        self.assertFalse(
            aoc_mode.is_aoc_period(datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
        )
        self.assertFalse(
            aoc_mode.is_aoc_period(
                datetime(2026, 12, 1, 4, 59, 59, tzinfo=timezone.utc)
            )
        )
        self.assertTrue(
            aoc_mode.is_aoc_period(datetime(2026, 12, 1, 5, 0, 0, tzinfo=timezone.utc))
        )
        self.assertTrue(
            aoc_mode.is_aoc_period(
                datetime(2026, 12, 25, 23, 59, 59, tzinfo=timezone.utc)
            )
        )
        self.assertTrue(
            aoc_mode.is_aoc_period(
                datetime(2026, 12, 26, 4, 59, 59, tzinfo=timezone.utc)
            )
        )
        self.assertFalse(
            aoc_mode.is_aoc_period(datetime(2026, 12, 26, 5, 0, 0, tzinfo=timezone.utc))
        )

    def test_mode_defaults_on_and_registers_job_without_duplicates(self):
        self.assertTrue(aoc_mode.mode.default)

        queue = MagicMock()
        queue.get_jobs_by_name.return_value = []
        app = cast(
            Any,
            SimpleNamespace(
                job_queue=queue,
                handlers={},
                add_handler=MagicMock(),
                remove_handler=MagicMock(),
            ),
        )

        aoc_mode.add_aoc_mode(app, 1)

        queue.run_repeating.assert_called_once_with(
            aoc_mode.update_aoc_data,
            aoc_mode.AOC_UPDATE_INTERVAL,
            first=0,
            name=aoc_mode.JOB_AOC_UPDATE,
        )

        # Calling start again when job already exists should not schedule a duplicate
        queue.get_jobs_by_name.return_value = [MagicMock()]
        aoc_mode.start_aoc_handlers(queue)
        self.assertEqual(queue.run_repeating.call_count, 1)


class AocUpdateJobTest(IsolatedAsyncioTestCase):
    def setUp(self):
        aoc_mode._last_stale_cookie_alert_at = None  # pylint: disable=protected-access  # pyright: ignore[reportPrivateUsage]

    async def test_noop_outside_aoc_period(self):
        bot = AsyncMock()
        context = cast(Any, SimpleNamespace(bot=bot))

        with (
            patch(
                "skills.aoc_mode._now_utc",
                return_value=datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc),
            ),
            patch("skills.aoc_mode.requests.get") as mock_get,
        ):
            await aoc_mode.update_aoc_data(context)

        mock_get.assert_not_called()
        bot.send_message.assert_not_awaited()

    async def test_uses_runtime_year_endpoint_and_announces_day1_even_with_prev_year_cache(
        self,
    ):
        bot = AsyncMock()
        context = cast(Any, SimpleNamespace(bot=bot))
        now = datetime(2026, 12, 1, 5, 10, 0, tzinfo=timezone.utc)
        ts1 = int(datetime(2026, 12, 1, 5, 3, 0, tzinfo=timezone.utc).timestamp())
        ts2 = int(datetime(2026, 12, 1, 5, 8, 0, tzinfo=timezone.utc).timestamp())

        prev_year_cache = {
            "event": "2025",
            "members": {
                "1": {
                    "name": "OldWinner",
                    "stars": 50,
                    "completion_day_level": {
                        "1": {
                            "1": {"get_star_ts": 1733030000},
                            "2": {"get_star_ts": 1733030500},
                        }
                    },
                }
            },
        }
        new_year_data = {
            "event": "2026",
            "members": {
                "2": {
                    "name": "Alice",
                    "stars": 2,
                    "completion_day_level": {
                        "1": {"1": {"get_star_ts": ts1}, "2": {"get_star_ts": ts2}}
                    },
                }
            },
        }

        response = MagicMock()
        response.status_code = HTTPStatus.OK
        response.json.return_value = new_year_data

        with (
            patch("skills.aoc_mode._now_utc", return_value=now),
            patch("skills.aoc_mode.get_aoc_session", return_value="valid-cookie"),
            patch("skills.aoc_mode.get_group_chat_id", return_value="-100123"),
            patch("skills.aoc_mode.requests.get", return_value=response) as mock_get,
            patch("skills.aoc_mode.db") as mock_db,
        ):
            mock_db.get_aoc_data.return_value = prev_year_cache
            await aoc_mode.update_aoc_data(context)

        mock_get.assert_called_once_with(
            "https://adventofcode.com/2026/leaderboard/private/view/458538.json",
            cookies={"session": "valid-cookie"},
            allow_redirects=False,
            timeout=3,
        )
        bot.send_message.assert_awaited_once()
        sent_chat_id, sent_text = bot.send_message.await_args.args
        self.assertEqual(sent_chat_id, "-100123")
        self.assertIn("@Alice", sent_text)
        self.assertIn("Day 1", sent_text)
        self.assertIn("0:08:00", sent_text)
        bot.restrict_chat_member.assert_not_awaited()

    async def test_stale_cookie_alerts_chat_with_cooldown_and_resets_on_recovery(self):
        bot = AsyncMock()
        context = cast(Any, SimpleNamespace(bot=bot))
        t0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=15)
        t2 = t0 + timedelta(hours=24)
        t3 = t2 + timedelta(minutes=15)
        t4 = t3 + timedelta(minutes=15)

        redirect_resp = MagicMock()
        redirect_resp.status_code = HTTPStatus.FOUND
        redirect_resp.text = ""

        ok_resp = MagicMock()
        ok_resp.status_code = HTTPStatus.OK
        ok_resp.json.return_value = {"event": "2026", "members": {}}

        with (
            patch("skills.aoc_mode.get_aoc_session", return_value="stale-cookie"),
            patch("skills.aoc_mode.get_group_chat_id", return_value="-100123"),
            patch("skills.aoc_mode.db") as mock_db,
        ):
            mock_db.get_aoc_data.return_value = {"event": "2026", "members": {}}

            # First stale detection -> alerts immediately
            with (
                patch("skills.aoc_mode._now_utc", return_value=t0),
                patch("skills.aoc_mode.requests.get", return_value=redirect_resp),
            ):
                await aoc_mode.update_aoc_data(context)
            self.assertEqual(bot.send_message.await_count, 1)
            self.assertEqual(
                bot.send_message.await_args.args,
                ("-100123", aoc_mode.STALE_COOKIE_ALERT_MESSAGE),
            )

            # 15 minutes later -> suppressed by cooldown
            with (
                patch("skills.aoc_mode._now_utc", return_value=t1),
                patch("skills.aoc_mode.requests.get", return_value=redirect_resp),
            ):
                await aoc_mode.update_aoc_data(context)
            self.assertEqual(bot.send_message.await_count, 1)

            # 24 hours later -> alerts again
            with (
                patch("skills.aoc_mode._now_utc", return_value=t2),
                patch("skills.aoc_mode.requests.get", return_value=redirect_resp),
            ):
                await aoc_mode.update_aoc_data(context)
            self.assertEqual(bot.send_message.await_count, 2)

            # Recovery (200 OK) -> resets cooldown
            with (
                patch("skills.aoc_mode._now_utc", return_value=t3),
                patch("skills.aoc_mode.requests.get", return_value=ok_resp),
            ):
                await aoc_mode.update_aoc_data(context)
            self.assertEqual(bot.send_message.await_count, 2)

            # Goes stale again right after recovery -> alerts immediately
            with (
                patch("skills.aoc_mode._now_utc", return_value=t4),
                patch("skills.aoc_mode.requests.get", return_value=redirect_resp),
            ):
                await aoc_mode.update_aoc_data(context)
            self.assertEqual(bot.send_message.await_count, 3)

    async def test_transient_errors_do_not_trigger_stale_cookie_alert(self):
        bot = AsyncMock()
        context = cast(Any, SimpleNamespace(bot=bot))
        now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)

        server_err_resp = MagicMock()
        server_err_resp.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
        server_err_resp.text = "Internal Server Error"

        with (
            patch("skills.aoc_mode._now_utc", return_value=now),
            patch("skills.aoc_mode.get_aoc_session", return_value="cookie"),
            patch("skills.aoc_mode.get_group_chat_id", return_value="-100123"),
        ):
            with patch("skills.aoc_mode.requests.get", return_value=server_err_resp):
                await aoc_mode.update_aoc_data(context)
            with patch(
                "skills.aoc_mode.requests.get",
                side_effect=requests.Timeout("timed out"),
            ):
                await aoc_mode.update_aoc_data(context)

        bot.send_message.assert_not_awaited()


def _day_member(name: str, stars: int, day: int, ts1: datetime, ts2: datetime):
    return {
        "name": name,
        "stars": stars,
        "completion_day_level": {
            str(day): {
                "1": {"get_star_ts": int(ts1.timestamp())},
                "2": {"get_star_ts": int(ts2.timestamp())},
            }
        },
    }


class AocAiCheaterTest(IsolatedAsyncioTestCase):
    now = datetime(2026, 12, 3, 9, 40, 0, tzinfo=timezone.utc)
    day_start = datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone.utc)

    async def _process(self, data: dict[str, Any], bot: AsyncMock) -> None:
        with (
            patch("skills.aoc_mode.get_group_chat_id", return_value="-100123"),
            patch("skills.aoc_mode.db") as mock_db,
        ):
            mock_db.get_aoc_data.return_value = {"event": "2026", "members": {}}
            await aoc_mode.process_aoc_update(data, bot, now=self.now)

    async def test_ai_cheater_first_solver_is_shamed_and_muted_for_a_day(self):
        bot = AsyncMock()
        data = {
            "event": "2026",
            "members": {
                "7": _day_member(
                    "Amadest",
                    6,
                    3,
                    self.day_start + timedelta(hours=4),
                    self.day_start + timedelta(hours=4, minutes=36, seconds=18),
                ),
                "8": _day_member(
                    "Alice",
                    6,
                    3,
                    self.day_start + timedelta(hours=4, minutes=10),
                    self.day_start + timedelta(hours=4, minutes=37),
                ),
            },
        }

        await self._process(data, bot)

        bot.send_message.assert_awaited_once_with(
            "-100123",
            "Fuuuuuu!!! 🦀🦀🦀🦀 We don't respect AI cheaters here!!!! @Amadest",
        )
        bot.restrict_chat_member.assert_awaited_once_with(
            "-100123",
            209108399,
            ChatPermissions.no_permissions(),
            until_date=self.now + timedelta(days=1),
        )

    async def test_ai_cheater_not_first_means_regular_praise_and_no_mute(self):
        bot = AsyncMock()
        data = {
            "event": "2026",
            "members": {
                "7": _day_member(
                    "Amadest",
                    6,
                    3,
                    self.day_start + timedelta(hours=4),
                    self.day_start + timedelta(hours=4, minutes=36),
                ),
                "8": _day_member(
                    "Alice",
                    6,
                    3,
                    self.day_start + timedelta(hours=1),
                    self.day_start + timedelta(hours=2),
                ),
            },
        }

        await self._process(data, bot)

        bot.send_message.assert_awaited_once()
        _, sent_text = bot.send_message.await_args.args
        self.assertIn("@Alice", sent_text)
        self.assertIn("Gut Gemacht", sent_text)
        bot.restrict_chat_member.assert_not_awaited()

    async def test_ai_cheater_mute_failure_does_not_break_update(self):
        bot = AsyncMock()
        bot.restrict_chat_member.side_effect = TelegramError("Not enough rights")
        data = {
            "event": "2026",
            "members": {
                "7": _day_member(
                    "amadest",
                    6,
                    3,
                    self.day_start + timedelta(hours=4),
                    self.day_start + timedelta(hours=4, minutes=36),
                ),
            },
        }

        with self.assertLogs("skills.aoc_mode", level="ERROR"):
            await self._process(data, bot)

        bot.send_message.assert_awaited_once()
        bot.restrict_chat_member.assert_awaited_once()
