"""
Unit tests for the BotApplication orchestrator.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from telegram import Bot
from telegram.ext import Application

from modules.bot_application import BotApplication
from modules.const import Config
from modules.service_registry import ServiceRegistry


class TestBotApplication:
    """Test cases for BotApplication."""

    @pytest.fixture(autouse=True)
    def stub_privacy_load(self):
        with patch("modules.privacy.load_privacy_settings", new_callable=AsyncMock, return_value=True):
            yield

    @pytest.fixture
    def mock_service_registry(self):
        """Create a mock service registry."""
        registry = Mock(spec=ServiceRegistry)
        registry.register_instance = Mock(return_value=registry)
        registry.initialize_services = AsyncMock()
        registry.shutdown_services = AsyncMock()
        registry.get_service = Mock()
        registry.get_registered_services = Mock(return_value=[])
        return registry

    @pytest.fixture
    def mock_telegram_app(self):
        """Create a mock Telegram application."""
        app = Mock(spec=Application)
        app.bot = Mock(spec=Bot)
        app.bot.send_message = AsyncMock()
        app.initialize = AsyncMock()
        app.start = AsyncMock()

        # Mock the updater
        mock_updater = Mock()
        mock_updater.start_polling = AsyncMock()
        app.updater = mock_updater
        app.stop = AsyncMock()
        return app

    @pytest.fixture
    def bot_app(self, mock_service_registry):
        """Create a BotApplication instance."""
        return BotApplication(mock_service_registry)

    @pytest.mark.asyncio
    async def test_initialization_success(self, bot_app, mock_service_registry):
        """Test successful bot application initialization."""
        with patch("modules.bot_application.ApplicationBuilder") as mock_builder:
            mock_app = Mock(spec=Application)
            mock_app.bot = Mock(spec=Bot)
            # Every builder method returns the same builder, so the test doesn't
            # depend on which options (timeouts, local API, request) get chained.
            builder = MagicMock()
            for method in (
                "token",
                "concurrent_updates",
                "base_url",
                "base_file_url",
                "local_mode",
                "request",
                "read_timeout",
                "write_timeout",
                "connection_pool_size",
            ):
                getattr(builder, method).return_value = builder
            builder.build.return_value = mock_app
            mock_builder.return_value = builder

            # Mock handler registry
            mock_handler_registry = Mock()
            mock_handler_registry.register_all_handlers = AsyncMock()
            mock_service_registry.get_service.return_value = mock_handler_registry

            with patch.object(Config, "TELEGRAM_BOT_TOKEN", "test_token"):
                await bot_app.initialize()

            # Verify initialization steps
            assert bot_app.telegram_app is mock_app
            assert bot_app.bot is mock_app.bot
            mock_service_registry.register_instance.assert_any_call("telegram_bot", mock_app.bot)
            mock_service_registry.register_instance.assert_any_call("telegram_app", mock_app)
            mock_service_registry.initialize_services.assert_called_once()
            mock_handler_registry.register_all_handlers.assert_called_once_with(mock_app)

    @pytest.mark.asyncio
    async def test_initialization_missing_token(self, bot_app):
        """Test initialization failure when token is missing."""
        with patch.object(Config, "TELEGRAM_BOT_TOKEN", ""):
            with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN is not set"):
                await bot_app.initialize()

    @pytest.mark.asyncio
    async def test_initialization_service_failure(self, bot_app, mock_service_registry):
        """Test initialization failure when service initialization fails."""
        mock_service_registry.initialize_services.side_effect = RuntimeError("Service init failed")

        with patch("modules.bot_application.ApplicationBuilder") as mock_builder:
            mock_app = Mock(spec=Application)
            mock_app.bot = Mock(spec=Bot)
            # Every builder method returns the same builder, so the test doesn't
            # depend on which options (timeouts, local API, request) get chained.
            builder = MagicMock()
            for method in (
                "token",
                "concurrent_updates",
                "base_url",
                "base_file_url",
                "local_mode",
                "request",
                "read_timeout",
                "write_timeout",
                "connection_pool_size",
            ):
                getattr(builder, method).return_value = builder
            builder.build.return_value = mock_app
            mock_builder.return_value = builder

            with patch.object(Config, "TELEGRAM_BOT_TOKEN", "test_token"):
                with pytest.raises(RuntimeError, match="Service init failed"):
                    await bot_app.initialize()

    @pytest.mark.asyncio
    async def test_start_success(self, bot_app, mock_service_registry):
        """Test successful bot application start."""
        # Setup initialized bot
        mock_app = Mock(spec=Application)
        mock_app.bot = Mock(spec=Bot)
        mock_app.bot.send_message = AsyncMock()
        mock_app.initialize = AsyncMock()
        mock_app.start = AsyncMock()

        # Mock the updater
        mock_updater = Mock()
        mock_updater.start_polling = AsyncMock()
        mock_app.updater = mock_updater

        bot_app.telegram_app = mock_app
        bot_app.bot = mock_app.bot

        with (
            patch.object(bot_app, "_send_startup_notification", new_callable=AsyncMock) as mock_startup,
            patch("modules.bot_commands_menu.publish_command_menu", new_callable=AsyncMock),
        ):
            mock_app.bot.delete_webhook = AsyncMock()
            mock_app.job_queue = None
            await bot_app.start()

            mock_startup.assert_called_once()
            mock_app.initialize.assert_called_once()
            mock_app.start.assert_called_once()
            mock_updater.start_polling.assert_called_once()
            assert bot_app.is_running is True

    @pytest.mark.asyncio
    async def test_start_already_running(self, bot_app):
        """Test starting bot when already running."""
        bot_app._running = True

        with patch("modules.bot_application.logger") as mock_logger:
            await bot_app.start()
            mock_logger.warning.assert_called_with("Bot Application is already running")

    @pytest.mark.asyncio
    async def test_start_polling_failure(self, bot_app):
        """Test start failure during polling with recovery exhaustion."""
        mock_app = Mock(spec=Application)
        mock_app.initialize = AsyncMock()
        mock_app.start = AsyncMock()

        # Mock the updater to fail
        mock_updater = Mock()
        mock_updater.start_polling = AsyncMock(side_effect=RuntimeError("Polling failed"))
        mock_app.updater = mock_updater

        bot_app.telegram_app = mock_app
        bot_app.bot = Mock()
        bot_app._max_recovery_attempts = 1  # Reduce attempts for faster test

        with (
            patch.object(bot_app, "_send_startup_notification", new_callable=AsyncMock),
            patch("modules.bot_commands_menu.publish_command_menu", new_callable=AsyncMock),
            patch("modules.bot_application.asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_app.bot = Mock(spec=Bot)
            mock_app.bot.delete_webhook = AsyncMock()
            mock_app.job_queue = None
            with pytest.raises(RuntimeError, match="Maximum recovery attempts exceeded"):
                await bot_app.start()

            assert bot_app.is_running is False

    @pytest.mark.asyncio
    async def test_shutdown_success(self, bot_app, mock_service_registry):
        """Test successful bot application shutdown."""
        # Setup running bot
        mock_app = Mock(spec=Application)
        mock_app.running = True
        mock_app.updater = Mock()
        mock_app.updater.running = True
        mock_app.updater.stop = AsyncMock()
        mock_app.stop = AsyncMock()
        mock_app.shutdown = AsyncMock()
        bot_app.telegram_app = mock_app
        bot_app.bot = Mock()
        bot_app._running = True

        with patch.object(bot_app, "_send_shutdown_notification", new_callable=AsyncMock) as mock_shutdown:
            await bot_app.shutdown()

            mock_app.updater.stop.assert_awaited_once()
            mock_app.stop.assert_awaited_once()
            mock_app.shutdown.assert_awaited_once()
            # BotApplication is itself a registered service, so the bootstrapper
            # shuts the registry down; doing it here would recurse.
            mock_service_registry.shutdown_services.assert_not_called()
            mock_shutdown.assert_called_once()
            assert bot_app.is_running is False

    @pytest.mark.asyncio
    async def test_telegram_shutdown_steps_fit_inside_container_grace_period(self, bot_app):
        """Worst-case Telegram cleanup must leave time for the remaining services."""
        mock_app = Mock(spec=Application)
        mock_app.running = True
        mock_app.updater = Mock()
        mock_app.updater.running = True
        mock_app.updater.stop = AsyncMock()
        mock_app.stop = AsyncMock()
        mock_app.shutdown = AsyncMock()
        bot_app.telegram_app = mock_app
        observed_timeouts: list[float] = []

        async def timeout_immediately(awaitable, *, timeout):
            observed_timeouts.append(timeout)
            awaitable.close()
            raise TimeoutError

        with patch("modules.bot_application.asyncio.wait_for", side_effect=timeout_immediately):
            await bot_app._stop_polling_gracefully()

        assert observed_timeouts == [1.0, 1.0, 1.0]

    @pytest.mark.asyncio
    async def test_shutdown_not_running(self, bot_app):
        """Test shutdown when bot is not running."""
        bot_app._running = False

        with patch("modules.bot_application.logger") as mock_logger:
            await bot_app.shutdown()
            mock_logger.info.assert_called_with("Bot Application is not running")

    @pytest.mark.asyncio
    async def test_shutdown_with_error(self, bot_app, mock_service_registry):
        """Test shutdown with error during process."""
        bot_app._running = True
        bot_app.telegram_app = Mock()
        bot_app.telegram_app.running = True
        bot_app.telegram_app.updater = None
        bot_app.telegram_app.stop = AsyncMock(side_effect=RuntimeError("Shutdown error"))
        bot_app.telegram_app.shutdown = AsyncMock()
        bot_app.bot = Mock()

        with patch("modules.bot_application.logger") as mock_logger:
            with patch.object(bot_app, "_send_shutdown_notification", new_callable=AsyncMock):
                await bot_app.shutdown()

                mock_logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_send_startup_notification_success(self, bot_app):
        """Test successful startup notification."""
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock()
        bot_app.bot = mock_bot

        with patch.object(Config, "ERROR_CHANNEL_ID", "-123456"):
            bot_app._error_channel_available = True
            await bot_app._send_startup_notification()

            mock_bot.send_message.assert_called_once()
            call_args = mock_bot.send_message.call_args
            assert call_args[1]["chat_id"] == "-123456"
            assert "Bot Started Successfully" in call_args[1]["text"]
            assert call_args[1]["parse_mode"] == "MarkdownV2"

    @pytest.mark.asyncio
    async def test_send_startup_notification_with_topic(self, bot_app):
        """Test startup notification with topic ID."""
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock()
        bot_app.bot = mock_bot

        with patch.object(Config, "ERROR_CHANNEL_ID", "-123456:789"):
            bot_app._error_channel_available = True
            await bot_app._send_startup_notification()

            mock_bot.send_message.assert_called_once()
            call_args = mock_bot.send_message.call_args
            assert call_args[1]["chat_id"] == "-123456"
            assert call_args[1]["message_thread_id"] == 789

    @pytest.mark.asyncio
    async def test_send_startup_notification_no_channel(self, bot_app):
        """Test startup notification when no error channel is configured."""
        bot_app.bot = Mock()

        with patch.object(Config, "ERROR_CHANNEL_ID", ""):
            await bot_app._send_startup_notification()
            # Should not raise any exceptions

    @pytest.mark.asyncio
    async def test_send_startup_notification_error(self, bot_app):
        """Test startup notification with send error."""
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock(side_effect=RuntimeError("Send failed"))
        bot_app.bot = mock_bot

        with patch.object(Config, "ERROR_CHANNEL_ID", "-123456"):
            bot_app._error_channel_available = True
            with patch("modules.bot_application.logger") as mock_logger:
                await bot_app._send_startup_notification()
                mock_logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_send_shutdown_notification_success(self, bot_app):
        """Test successful shutdown notification."""
        mock_bot = Mock()
        mock_bot.send_message = AsyncMock()
        bot_app.bot = mock_bot

        with patch.object(Config, "ERROR_CHANNEL_ID", "-123456"):
            bot_app._error_channel_available = True
            await bot_app._send_shutdown_notification()

            mock_bot.send_message.assert_called_once()
            call_args = mock_bot.send_message.call_args
            assert call_args[1]["chat_id"] == "-123456"
            assert "Bot Shutdown" in call_args[1]["text"]

    @pytest.mark.asyncio
    async def test_send_shutdown_notification_no_bot(self, bot_app):
        """Test shutdown notification when bot is None."""
        bot_app.bot = None

        with patch.object(Config, "ERROR_CHANNEL_ID", "-123456"):
            bot_app._error_channel_available = True
            await bot_app._send_shutdown_notification()
            # Should not raise any exceptions

    def test_is_running_property(self, bot_app):
        """Test is_running property."""
        assert bot_app.is_running is False

        bot_app._running = True
        assert bot_app.is_running is True

        bot_app._running = False
        assert bot_app.is_running is False

    @pytest.mark.asyncio
    async def test_register_handlers(self, bot_app, mock_service_registry):
        """Test handler registration."""
        mock_handler_registry = Mock()
        mock_handler_registry.register_all_handlers = AsyncMock()
        mock_service_registry.get_service.return_value = mock_handler_registry

        mock_app = Mock()
        mock_app.job_queue = None
        bot_app.telegram_app = mock_app

        with patch("modules.privacy.load_privacy_settings", new_callable=AsyncMock, return_value=True):
            await bot_app._register_specialized_handlers()

        mock_service_registry.get_service.assert_called_once_with("handler_registry")
        mock_handler_registry.register_all_handlers.assert_called_once_with(mock_app)

    # Integration tests removed - they were testing implementation details
    # and causing maintenance issues with complex mocking

    @pytest.mark.asyncio
    async def test_concurrent_operations(self):
        """Test concurrent initialization and shutdown operations."""
        service_registry = ServiceRegistry()
        bot_app = BotApplication(service_registry)

        with patch("modules.bot_application.ApplicationBuilder") as mock_builder:
            mock_app = Mock(spec=Application)
            mock_app.bot = Mock(spec=Bot)
            mock_app.bot.send_message = AsyncMock()
            mock_app.stop = AsyncMock()
            # Every builder method returns the same builder, so the test doesn't
            # depend on which options (timeouts, local API, request) get chained.
            builder = MagicMock()
            for method in (
                "token",
                "concurrent_updates",
                "base_url",
                "base_file_url",
                "local_mode",
                "request",
                "read_timeout",
                "write_timeout",
                "connection_pool_size",
            ):
                getattr(builder, method).return_value = builder
            builder.build.return_value = mock_app
            mock_builder.return_value = builder

            # Mock handler registry
            mock_handler_registry = Mock()
            mock_handler_registry.register_all_handlers = AsyncMock()
            service_registry.register_instance("handler_registry", mock_handler_registry)

            with patch.object(Config, "TELEGRAM_BOT_TOKEN", "test_token"):
                with patch.object(Config, "ERROR_CHANNEL_ID", ""):
                    # Initialize
                    await bot_app.initialize()

                    # Simulate concurrent shutdown attempts
                    bot_app._running = True

                    shutdown_tasks = [bot_app.shutdown(), bot_app.shutdown(), bot_app.shutdown()]

                    await asyncio.gather(*shutdown_tasks)

                    # Should handle concurrent shutdowns gracefully
                    assert not bot_app.is_running
