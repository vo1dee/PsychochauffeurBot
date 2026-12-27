"""Tests for DB index migrations, consolidated SQL queries, and single-query range recap."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.schema import ChatBehaviorConfig, GPTConfig
from modules import privacy, recap
from modules.chat_analysis import (
    RECAP_DAY_START_HOUR,
    get_messages_for_recap,
    get_messages_for_recap_range,
    get_user_chat_stats,
    get_user_chat_stats_with_fallback,
)
from modules.const import KYIV_TZ
from modules.database import CREATE_TABLES_SQL, DatabaseConnectionManager
from modules.recap_moments import Engagement
from modules.report_command import fetch_report_data, format_report
from modules.stats_command import fetch_stats_data, format_stats, mystats_command


def _make_pool(conn: Any) -> MagicMock:
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=cm)
    return pool


class TestDatabaseIndexesAndConnectionManager:
    def test_create_tables_sql_adds_composite_index_and_drops_unused_gin(self) -> None:
        assert "CREATE EXTENSION IF NOT EXISTS btree_gin;" in CREATE_TABLES_SQL
        assert "idx_messages_chat_text_trgm" in CREATE_TABLES_SQL
        assert "ON messages USING GIN(chat_id, text gin_trgm_ops)" in CREATE_TABLES_SQL
        assert "DROP INDEX IF EXISTS idx_messages_text_gin;" in CREATE_TABLES_SQL
        assert (
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_user_ts ON messages(chat_id, user_id, timestamp DESC);"
            in CREATE_TABLES_SQL
        )
        assert "DROP INDEX IF EXISTS idx_messages_text_search;" in CREATE_TABLES_SQL

    @pytest.mark.asyncio
    async def test_background_d1_mirror_is_non_blocking_and_flushes(self) -> None:
        import asyncio

        from modules import database

        started = asyncio.Event()
        release = asyncio.Event()
        finished = False

        async def slow_action() -> None:
            nonlocal finished
            started.set()
            await release.wait()
            finished = True

        with patch.object(database, "get_d1_api_client", new=AsyncMock(return_value=MagicMock())):
            task = database._schedule_d1_mirror("save_message", slow_action)
            assert task is not None
            await started.wait()
            assert finished is False
            release.set()
            await database.flush_d1_mirrors()
            assert finished is True
            assert task not in database._d1_mirror_tasks

    @pytest.mark.asyncio
    async def test_get_connection_uses_get_pool_directly_without_inline_health_check(self) -> None:
        manager = DatabaseConnectionManager()
        fake_conn = AsyncMock()
        fake_pool = _make_pool(fake_conn)
        manager._pool = fake_pool

        with patch.object(manager, "health_check", new=AsyncMock()) as mock_health:
            async with manager.get_connection() as conn:
                assert conn is fake_conn

        mock_health.assert_not_called()
        assert manager._connection_stats["active_connections"] == 0


class TestConsolidatedUserStats:
    @pytest.mark.asyncio
    async def test_get_user_chat_stats_runs_exactly_3_queries(self) -> None:
        first_ts = datetime(2025, 1, 1, 9, 0, tzinfo=KYIV_TZ)
        last_ts = datetime(2025, 6, 1, 18, 30, tzinfo=KYIV_TZ)

        conn = AsyncMock()
        conn.fetchrow.return_value = {
            "total_messages": 240,
            "messages_last_week": 19,
            "first_message": first_ts,
            "last_message": last_ts,
        }
        conn.fetch.return_value = [
            {"base_command": "stats", "count": 7},
            {"base_command": "weather", "count": 2},
        ]
        conn.fetchval.return_value = 21

        with patch("modules.chat_analysis.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            result = await get_user_chat_stats(chat_id=-1001, user_id=42)

        assert conn.fetchrow.await_count == 1
        assert conn.fetch.await_count == 1
        assert conn.fetchval.await_count == 1
        total_queries = conn.fetchrow.await_count + conn.fetch.await_count + conn.fetchval.await_count
        assert total_queries == 3

        assert result == {
            "total_messages": 240,
            "messages_last_week": 19,
            "command_stats": [("stats", 7), ("weather", 2)],
            "most_active_hour": 21,
            "first_message": first_ts,
            "last_message": last_ts,
        }

        summary_sql = conn.fetchrow.await_args.args[0]
        assert "FILTER (WHERE timestamp >= $3)" in summary_sql
        assert "MIN(timestamp)" in summary_sql
        assert "MAX(timestamp)" in summary_sql
        assert conn.fetchrow.await_args.args[1] == -1001
        assert conn.fetchrow.await_args.args[2] == [42]

    @pytest.mark.asyncio
    async def test_get_user_chat_stats_with_fallback_runs_4_queries_and_deduplicates(self) -> None:
        conn = AsyncMock()
        conn.fetch.side_effect = [
            [{"user_id": 42}, {"user_id": 99}],
            [{"base_command": "help", "count": 4}],
        ]
        conn.fetchrow.return_value = {
            "total_messages": 310,
            "messages_last_week": 12,
            "first_message": None,
            "last_message": None,
        }
        conn.fetchval.return_value = 15

        with patch("modules.chat_analysis.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            result = await get_user_chat_stats_with_fallback(chat_id=-1001, user_id=42, username="alice")

        total_queries = conn.fetchrow.await_count + conn.fetch.await_count + conn.fetchval.await_count
        assert total_queries == 4
        assert conn.fetchrow.await_args.args[2] == [42, 99]
        assert result["total_messages"] == 310
        assert result["messages_last_week"] == 12
        assert result["command_stats"] == [("help", 4)]
        assert result["most_active_hour"] == 15


class TestRecapRangeQuery:
    @pytest.fixture(autouse=True)
    def _reset_privacy(self) -> Any:
        privacy._reset_for_tests()
        yield
        privacy._reset_for_tests()

    @pytest.mark.asyncio
    async def test_get_messages_for_recap_range_fetches_multi_day_in_single_query(self) -> None:
        start_d = date(2026, 10, 28)
        end_d = date(2026, 10, 30)
        privacy._apply(privacy.SCOPE_USER, 2, True)

        conn = AsyncMock()
        conn.fetch.return_value = [
            {
                "timestamp": datetime(2026, 10, 28, 10, 0),
                "message_id": 101,
                "user_id": 2,
                "username": "secret_user",
                "first_name": "Secret",
                "text": "hello day 1",
            },
            {
                "timestamp": datetime(2026, 10, 30, 12, 0),
                "message_id": 205,
                "user_id": 1,
                "username": "bob",
                "first_name": "Bob",
                "text": "ping @secret_user",
            },
        ]

        with patch("modules.chat_analysis.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            rows = await get_messages_for_recap_range(-100, start_d, end_d)

        conn.fetch.assert_awaited_once()
        _, q_chat_id, q_start, q_end = conn.fetch.await_args.args
        expected_start = (
            datetime.combine(start_d, time(hour=RECAP_DAY_START_HOUR), tzinfo=KYIV_TZ)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        expected_end = (
            datetime.combine(end_d + timedelta(days=1), time(hour=RECAP_DAY_START_HOUR), tzinfo=KYIV_TZ)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        assert q_chat_id == -100
        assert q_start == expected_start
        assert q_end == expected_end

        assert len(rows) == 2
        assert rows[0][1] == 101
        assert rows[0][2] is None
        assert rows[0][3] == privacy.ANON_LABEL
        assert rows[1][1] == 205
        assert rows[1][2] == "bob"
        assert "@secret_user" not in rows[1][4]
        assert privacy.ANON_LABEL in rows[1][4]

    @pytest.mark.asyncio
    async def test_get_messages_for_recap_delegates_to_range(self) -> None:
        conn = AsyncMock()
        conn.fetch.return_value = []
        target = date(2026, 10, 30)

        with patch("modules.chat_analysis.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            rows = await get_messages_for_recap(-100, target)

        assert rows == []
        conn.fetch.assert_awaited_once()
        _, _, q_start, q_end = conn.fetch.await_args.args
        expected_start = (
            datetime.combine(target, time(hour=RECAP_DAY_START_HOUR), tzinfo=KYIV_TZ)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        expected_end = (
            datetime.combine(target + timedelta(days=1), time(hour=RECAP_DAY_START_HOUR), tzinfo=KYIV_TZ)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        assert q_start == expected_start
        assert q_end == expected_end

    @pytest.mark.asyncio
    async def test_generate_recap_multi_day_uses_single_range_call_and_typed_gpt_config(self) -> None:
        fetch_range = AsyncMock(
            return_value=[
                (datetime(2026, 10, 28, 12, 0), 1, "u", None, "msg 1"),
                (datetime(2026, 10, 30, 14, 0), 2, "u", None, "msg 2"),
            ]
        )
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value={"choices": [{"message": {"content": "Рекап"}}]})
        mock_cm = MagicMock()
        mock_cm.ensure_chat = AsyncMock()
        gpt_cfg = GPTConfig()
        mock_prompt = AsyncMock(return_value="sys prompt")

        with (
            patch.object(recap, "get_messages_for_recap_range", new=fetch_range),
            patch.object(recap, "get_messages_for_recap", new=AsyncMock()) as single_fetch,
            patch.object(recap, "get_engagement", new=AsyncMock(return_value=Engagement())) as engagement,
            patch.object(
                recap.Database,
                "get_chat_info",
                new=AsyncMock(return_value={"title": "Chat", "chat_type": "supergroup"}),
            ),
            patch.object(recap, "config_manager", new=MagicMock(return_value=mock_cm)),
            patch.object(recap, "get_config", new=AsyncMock(return_value=gpt_cfg)),
            patch.object(recap, "get_system_prompt", new=mock_prompt),
            patch.object(recap, "client", new=mock_client),
        ):
            result = await recap.generate_recap(-100, date(2026, 10, 30), min_messages=1, days=3)

        assert result is not None
        fetch_range.assert_awaited_once_with(-100, date(2026, 10, 28), date(2026, 10, 30))
        single_fetch.assert_not_awaited()
        engagement.assert_awaited_once_with(-100, date(2026, 10, 28), date(2026, 10, 30))
        mock_prompt.assert_awaited_once_with("recap", gpt_cfg)


class TestConsolidatedStatsAndReportQueries:
    @pytest.mark.asyncio
    async def test_fetch_stats_data_period_mode_runs_8_queries_and_formats(self) -> None:
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            # 1. Consolidated messages counts
            {
                "current_total": 120,
                "current_commands": 10,
                "prev_total": 100,
                "prev_commands": 8,
                "media_current": 15,
                "media_prev": 12,
                "stickers_current": 6,
                "stickers_prev": 4,
                "gifs_current": 3,
                "gifs_prev": 2,
                "text_msgs_current": 86,
                "text_msgs_prev": 74,
            },
            # 2. Consolidated bot_events counts
            {
                "url_mods_current": 5,
                "url_mods_prev": 3,
                "vid_downloads_current": 4,
                "vid_downloads_prev": 2,
                "reactions_current": 22,
                "reactions_prev": 18,
                "songs_current": 2,
                "songs_prev": 1,
            },
            # 8. Combined median response times
            {"current_median": 45.0, "prev_median": 60.0},
        ]
        conn.fetch.side_effect = [
            # 3. Active users + top users
            [
                {"user_id": 1, "username": "alice", "first_name": "Alice", "cnt": 80},
                {"user_id": 2, "username": "bob", "first_name": "Bob", "cnt": 40},
            ],
            # 6. Top commands
            [{"command_name": "stats", "cnt": 6}],
            # 7. Combined hourly + weekday GROUPING SETS
            [
                {"hour": 14, "dow": None, "cnt": 50},
                {"hour": 15, "dow": None, "cnt": 70},
                {"hour": None, "dow": 1, "cnt": 60},
                {"hour": None, "dow": 5, "cnt": 60},
            ],
        ]
        conn.fetchval.side_effect = [
            1,  # 4. new_users
            2,  # 5. inactive_users
        ]

        with patch("modules.stats_command.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            data = await fetch_stats_data(chat_id=-1001, days=7)

        total_queries = conn.fetchrow.await_count + conn.fetch.await_count + conn.fetchval.await_count
        assert total_queries == 8
        assert data["current_total"] == 120
        assert data["prev_total"] == 100
        assert data["media_current"] == 15
        assert data["url_mods_current"] == 5
        assert data["songs_prev"] == 1
        assert data["avg_response_seconds"] == 45.0
        assert data["prev_avg_response_seconds"] == 60.0
        assert len(data["active_users"]) == 2
        assert len(data["top_users"]) == 2
        assert data["hourly"] == [{"hour": 14, "cnt": 50}, {"hour": 15, "cnt": 70}]
        assert data["weekday"] == [{"dow": 1, "cnt": 60}, {"dow": 5, "cnt": 60}]

        rendered = format_stats(data)
        assert "Chat Statistics (Last 7 Days)" in rendered
        assert "120 (+20%)" in rendered
        assert "@alice" in rendered

    @pytest.mark.asyncio
    async def test_fetch_stats_data_all_time_runs_8_queries_and_zeroes_prev(self) -> None:
        conn = AsyncMock()
        conn.fetchval.side_effect = [
            datetime(2025, 1, 1, tzinfo=UTC),  # earliest
            3,  # new_users
        ]
        conn.fetchrow.side_effect = [
            {
                "current_total": 500,
                "current_commands": 20,
                "prev_total": 0,
                "prev_commands": 0,
                "media_current": 30,
                "media_prev": 0,
                "stickers_current": 10,
                "stickers_prev": 0,
                "gifs_current": 5,
                "gifs_prev": 0,
                "text_msgs_current": 435,
                "text_msgs_prev": 0,
            },
            {
                "url_mods_current": 9,
                "url_mods_prev": 0,
                "vid_downloads_current": 7,
                "vid_downloads_prev": 0,
                "reactions_current": 40,
                "reactions_prev": 0,
                "songs_current": 3,
                "songs_prev": 0,
            },
            {"current_median": 90.0, "prev_median": 120.0},
        ]
        conn.fetch.side_effect = [
            [{"user_id": 1, "username": "alice", "first_name": "Alice", "cnt": 500}],
            [],
            [{"hour": 12, "dow": None, "cnt": 500}, {"hour": None, "dow": 3, "cnt": 500}],
        ]

        with patch("modules.stats_command.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            data = await fetch_stats_data(chat_id=-1001, days=None)

        total_queries = conn.fetchrow.await_count + conn.fetch.await_count + conn.fetchval.await_count
        assert total_queries == 8
        assert data["is_all_time"] is True
        assert data["prev_total"] == 0
        assert data["prev_avg_response_seconds"] is None
        assert data["inactive_users_count"] == 0

    @pytest.mark.asyncio
    async def test_mystats_command_uses_typed_config_and_2_consolidated_extra_queries(self) -> None:
        update = MagicMock()
        update.effective_chat.id = -1001
        update.effective_chat.type = "supergroup"
        update.effective_user.id = 42
        update.effective_user.username = "alice"
        update.message.reply_text = AsyncMock()
        context = MagicMock()

        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            {"url_mods_count": 3, "vid_dl_count": 2, "reaction_count": 9, "song_count": 1},
            {"media_count": 5, "sticker_count": 4, "gif_count": 2, "text_msg_count": 50},
        ]

        user_stats = {
            "total_messages": 70,
            "messages_last_week": 15,
            "command_stats": [("weather", 4), ("secret_cmd", 2)],
            "most_active_hour": 19,
            "first_message": datetime(2025, 2, 1, tzinfo=KYIV_TZ),
            "last_message": datetime(2025, 6, 1, tzinfo=KYIV_TZ),
        }

        with (
            patch(
                "modules.stats_command.get_user_chat_stats_with_fallback",
                new=AsyncMock(return_value=user_stats),
            ),
            patch(
                "modules.stats_command.get_config",
                new=AsyncMock(return_value=ChatBehaviorConfig(allowed_commands=["weather"])),
            ),
            patch("modules.stats_command.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))),
        ):
            await mystats_command(update, context)

        assert conn.fetchrow.await_count == 2
        assert conn.fetchval.await_count == 0
        assert update.message.reply_text.await_args is not None
        reply = update.message.reply_text.await_args.args[0]
        assert "70" in reply
        assert "/weather: 4" in reply
        assert "secret_cmd" not in reply
        assert "Текстових повідомлень: 50" in reply
        assert "Модифікацій посилань: 3" in reply
        assert "Пісень надіслано: 1" in reply

    @pytest.mark.asyncio
    async def test_fetch_report_data_runs_7_queries_and_formats(self) -> None:
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            # 1. Consolidated messages metrics
            {
                "current_total": 1000,
                "current_commands": 80,
                "prev_total": 800,
                "prev_commands": 60,
                "prev_active": 4,
                "media_current": 120,
                "media_prev": 100,
                "stickers_current": 50,
                "stickers_prev": 40,
                "gifs_current": 25,
                "gifs_prev": 20,
                "text_msgs_current": 725,
                "text_msgs_prev": 580,
            },
            # 2. Consolidated bot_events metrics
            {
                "url_mods_current": 30,
                "url_mods_prev": 20,
                "vid_downloads_current": 18,
                "vid_downloads_prev": 12,
                "reactions_current": 90,
                "reactions_prev": 70,
                "songs_current": 11,
                "songs_prev": 8,
            },
            # 3. Consolidated chat lifecycle
            {"total_chats": 10, "new_chats": 2, "inactive_count": 3},
        ]
        conn.fetch.side_effect = [
            # 4. Active chats
            [{"chat_id": -1001, "title": "Main", "cnt": 700}, {"chat_id": -1002, "title": "Side", "cnt": 300}],
            # 5. Top commands
            [{"command_name": "stats", "cnt": 40}],
            # 6. Top users
            [{"user_id": 1, "username": "alice", "first_name": "Alice", "cnt": 400}],
            # 7. Combined hourly + daily GROUPING SETS
            [
                {"hour": 18, "day": None, "cnt": 300, "commands": 20},
                {"hour": 19, "day": None, "cnt": 400, "commands": 30},
                {"hour": None, "day": date(2026, 10, 29), "cnt": 400, "commands": 30},
                {"hour": None, "day": date(2026, 10, 30), "cnt": 600, "commands": 50},
            ],
        ]

        with patch("modules.report_command.Database.get_pool", new=AsyncMock(return_value=_make_pool(conn))):
            data = await fetch_report_data(days=7)

        total_queries = conn.fetchrow.await_count + conn.fetch.await_count + conn.fetchval.await_count
        assert total_queries == 7
        assert data["current_total"] == 1000
        assert data["prev_active_count"] == 4
        assert data["total_chats"] == 10
        assert data["new_chats"] == 2
        assert data["inactive_count"] == 3
        assert data["url_mods_current"] == 30
        assert data["text_msgs_prev"] == 580
        assert data["hourly"] == [{"hour": 18, "cnt": 300}, {"hour": 19, "cnt": 400}]
        assert data["daily"] == [
            {"day": date(2026, 10, 29), "total": 400, "commands": 30},
            {"day": date(2026, 10, 30), "total": 600, "commands": 50},
        ]

        rendered = format_report(data, 7)
        assert "Weekly Intelligence Report" in rendered
        assert "1,000 (+25%)" in rendered
        assert "Main" in rendered
