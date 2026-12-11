"""
Unit tests for ApplicationBootstrapper.
"""

import asyncio
import signal
from unittest.mock import AsyncMock, Mock, patch

import pytest

from modules.application_bootstrapper import ApplicationBootstrapper
from modules.service_registry import ServiceRegistry


class TestApplicationBootstrapper:
    """Test cases for ApplicationBootstrapper class."""

    @pytest.fixture
    def bootstrapper(self) -> ApplicationBootstrapper:
        return ApplicationBootstrapper()

    def test_init(self, bootstrapper: ApplicationBootstrapper) -> None:
        assert bootstrapper.service_registry is None
        assert bootstrapper.bot_application is None
        assert not bootstrapper.is_running
        assert bootstrapper._shutdown_event is not None

    @pytest.mark.asyncio
    async def test_configure_services_success(self, bootstrapper: ApplicationBootstrapper) -> None:
        """Test direct wiring of all core services into ServiceRegistry."""
        mock_cfg_manager = AsyncMock()
        with patch(
            "modules.application_bootstrapper.ConfigManager.create", new=AsyncMock(return_value=mock_cfg_manager)
        ):
            registry = await bootstrapper.configure_services()

        assert isinstance(registry, ServiceRegistry)
        assert registry.get_service("config_manager") is mock_cfg_manager
        for expected in (
            "config_manager",
            "database",
            "message_counter",
            "chat_history_manager",
            "weather_handler",
            "geomagnetic_handler",
            "command_processor",
            "speech_recognition_service",
            "callback_handler_service",
            "handler_registry",
            "bot_application",
        ):
            assert registry.is_registered(expected), f"Missing service: {expected}"

        registry._calculate_initialization_order()
        assert "bot_application" not in registry._initialization_order

    @patch("modules.application_bootstrapper.ServiceRegistry")
    @pytest.mark.asyncio
    async def test_configure_services_registry_failure(
        self, mock_registry_class: Mock, bootstrapper: ApplicationBootstrapper
    ) -> None:
        mock_registry_class.side_effect = Exception("Registry creation failed")

        with pytest.raises(RuntimeError, match="Service configuration failed"):
            await bootstrapper.configure_services()

    @pytest.mark.asyncio
    async def test_start_application_success(self, bootstrapper: ApplicationBootstrapper) -> None:
        mock_service_registry = Mock(spec=ServiceRegistry)
        mock_bot_application = AsyncMock()
        mock_service_registry.get_service.return_value = mock_bot_application

        with (
            patch.object(bootstrapper, "configure_services", return_value=mock_service_registry) as mock_configure,
            patch.object(bootstrapper, "setup_signal_handlers") as mock_signals,
            patch.object(bootstrapper, "_start_config_web_ui", new=AsyncMock()),
        ):

            async def mock_start():
                bootstrapper._running = False

            mock_bot_application.start = mock_start

            await bootstrapper.start_application()

            mock_configure.assert_called_once()
            mock_bot_application.initialize.assert_called_once()
            mock_signals.assert_called_once()
            assert bootstrapper.service_registry == mock_service_registry
            assert bootstrapper.bot_application == mock_bot_application

    @pytest.mark.asyncio
    async def test_start_application_already_running(self, bootstrapper: ApplicationBootstrapper) -> None:
        bootstrapper._running = True

        with patch.object(bootstrapper, "configure_services") as mock_configure:
            await bootstrapper.start_application()
            mock_configure.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_application_configuration_failure(self, bootstrapper: ApplicationBootstrapper) -> None:
        with (
            patch.object(bootstrapper, "configure_services", side_effect=Exception("Config failed")),
            patch.object(bootstrapper, "shutdown_application", new=AsyncMock()) as mock_shutdown,
        ):
            with pytest.raises(RuntimeError, match="Application startup failed"):
                await bootstrapper.start_application()
            mock_shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_start_application_initialization_failure(self, bootstrapper: ApplicationBootstrapper) -> None:
        mock_service_registry = Mock(spec=ServiceRegistry)
        mock_bot_application = AsyncMock()
        mock_bot_application.initialize.side_effect = Exception("Init failed")
        mock_service_registry.get_service.return_value = mock_bot_application

        with (
            patch.object(bootstrapper, "configure_services", return_value=mock_service_registry),
            patch.object(bootstrapper, "setup_signal_handlers"),
            patch.object(bootstrapper, "shutdown_application", new=AsyncMock()) as mock_shutdown,
        ):
            with pytest.raises(RuntimeError, match="Application startup failed"):
                await bootstrapper.start_application()
            mock_shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_setup_signal_handlers(self, bootstrapper: ApplicationBootstrapper) -> None:
        with patch("signal.signal") as mock_signal:
            bootstrapper.setup_signal_handlers()

            assert mock_signal.call_count == 2
            signal_numbers = [call[0][0] for call in mock_signal.call_args_list]
            assert signal.SIGINT in signal_numbers
            assert signal.SIGTERM in signal_numbers
            assert hasattr(bootstrapper, "_signal_handler_func")

    @pytest.mark.asyncio
    async def test_shutdown_application_success(self, bootstrapper: ApplicationBootstrapper) -> None:
        bootstrapper._running = True
        mock_bot_application = AsyncMock()
        mock_service_registry = Mock(spec=ServiceRegistry)
        mock_service_registry.shutdown_services = AsyncMock()
        mock_service_registry.is_registered.return_value = True
        mock_cfg = AsyncMock()
        mock_service_registry.get_service.return_value = mock_cfg
        bootstrapper.bot_application = mock_bot_application
        bootstrapper.service_registry = mock_service_registry

        with (
            patch("modules.application_bootstrapper.close_gpt_client", new=AsyncMock()) as mock_gpt_close,
            patch("modules.application_bootstrapper.close_http_client", new=AsyncMock()) as mock_http_close,
            patch("modules.application_bootstrapper.shutdown_logging", new=AsyncMock()) as mock_log_shutdown,
        ):
            await bootstrapper.shutdown_application()

        mock_bot_application.shutdown.assert_awaited_once()
        mock_service_registry.shutdown_services.assert_awaited_once()
        mock_cfg.close.assert_awaited_once()
        mock_gpt_close.assert_awaited_once()
        mock_http_close.assert_awaited_once()
        mock_log_shutdown.assert_awaited_once()
        assert not bootstrapper.is_running

    @pytest.mark.asyncio
    async def test_shutdown_application_does_not_shutdown_bot_twice(
        self, bootstrapper: ApplicationBootstrapper
    ) -> None:
        """The bootstrapper owns the bot lifecycle; the registry must not repeat it."""
        registry = ServiceRegistry()
        mock_bot_application = AsyncMock()
        registry.register_instance("bot_application", mock_bot_application, manage_lifecycle=False)
        registry._calculate_initialization_order()
        registry._initialized_services.update(registry._initialization_order)

        bootstrapper._running = True
        bootstrapper.bot_application = mock_bot_application
        bootstrapper.service_registry = registry

        with (
            patch("modules.application_bootstrapper.close_gpt_client", new=AsyncMock()),
            patch("modules.application_bootstrapper.close_http_client", new=AsyncMock()),
            patch("modules.application_bootstrapper.shutdown_logging", new=AsyncMock()),
        ):
            await bootstrapper.shutdown_application()

        assert mock_bot_application.shutdown.await_count == 1

    @pytest.mark.asyncio
    async def test_shutdown_application_not_running(self, bootstrapper: ApplicationBootstrapper) -> None:
        assert not bootstrapper._running
        await bootstrapper.shutdown_application()
        assert not bootstrapper.is_running

    @pytest.mark.asyncio
    async def test_shutdown_application_bot_failure(self, bootstrapper: ApplicationBootstrapper) -> None:
        bootstrapper._running = True
        mock_bot_application = AsyncMock()
        mock_bot_application.shutdown.side_effect = Exception("Shutdown failed")
        mock_service_registry = Mock(spec=ServiceRegistry)
        mock_service_registry.shutdown_services = AsyncMock()
        mock_service_registry.is_registered.return_value = False
        bootstrapper.bot_application = mock_bot_application
        bootstrapper.service_registry = mock_service_registry

        with (
            patch("modules.application_bootstrapper.close_gpt_client", new=AsyncMock()) as mock_gpt_close,
            patch("modules.application_bootstrapper.close_http_client", new=AsyncMock()) as mock_http_close,
            patch("modules.application_bootstrapper.shutdown_logging", new=AsyncMock()),
        ):
            await bootstrapper.shutdown_application()

        mock_bot_application.shutdown.assert_awaited_once()
        mock_service_registry.shutdown_services.assert_awaited_once()
        mock_gpt_close.assert_awaited_once()
        mock_http_close.assert_awaited_once()
        assert not bootstrapper.is_running

    @pytest.mark.asyncio
    async def test_shutdown_application_registry_failure(self, bootstrapper: ApplicationBootstrapper) -> None:
        bootstrapper._running = True
        mock_bot_application = AsyncMock()
        mock_service_registry = Mock(spec=ServiceRegistry)
        mock_service_registry.shutdown_services = AsyncMock(side_effect=Exception("Registry shutdown failed"))
        mock_service_registry.is_registered.return_value = False
        bootstrapper.bot_application = mock_bot_application
        bootstrapper.service_registry = mock_service_registry

        with (
            patch("modules.application_bootstrapper.close_gpt_client", new=AsyncMock()) as mock_gpt_close,
            patch("modules.application_bootstrapper.close_http_client", new=AsyncMock()) as mock_http_close,
            patch("modules.application_bootstrapper.shutdown_logging", new=AsyncMock()),
        ):
            await bootstrapper.shutdown_application()

        mock_bot_application.shutdown.assert_awaited_once()
        mock_service_registry.shutdown_services.assert_awaited_once()
        mock_gpt_close.assert_awaited_once()
        mock_http_close.assert_awaited_once()
        assert not bootstrapper.is_running

    def test_is_running_property(self, bootstrapper: ApplicationBootstrapper) -> None:
        assert not bootstrapper.is_running
        bootstrapper._running = True
        assert bootstrapper.is_running
        bootstrapper._running = False
        assert not bootstrapper.is_running

    @pytest.mark.asyncio
    async def test_wait_for_shutdown(self, bootstrapper: ApplicationBootstrapper) -> None:
        wait_task = asyncio.create_task(bootstrapper.wait_for_shutdown())
        await asyncio.sleep(0.01)
        assert not wait_task.done()
        bootstrapper._shutdown_event.set()
        await wait_task
        assert wait_task.done()
