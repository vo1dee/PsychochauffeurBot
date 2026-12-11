"""
Application Bootstrapper

Handles service wiring, lifecycle management, signal handling, and
startup/shutdown coordination for the bot application.
"""

import asyncio
import logging
import os
import signal
from typing import Any

from config_v2.manager import ConfigManager
from modules.bot_application import BotApplication
from modules.callback_handler_service import CallbackHandlerService
from modules.command_processor import CommandProcessor
from modules.database import Database
from modules.geomagnetic import GeomagneticCommandHandler
from modules.gpt import close_gpt_client
from modules.handler_registry import HandlerRegistry
from modules.http_client import close_http_client
from modules.logger import shutdown_logging
from modules.service_registry import ServiceInterface, ServiceRegistry
from modules.speech_recognition_service import SpeechRecognitionService
from modules.utils import MessageCounter, chat_history_manager
from modules.weather import WeatherCommandHandler

logger = logging.getLogger("application_bootstrapper")
logger.setLevel(logging.INFO)


class ApplicationBootstrapper:
    """Coordinates application startup, signal handling, and graceful shutdown."""

    def __init__(self) -> None:
        self.service_registry: ServiceRegistry | None = None
        self.bot_application: ServiceInterface | None = None
        self._shutdown_event = asyncio.Event()
        self._web_ui_task: asyncio.Task[Any] | None = None
        self._running = False
        self._shutting_down = False

    async def configure_services(self) -> ServiceRegistry:
        """Configure the service registry with all required services."""
        logger.info("Configuring services...")

        try:
            registry = ServiceRegistry()

            # Initialize SQLite-backed typed config manager directly
            cfg_manager = await ConfigManager.create()
            registry.register_instance("config_manager", cfg_manager)

            # Core services
            registry.register_singleton("database", Database)
            registry.register_instance("message_counter", MessageCounter())
            registry.register_instance("chat_history_manager", chat_history_manager)
            registry.register_instance("weather_handler", WeatherCommandHandler())
            registry.register_instance("geomagnetic_handler", GeomagneticCommandHandler())

            # Command & handler infrastructure
            command_processor = CommandProcessor()
            registry.register_instance("command_processor", command_processor)

            speech_service = SpeechRecognitionService(config_manager=cfg_manager)
            registry.register_instance("speech_recognition_service", speech_service)

            callback_service = CallbackHandlerService(
                speech_service=speech_service,
                service_registry=registry,
            )
            registry.register_instance("callback_handler_service", callback_service)

            handler_registry = HandlerRegistry(
                command_processor=command_processor,
                service_registry=registry,
            )
            registry.register_instance("handler_registry", handler_registry)

            # Application orchestrator
            bot_application = BotApplication(service_registry=registry)
            registry.register_instance("bot_application", bot_application, manage_lifecycle=False)

            logger.info("Services configured successfully")
            return registry

        except Exception as e:
            logger.error(f"Failed to configure services: {e}", exc_info=True)
            raise RuntimeError(f"Service configuration failed: {e}") from e

    async def start_application(self) -> None:
        """Start the application with signal handling and background services."""
        if self._running:
            logger.warning("Application is already running")
            return

        logger.info("Starting application...")

        try:
            self.service_registry = await self.configure_services()
            self.bot_application = self.service_registry.get_service("bot_application")

            self.setup_signal_handlers()

            await self.bot_application.initialize()
            self._running = True

            await self._start_config_web_ui()

            if hasattr(self.bot_application, "start"):
                await self.bot_application.start()
                logger.info("Application started successfully")
            else:
                logger.error("Bot application does not have a start method")

        except Exception as e:
            logger.error(f"Failed to start application: {e}")
            await self.shutdown_application()
            raise RuntimeError(f"Application startup failed: {e}") from e

    def setup_signal_handlers(self) -> None:
        """Register SIGINT and SIGTERM handlers for graceful shutdown."""
        loop = asyncio.get_running_loop()

        def signal_handler(signum: int, frame: Any) -> None:
            if signum == signal.SIGINT:
                signal_name = "SIGINT (Ctrl+C)"
            elif signum == signal.SIGTERM:
                signal_name = "SIGTERM"
            else:
                signal_name = f"Signal {signum}"

            logger.info(f"Received {signal_name}, initiating graceful shutdown...")
            loop.call_soon_threadsafe(self._shutdown_event.set)

        self._signal_handler_func = signal_handler
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        logger.info("Signal handlers configured for graceful shutdown")

    async def _start_config_web_ui(self) -> None:
        """Start the config web UI as a background task."""
        try:
            from config_v2.web import start_background

            port = int(os.getenv("CONFIG_WEB_PORT", "8080"))
            self._web_ui_task = await start_background(port=port)
        except Exception as e:
            logger.warning(f"Config web UI failed to start (non-critical): {e}")

    async def shutdown_application(self) -> None:
        """Shutdown the application gracefully with timeout protection."""
        if not self._running and not self.service_registry and not self.bot_application:
            logger.info("Application is not running, skipping shutdown")
            return

        if self._shutting_down:
            logger.info("Shutdown already in progress")
            return

        self._shutting_down = True
        logger.info("Starting graceful application shutdown...")
        shutdown_start_time = asyncio.get_running_loop().time()

        try:
            # Cancel config web UI task if running
            if self._web_ui_task and not self._web_ui_task.done():
                self._web_ui_task.cancel()
                try:
                    await asyncio.wait_for(self._web_ui_task, timeout=2.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
                except Exception as e:
                    logger.warning(f"Error stopping config web UI task: {e}")
                self._web_ui_task = None

            # Shutdown bot application first (stops polling & PTB application)
            if self.bot_application:
                try:
                    logger.info("Shutting down bot application...")
                    await asyncio.wait_for(self.bot_application.shutdown(), timeout=10.0)
                    logger.info("Bot application shutdown completed")
                except TimeoutError:
                    logger.warning("Bot application shutdown timed out")
                except Exception as e:
                    logger.error(f"Error shutting down bot application: {e}")

            # Shutdown remaining registered services
            if self.service_registry:
                try:
                    logger.info("Shutting down service registry...")
                    await asyncio.wait_for(self.service_registry.shutdown_services(), timeout=5.0)
                    logger.info("Service registry shutdown completed")
                except TimeoutError:
                    logger.warning("Service registry shutdown timed out")
                except Exception as e:
                    logger.error(f"Error shutting down service registry: {e}")

                # Close SQLite config database cleanly
                if self.service_registry.is_registered("config_manager"):
                    try:
                        config_manager = self.service_registry.get_service("config_manager")
                        if hasattr(config_manager, "close") and callable(config_manager.close):
                            await asyncio.wait_for(config_manager.close(), timeout=3.0)
                    except Exception as e:
                        logger.error(f"Error closing config manager: {e}")

            # Close GPT HTTP/2 client cleanly
            try:
                await asyncio.wait_for(close_gpt_client(), timeout=5.0)
            except Exception as e:
                logger.error(f"Error closing GPT client: {e}")

            # Close shared HTTP/2 connection pool cleanly
            try:
                await asyncio.wait_for(close_http_client(), timeout=5.0)
            except Exception as e:
                logger.error(f"Error closing shared HTTP client: {e}")

            # Close Telegram error handler and logging handlers cleanly
            try:
                await asyncio.wait_for(shutdown_logging(), timeout=5.0)
            except Exception as e:
                logger.error(f"Error shutting down logging: {e}")

            shutdown_duration = asyncio.get_running_loop().time() - shutdown_start_time
            logger.info(f"Application shutdown completed in {shutdown_duration:.2f}s")

        except Exception as e:
            shutdown_duration = asyncio.get_running_loop().time() - shutdown_start_time
            logger.error(f"Error during application shutdown after {shutdown_duration:.2f}s: {e}")
        finally:
            self._running = False
            self._shutting_down = False

    @property
    def is_running(self) -> bool:
        """Check if the application is currently running."""
        return self._running

    async def wait_for_shutdown(self) -> None:
        """Wait for shutdown signal."""
        await self._shutdown_event.wait()
