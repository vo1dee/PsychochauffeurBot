"""Regression tests for Wave 1 performance, correctness, and cleanup fixes."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.database import ConfigDB
from config_v2.manager import ConfigManager as ConfigManagerV2
from modules.command_processor import CommandProcessor
from modules.count_command import missing_command
from modules.database import (
    POOL_MAX_SIZE,
    POOL_MIN_SIZE,
    DatabaseConnectionManager,
    _BoundedTTLCache,
)
from modules.gpt import _complete_with_tools, analyze_command
from modules.handler_registry import HandlerRegistry
from modules.service_registry import ServiceRegistry


class TestConfigV2Regressions:
    """SQLite WAL mode and deduplicated ensure_chat writes."""

    @pytest.mark.asyncio
    async def test_sqlite_uses_wal_mode(self, tmp_path) -> None:
        db = ConfigDB(str(tmp_path / "wal_test.db"))
        await db.initialize()
        try:
            async with db.db.execute("PRAGMA journal_mode;") as cursor:
                row = await cursor.fetchone()
            assert row is not None
            assert str(row[0]).lower() == "wal"
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_ensure_chat_writes_only_once_per_unseen_or_changed_chat(self, tmp_path) -> None:
        db = ConfigDB(str(tmp_path / "ensure_chat.db"))
        await db.initialize()
        mgr = ConfigManagerV2(db)
        try:
            with patch.object(db, "upsert_chat", wraps=db.upsert_chat) as spy_upsert:
                # First call: unseen chat -> writes once
                await mgr.ensure_chat("-100123", "supergroup", "Group A")
                assert spy_upsert.await_count == 1

                # Repeated identical calls -> skipped (no DB write)
                await mgr.ensure_chat("-100123", "supergroup", "Group A")
                await mgr.ensure_chat("-100123", "supergroup", "")
                assert spy_upsert.await_count == 1

                # Changed chat_name -> writes again
                await mgr.ensure_chat("-100123", "supergroup", "Group B")
                assert spy_upsert.await_count == 2

                # Changed chat_type -> writes again
                await mgr.ensure_chat("-100123", "group", "Group B")
                assert spy_upsert.await_count == 3
        finally:
            await mgr.close()


class TestHandlerRegistryRegressions:
    """Single source of truth handler registration without dead/duplicate handlers."""

    @pytest.mark.asyncio
    async def test_commands_registered_once_and_dead_handlers_removed(self) -> None:
        processor = CommandProcessor()
        service_registry = ServiceRegistry()
        service_registry.register_instance("weather_handler", AsyncMock())
        service_registry.register_instance("geomagnetic_handler", AsyncMock())
        service_registry.register_instance("callback_handler_service", AsyncMock())

        registry = HandlerRegistry(
            command_processor=processor,
            service_registry=service_registry,
        )
        await registry.initialize()

        text_commands = processor.get_registered_commands()
        for cmd in ("song", "short", "webapp", "speech"):
            assert cmd in text_commands, f"/{cmd} must be registered"

        assert "error_report" not in text_commands
        assert "photo_messages" not in processor._handlers
        assert "text_messages" in processor._handlers

        # Registering on an application adds each command handler exactly once
        mock_app = MagicMock()
        mock_app.handlers = {0: []}
        added_commands: list[str] = []

        def record_handler(handler, group=0):
            if hasattr(handler, "commands"):
                added_commands.extend(handler.commands)

        mock_app.add_handler.side_effect = record_handler
        with patch("modules.video_downloader.setup_video_handlers"):
            await registry.register_all_handlers(mock_app)
            # Second call must be a no-op
            await registry.register_all_handlers(mock_app)

        for cmd in ("song", "short", "webapp", "speech"):
            assert added_commands.count(cmd) == 1, f"/{cmd} registered {added_commands.count(cmd)} times"
        assert "error_report" not in added_commands


class TestCountCommandRegressions:
    """missing_command must acquire a fresh pool connection when checking other chats."""

    @pytest.mark.asyncio
    async def test_missing_command_known_user_zero_messages_in_current_chat(self) -> None:
        acquire_count = 0

        class _StrictConn:
            def __init__(self) -> None:
                self.released = False

            async def fetch(self, query, *args):
                if self.released:
                    raise RuntimeError("Used a released DB connection!")
                return [{"user_id": 42, "username": "ghost", "first_name": "Ghost", "last_name": None}]

            async def fetchval(self, query, *args):
                if self.released:
                    raise RuntimeError("Used a released DB connection!")
                return 7

        class _AcquireCM:
            def __init__(self) -> None:
                self.conn = _StrictConn()

            async def __aenter__(self):
                nonlocal acquire_count
                acquire_count += 1
                return self.conn

            async def __aexit__(self, exc_type, exc, tb):
                self.conn.released = True
                return False

        fake_pool = MagicMock()
        fake_pool.acquire = MagicMock(side_effect=lambda: _AcquireCM())

        update = MagicMock()
        update.effective_chat.id = -100555
        update.message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = ["@ghost"]

        with (
            patch("modules.database.Database.get_pool", new=AsyncMock(return_value=fake_pool)),
            patch("modules.chat_analysis.get_last_message_for_user_in_chat", new=AsyncMock(return_value=None)),
            patch("modules.count_command.privacy.is_private", return_value=False),
        ):
            await missing_command(update, context)

        assert acquire_count == 2
        update.message.reply_text.assert_awaited_once()
        reply = update.message.reply_text.call_args.args[0]
        assert "@ghost" in reply
        assert "7" in reply


class TestGPTRegressions:
    """Negative group chat_id parsing and concurrent tool_call execution."""

    @pytest.mark.asyncio
    async def test_analyze_command_preserves_negative_group_chat_id(self) -> None:
        group_chat_id = -1001234567890
        update = MagicMock()
        update.effective_chat.id = group_chat_id
        update.effective_chat.type = "supergroup"
        update.effective_chat.title = "Test Group"
        update.message.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock(), delete=AsyncMock()))
        context = MagicMock()
        context.args = ["period", "2026-01-01", "2026-01-02"]

        mock_cfg_mgr = MagicMock()
        mock_cfg_mgr.get_analysis_cache_config.return_value = {"enabled": False, "ttl": 300}

        with (
            patch("modules.gpt.Database.health_check", new=AsyncMock(return_value=True)),
            patch("modules.gpt.get_shared_config_manager", return_value=mock_cfg_mgr),
            patch("modules.gpt.get_messages_for_chat_date_period", new=AsyncMock(return_value=[])) as mock_period,
            patch("modules.gpt.get_messages_for_chat_single_date", new=AsyncMock(return_value=[])) as mock_single,
        ):
            await analyze_command(update, context)
            mock_period.assert_awaited_once_with(group_chat_id, date(2026, 1, 1), date(2026, 1, 2))

            context.args = ["date", "2026-01-01"]
            await analyze_command(update, context)
            mock_single.assert_awaited_once_with(group_chat_id, date(2026, 1, 1))

    @pytest.mark.asyncio
    async def test_complete_with_tools_executes_multiple_tool_calls_concurrently(self) -> None:
        both_started = asyncio.Event()
        in_flight = 0

        async def slow_tool(tool_call):
            nonlocal in_flight
            in_flight += 1
            if in_flight == 2:
                both_started.set()
            # Would time out if tool calls ran sequentially!
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
            return f"ok:{tool_call['id']}"

        first_response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "parallel_tool", "arguments": "{}"},
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "parallel_tool", "arguments": "{}"},
                            },
                        ],
                    }
                }
            ]
        }
        final_response = {"choices": [{"message": {"role": "assistant", "content": "Done in parallel"}}]}

        tool_schema = {"type": "function", "function": {"name": "parallel_tool", "parameters": {"type": "object"}}}
        messages = [{"role": "user", "content": "run both"}]

        with patch("modules.gpt.client") as mock_client:
            mock_client.chat.completions.create = AsyncMock(side_effect=[first_response, final_response])
            result = await _complete_with_tools(
                model="test-model",
                messages=messages,
                max_tokens=100,
                temperature=0.5,
                extra_tools={"parallel_tool": (tool_schema, slow_tool)},
            )

        assert result == "Done in parallel"
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        assert [(m["tool_call_id"], m["content"]) for m in tool_msgs] == [
            ("call_1", "ok:call_1"),
            ("call_2", "ok:call_2"),
        ]


class TestDatabaseRegressions:
    """Database pool defaults (2..8) and bounded TTL LRU cache eviction."""

    @pytest.mark.asyncio
    async def test_pool_defaults_min_2_max_8(self) -> None:
        assert POOL_MIN_SIZE == 2
        assert POOL_MAX_SIZE == 8

        fake_pool = MagicMock()
        fake_conn = AsyncMock()
        fake_conn.fetchval = AsyncMock(return_value=1)
        fake_cm = AsyncMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_conn)
        fake_cm.__aexit__ = AsyncMock(return_value=False)
        fake_pool.acquire = MagicMock(return_value=fake_cm)

        manager = DatabaseConnectionManager()
        with patch("modules.database.asyncpg.create_pool", new=AsyncMock(return_value=fake_pool)) as mock_create:
            await manager._create_pool_with_retry()

        mock_create.assert_awaited_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["min_size"] == 2
        assert kwargs["max_size"] == 8

    def test_bounded_ttl_cache_evicts_lru_beyond_maxsize(self) -> None:
        cache = _BoundedTTLCache(default_ttl=300, maxsize=3)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)

        # Touch "a" so "b" becomes least recently used
        assert cache.get("a") == 1

        # Inserting 4th item evicts "b"
        cache.set("d", 4)
        assert len(cache._cache) == 3
        assert cache.get("b") is None
        assert cache.get("a") == 1
        assert cache.get("c") == 3
        assert cache.get("d") == 4
