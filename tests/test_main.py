"""Tests for the main module."""

import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main


class TestMainUtilities:
    """Test utility functions in main module."""

    @patch("main.Config")
    @patch("main.error_logger")
    @pytest.mark.asyncio
    async def test_main_no_token(self, mock_error_logger, mock_config):
        """Test main function when no token is provided."""
        mock_config.TELEGRAM_BOT_TOKEN = None

        await main.main()

        mock_error_logger.critical.assert_called_once_with("TELEGRAM_BOT_TOKEN is not set. The bot cannot start.")

    @patch("main.Config")
    @patch("main.ApplicationBootstrapper")
    @patch("main.error_logger")
    @pytest.mark.asyncio
    async def test_main_with_token_creates_bootstrapper(self, mock_error_logger, mock_bootstrapper_class, mock_config):
        """Test that main function creates ApplicationBootstrapper when token is present."""
        mock_config.TELEGRAM_BOT_TOKEN = "test_token"

        # Mock the ApplicationBootstrapper
        mock_bootstrapper = AsyncMock()
        mock_bootstrapper_class.return_value = mock_bootstrapper
        mock_bootstrapper.start_application = AsyncMock()
        mock_bootstrapper.shutdown_application = AsyncMock()

        await main.main()

        # Verify bootstrapper was created and started
        mock_bootstrapper_class.assert_called_once()
        mock_bootstrapper.start_application.assert_called_once()
        mock_bootstrapper.shutdown_application.assert_called_once()

    @patch("main.Config")
    @patch("main.ApplicationBootstrapper")
    @patch("main.error_logger")
    @pytest.mark.asyncio
    async def test_main_handles_keyboard_interrupt(self, mock_error_logger, mock_bootstrapper_class, mock_config):
        """Test that main function handles KeyboardInterrupt properly."""
        mock_config.TELEGRAM_BOT_TOKEN = "test_token"

        # Mock the ApplicationBootstrapper to raise KeyboardInterrupt
        mock_bootstrapper = AsyncMock()
        mock_bootstrapper_class.return_value = mock_bootstrapper
        mock_bootstrapper.start_application.side_effect = KeyboardInterrupt()
        mock_bootstrapper.shutdown_application = AsyncMock()

        await main.main()

        # Verify shutdown was still called
        mock_bootstrapper.shutdown_application.assert_called_once()

    @patch("main.Config")
    @patch("main.ApplicationBootstrapper")
    @patch("main.error_logger")
    @pytest.mark.asyncio
    async def test_main_handles_exception(self, mock_error_logger, mock_bootstrapper_class, mock_config):
        """Test that main function handles exceptions properly."""
        mock_config.TELEGRAM_BOT_TOKEN = "test_token"

        # Mock the ApplicationBootstrapper to raise an exception
        mock_bootstrapper = AsyncMock()
        mock_bootstrapper_class.return_value = mock_bootstrapper
        test_exception = RuntimeError("Test error")
        mock_bootstrapper.start_application.side_effect = test_exception
        mock_bootstrapper.shutdown_application = AsyncMock()

        with pytest.raises(RuntimeError):
            await main.main()

        # Verify error was logged and shutdown was called
        mock_error_logger.error.assert_called_once()
        mock_bootstrapper.shutdown_application.assert_called_once()

    @patch("main._get_loop_factory", return_value=None)
    @patch("main.asyncio.run")
    @patch("main.logger")
    def test_run_bot_success(self, mock_logger, mock_asyncio_run, mock_loop_factory):
        """Test that run_bot executes successfully."""
        mock_asyncio_run.side_effect = lambda coro: coro.close()

        main.run_bot()

        mock_asyncio_run.assert_called_once()

    @patch("main._get_loop_factory", return_value=None)
    @patch("main.asyncio.run")
    @patch("main.logger")
    @patch("main.error_logger")
    def test_run_bot_handles_keyboard_interrupt(
        self, mock_error_logger, mock_logger, mock_asyncio_run, mock_loop_factory
    ):
        """Test that run_bot handles KeyboardInterrupt."""

        def _raise_interrupt(coro):
            coro.close()
            raise KeyboardInterrupt()

        mock_asyncio_run.side_effect = _raise_interrupt

        main.run_bot()

        mock_logger.info.assert_any_call("Bot stopped by user interrupt")

    @patch("main._get_loop_factory", return_value=None)
    @patch("main.asyncio.run")
    @patch("main.logger")
    @patch("main.error_logger")
    def test_run_bot_handles_exception(self, mock_error_logger, mock_logger, mock_asyncio_run, mock_loop_factory):
        """Test that run_bot handles exceptions."""
        test_exception = RuntimeError("Test error")

        def _raise_error(coro):
            coro.close()
            raise test_exception

        mock_asyncio_run.side_effect = _raise_error

        with pytest.raises(SystemExit):
            main.run_bot()

        # Verify the error was logged
        mock_error_logger.error.assert_called_once()

    @patch("main.asyncio.run")
    @patch("main.asyncio.Runner")
    def test_run_bot_uses_uvloop_on_posix(self, mock_runner_cls, mock_asyncio_run):
        """Test that run_bot selects uvloop's loop factory on POSIX when installed."""
        fake_factory = MagicMock(name="uvloop.new_event_loop")
        fake_uvloop = types.ModuleType("uvloop")
        fake_uvloop.new_event_loop = fake_factory  # type: ignore[attr-defined]

        mock_runner = MagicMock()
        mock_runner.run.side_effect = lambda coro: coro.close()
        mock_runner_cls.return_value.__enter__.return_value = mock_runner

        with patch.object(main.sys, "platform", "linux"), patch.dict(sys.modules, {"uvloop": fake_uvloop}):
            main.run_bot()

        mock_runner_cls.assert_called_once_with(loop_factory=fake_factory)
        mock_runner.run.assert_called_once()
        mock_asyncio_run.assert_not_called()

    @patch("main.asyncio.run")
    @patch("main.asyncio.Runner")
    def test_run_bot_uses_standard_asyncio_on_windows(self, mock_runner_cls, mock_asyncio_run):
        """Test that run_bot uses standard asyncio.run(main()) on Windows."""
        mock_asyncio_run.side_effect = lambda coro: coro.close()

        with patch.object(main.sys, "platform", "win32"):
            main.run_bot()

        mock_asyncio_run.assert_called_once()
        mock_runner_cls.assert_not_called()

    @patch("main.asyncio.run")
    @patch("main.asyncio.Runner")
    def test_run_bot_falls_back_when_uvloop_unavailable(self, mock_runner_cls, mock_asyncio_run):
        """Test that run_bot falls back to standard asyncio.run when uvloop is not importable."""
        mock_asyncio_run.side_effect = lambda coro: coro.close()

        with patch.object(main.sys, "platform", "linux"), patch.dict(sys.modules, {"uvloop": None}):
            main.run_bot()

        mock_asyncio_run.assert_called_once()
        mock_runner_cls.assert_not_called()


class TestMainIntegration:
    """Test integration aspects of main module."""

    @patch("main.Config")
    @patch("main.ApplicationBootstrapper")
    @pytest.mark.asyncio
    async def test_main_integration_flow(self, mock_bootstrapper_class, mock_config):
        """Test the main integration flow."""
        mock_config.TELEGRAM_BOT_TOKEN = "test_token"

        # Mock the ApplicationBootstrapper
        mock_bootstrapper = AsyncMock()
        mock_bootstrapper_class.return_value = mock_bootstrapper
        mock_bootstrapper.start_application = AsyncMock()
        mock_bootstrapper.shutdown_application = AsyncMock()

        await main.main()

        # Verify the complete flow
        mock_bootstrapper_class.assert_called_once()
        mock_bootstrapper.start_application.assert_called_once()
        mock_bootstrapper.shutdown_application.assert_called_once()
