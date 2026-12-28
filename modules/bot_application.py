"""
Bot Application Orchestrator

Manages the Telegram bot application lifecycle: building the PTB Application,
initializing services, registering handlers and scheduled jobs, polling with
recovery, and shutting down cleanly.
"""

import asyncio
import logging
import os
from datetime import datetime
from datetime import time as dt_time
from enum import Enum
from typing import Any

from telegram import Bot, Update
from telegram.ext import Application, ApplicationBuilder

from modules.const import KYIV_TZ, Config
from modules.service_registry import ServiceInterface, ServiceRegistry
from modules.telegram_files import local_bot_api_url

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
# Docker Compose allows 10 seconds for the whole process; leave time for other services.
SHUTDOWN_STEP_TIMEOUT = 1.0


class ApplicationState(Enum):
    """Application lifecycle states."""

    UNINITIALIZED = "uninitialized"
    INITIALIZING = "initializing"
    INITIALIZED = "initialized"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"


class BotApplication(ServiceInterface):
    """Main bot application orchestrator."""

    def __init__(self, service_registry: ServiceRegistry):
        self.service_registry = service_registry
        self.telegram_app: Application[Any, Any, Any, Any, Any, Any] | None = None
        self.bot: Bot | None = None
        self._shutdown_event = asyncio.Event()
        self._state = ApplicationState.UNINITIALIZED
        self._initialization_errors: list[str] = []
        self._recovery_attempts: dict[str, int] = {}
        self._max_recovery_attempts = 3
        self._shutting_down = False
        self._shutdown_notification_sent = False
        self._error_channel_available: bool = bool(Config.ERROR_CHANNEL_ID)

    async def initialize(self) -> None:
        """Initialize the bot application and all registered services."""
        if self._state != ApplicationState.UNINITIALIZED:
            logger.warning(f"Application already initialized (state: {self._state.value})")
            return

        self._state = ApplicationState.INITIALIZING
        logger.info("Initializing Bot Application...")

        try:
            await self._validate_configuration()
            await self._create_telegram_application()
            await self._register_core_instances()
            await self.service_registry.initialize_services()
            await self._register_specialized_handlers()

            self._state = ApplicationState.INITIALIZED
            logger.info("Bot Application initialized successfully")

        except Exception as e:
            self._state = ApplicationState.ERROR
            self._initialization_errors.append(str(e))
            logger.error(f"Failed to initialize Bot Application: {e}")
            await self._cleanup_partial_initialization()
            raise

    async def start(self) -> None:
        """Start the bot application and begin polling."""
        if self._state == ApplicationState.RUNNING:
            logger.warning("Bot Application is already running")
            return

        if self._state not in (ApplicationState.INITIALIZED, ApplicationState.UNINITIALIZED):
            raise RuntimeError(f"Cannot start application in state: {self._state.value}")

        if self._state == ApplicationState.UNINITIALIZED:
            if self.telegram_app and self.bot:
                self._state = ApplicationState.INITIALIZED
            else:
                await self.initialize()

        self._state = ApplicationState.STARTING
        logger.info("Starting Bot Application...")

        try:
            # Initialize Telegram error handler for error notifications
            if Config.ERROR_CHANNEL_ID and self.bot:
                from modules.logger import init_telegram_error_handler

                try:
                    channel_id = (
                        Config.ERROR_CHANNEL_ID.split(":")[0]
                        if ":" in Config.ERROR_CHANNEL_ID
                        else Config.ERROR_CHANNEL_ID
                    )
                    try:
                        await self.bot.get_chat(chat_id=channel_id)
                        await init_telegram_error_handler(self.bot, Config.ERROR_CHANNEL_ID)
                        self._error_channel_available = True
                        logger.info("Telegram error handler initialized successfully")
                    except Exception as channel_error:
                        logger.warning(
                            f"Cannot access error channel {channel_id}: {channel_error}. Disabling error notifications."
                        )
                        self._error_channel_available = False
                except Exception as e:
                    logger.error(f"Failed to initialize Telegram error handler: {e}")

            await self._send_startup_notification()

            self._state = ApplicationState.RUNNING
            await self._start_polling_with_recovery()

        except Exception as e:
            self._state = ApplicationState.ERROR
            logger.error(f"Error during bot startup: {e}")
            raise

    async def shutdown(self) -> None:
        """Shutdown the bot application gracefully."""
        if self._state in (ApplicationState.STOPPED, ApplicationState.UNINITIALIZED):
            logger.info("Bot Application is not running")
            return

        if self._shutting_down:
            logger.info("Bot Application shutdown already in progress")
            return

        self._shutting_down = True
        self._state = ApplicationState.STOPPING
        logger.info("Shutting down Bot Application...")

        try:
            await self._send_shutdown_notification()
            await self._stop_polling_gracefully()
            self._recovery_attempts.clear()
            self._state = ApplicationState.STOPPED
            logger.info("Bot Application shutdown completed")
        except Exception as e:
            self._state = ApplicationState.ERROR
            logger.error(f"Error during shutdown: {e}")
        finally:
            self._shutting_down = False

    async def _validate_configuration(self) -> None:
        """Validate required application configuration."""
        if not Config.TELEGRAM_BOT_TOKEN:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set")
        if not Config.ERROR_CHANNEL_ID:
            logger.warning("ERROR_CHANNEL_ID is not set - notifications will be disabled")

    async def _create_telegram_application(self) -> None:
        """Create and configure the python-telegram-bot Application."""
        try:
            read_timeout = float(os.getenv("TELEGRAM_READ_TIMEOUT", DEFAULT_TIMEOUT * 2))
            write_timeout = float(os.getenv("TELEGRAM_WRITE_TIMEOUT", DEFAULT_TIMEOUT * 2))
            connect_timeout = float(os.getenv("TELEGRAM_CONNECT_TIMEOUT", DEFAULT_TIMEOUT))
            pool_size = int(os.getenv("TELEGRAM_POOL_SIZE", "20"))
            concurrent_updates = int(os.getenv("TELEGRAM_CONCURRENT_UPDATES", "5"))

            logger.info(
                f"Creating Telegram application with timeouts: read={read_timeout}s, "
                f"write={write_timeout}s, connect={connect_timeout}s, "
                f"pool_size={pool_size}, concurrent_updates={concurrent_updates}"
            )

            builder = ApplicationBuilder().token(Config.TELEGRAM_BOT_TOKEN)
            builder = builder.concurrent_updates(concurrent_updates)

            # Optional local Bot API server (docs/LOCAL_BOT_API.md)
            local_api_url = local_bot_api_url()
            if local_api_url:
                builder = (
                    builder.base_url(f"{local_api_url}/bot").base_file_url(f"{local_api_url}/file/bot").local_mode(True)
                )
                logger.info(f"Using local Telegram Bot API server at {local_api_url}")

            try:
                from telegram.request import HTTPXRequest

                custom_request = HTTPXRequest(
                    connection_pool_size=pool_size,
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                    write_timeout=write_timeout,
                    pool_timeout=connect_timeout,
                )
                builder = builder.request(custom_request)
            except (ImportError, AttributeError, TypeError) as e:
                logger.warning(f"Could not configure custom HTTPXRequest ({e}), using builder timeout methods")
                builder = builder.read_timeout(read_timeout)
                builder = builder.write_timeout(write_timeout)
                builder = builder.connection_pool_size(pool_size)

            self.telegram_app = builder.build()
            self.bot = self.telegram_app.bot
            logger.info("Telegram application created successfully")
        except Exception as e:
            error_msg = f"Failed to create Telegram application: {e}"
            self._initialization_errors.append(error_msg)
            raise RuntimeError(error_msg) from e

    async def _register_core_instances(self) -> None:
        """Register Telegram instances in the service registry and bot_data."""
        self.service_registry.register_instance("telegram_bot", self.bot)
        self.service_registry.register_instance("telegram_app", self.telegram_app)
        self.service_registry.register_instance("bot_application", self, manage_lifecycle=False)

        if self.telegram_app and hasattr(self.telegram_app, "bot_data"):
            try:
                self.telegram_app.bot_data["service_registry"] = self.service_registry
            except (TypeError, AttributeError):
                logger.warning("Could not store service registry in bot_data")

        logger.info("Core instances registered in service registry")

    async def _register_specialized_handlers(self) -> None:
        """Register all Telegram handlers, scheduled jobs, and privacy cache."""
        try:
            handler_registry = self.service_registry.get_service("handler_registry")
            await handler_registry.register_all_handlers(self.telegram_app)
            logger.info("All handlers registered successfully")
        except Exception as e:
            logger.error(f"Failed to register handlers: {e}")
            raise

        self._schedule_recap_job()
        self._schedule_chess_clock_job()
        self._schedule_follow_job()
        await self._load_privacy_settings()

    async def _load_privacy_settings(self) -> None:
        """Load /private settings into memory; retry every minute until it works."""
        from modules.privacy import load_privacy_settings

        if await load_privacy_settings():
            return
        job_queue = getattr(self.telegram_app, "job_queue", None)
        if job_queue is None:
            logger.warning("JobQueue is not available, private mode settings will not be retried")
            return

        async def _retry(context: Any) -> None:
            if await load_privacy_settings():
                context.job.schedule_removal()

        job_queue.run_repeating(_retry, interval=60, first=60, name="privacy_settings_load")

    def _schedule_recap_job(self) -> None:
        """Schedule the recurring daily-recap job."""
        try:
            from modules.recap import recap_tick

            job_queue = getattr(self.telegram_app, "job_queue", None)
            if job_queue is None:
                logger.warning("JobQueue is not available, daily recap will not run")
                return
            job_queue.run_repeating(recap_tick, interval=60, first=30, name="daily_recap")
            logger.info("Daily recap job scheduled")
        except Exception as e:
            logger.error(f"Failed to schedule daily recap job: {e}")

    def _schedule_chess_clock_job(self) -> None:
        """Schedule the chess clock: ends games whose time per move ran out, sends reminders."""
        from modules.handlers.chess_command import chess_clock_tick

        job_queue = getattr(self.telegram_app, "job_queue", None)
        if job_queue is None:
            logger.warning("JobQueue is not available, chess timeouts will only be settled when a board is opened")
            return
        job_queue.run_repeating(chess_clock_tick, interval=600, first=60, name="chess_clock")

    def _schedule_follow_job(self) -> None:
        """Schedule the checks of the topics chats asked to be kept posted on."""
        from modules.follow import FOLLOW_ENABLED, follow_tick

        if not FOLLOW_ENABLED:
            return
        job_queue = getattr(self.telegram_app, "job_queue", None)
        if job_queue is None:
            logger.warning("JobQueue is not available, followed topics will not be checked")
            return
        job_queue.run_repeating(follow_tick, interval=60, first=45, name="follow_topics")

    async def _cleanup_partial_initialization(self) -> None:
        """Clean up partial initialization on failure."""
        logger.info("Cleaning up partial initialization...")
        try:
            await self.service_registry.shutdown_services()
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")

    async def _start_polling_with_recovery(self) -> None:
        """Start Telegram application, publish command menu, schedule jobs, and poll."""
        self._state = ApplicationState.RUNNING
        if not self.telegram_app:
            raise RuntimeError("Telegram application is not initialized")

        try:
            await self.telegram_app.initialize()
            await self.telegram_app.start()

            from modules.bot_commands_menu import publish_command_menu

            await publish_command_menu(self.telegram_app.bot)

            # Schedule weekly report job (Saturday 23:00 Kyiv time)
            try:
                from modules.report_command import weekly_report_callback

                if self.telegram_app.job_queue:
                    self.telegram_app.job_queue.run_daily(
                        callback=weekly_report_callback,
                        time=dt_time(hour=23, minute=0, tzinfo=KYIV_TZ),
                        days=(6,),  # Saturday (0=Sun..6=Sat in python-telegram-bot v20+)
                        name="weekly_report",
                    )
                    logger.info("Weekly report job scheduled for Saturdays at 23:00 Kyiv time")
                else:
                    logger.warning("Job queue not available - weekly report not scheduled")
            except Exception as e:
                logger.error(f"Failed to schedule weekly report: {e}")

            await self.telegram_app.bot.delete_webhook(drop_pending_updates=False)

            if self.telegram_app.updater:
                await self.telegram_app.updater.start_polling(
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=True,
                    error_callback=_polling_error_callback,
                )
            logger.info("Telegram polling started successfully")
        except Exception as polling_error:
            logger.error(f"Polling failed: {polling_error}")
            await self._attempt_polling_recovery(polling_error)

    async def _attempt_polling_recovery(self, error: Exception) -> None:
        """Retry polling startup with linear backoff unless shutting down."""
        if self._state == ApplicationState.STOPPING:
            logger.info("Skipping polling recovery - application is shutting down")
            return

        recovery_key = "polling"
        attempts = self._recovery_attempts.get(recovery_key, 0)

        if attempts < self._max_recovery_attempts:
            self._recovery_attempts[recovery_key] = attempts + 1
            logger.info(f"Attempting polling recovery (attempt {attempts + 1}/{self._max_recovery_attempts})")
            await asyncio.sleep(5 * (attempts + 1))

            if self._state not in (ApplicationState.STOPPING, ApplicationState.STOPPED):
                try:
                    await self._start_polling_with_recovery()
                except Exception as retry_error:
                    logger.error(f"Recovery attempt failed: {retry_error}")
                    if attempts + 1 >= self._max_recovery_attempts:
                        raise RuntimeError("Maximum recovery attempts exceeded") from error
        else:
            raise RuntimeError("Maximum recovery attempts exceeded") from error

    async def _stop_polling_gracefully(self) -> None:
        """Stop updater, application, and shutdown PTB cleanly with timeouts."""
        if not self.telegram_app:
            return

        logger.info("Stopping Telegram application...")
        try:
            updater = getattr(self.telegram_app, "updater", None)
            if updater and updater.running:
                try:
                    await asyncio.wait_for(updater.stop(), timeout=SHUTDOWN_STEP_TIMEOUT)
                    logger.info("Telegram updater stopped")
                except TimeoutError:
                    logger.warning("Telegram updater stop timed out")

            if self.telegram_app.running:
                try:
                    await asyncio.wait_for(self.telegram_app.stop(), timeout=SHUTDOWN_STEP_TIMEOUT)
                    logger.info("Telegram application stopped")
                except TimeoutError:
                    logger.warning("Telegram application stop timed out")

            try:
                await asyncio.wait_for(self.telegram_app.shutdown(), timeout=SHUTDOWN_STEP_TIMEOUT)
                logger.info("Telegram application shutdown completed")
            except TimeoutError:
                logger.warning("Telegram application shutdown timed out")
        except Exception as e:
            logger.error(f"Error stopping Telegram application: {e}")

    async def _send_error_channel_message(self, text: str) -> None:
        """Send a MarkdownV2 status message to the configured error channel."""
        if not self._error_channel_available or not Config.ERROR_CHANNEL_ID or not self.bot:
            return
        if ":" in Config.ERROR_CHANNEL_ID:
            channel_id, topic_id = Config.ERROR_CHANNEL_ID.split(":", 1)
            await self.bot.send_message(
                chat_id=channel_id,
                text=text,
                parse_mode="MarkdownV2",
                message_thread_id=int(topic_id),
            )
        else:
            await self.bot.send_message(
                chat_id=Config.ERROR_CHANNEL_ID,
                text=text,
                parse_mode="MarkdownV2",
            )

    async def _send_startup_notification(self) -> None:
        """Send startup notification to the error channel."""
        try:
            if not self._error_channel_available or not Config.ERROR_CHANNEL_ID or not self.bot:
                return

            startup_time = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
            services = self.service_registry.get_registered_services()
            startup_message = (
                "🚀 *Bot Started Successfully*\n\n"
                f"*Time:* `{startup_time}`\n"
                f"*Status:* `Online`\n"
                f"*Services:* `{len(services)}`"
            )
            await self._send_error_channel_message(startup_message)
        except Exception as e:
            logger.error(f"Failed to send startup notification: {e}")

    async def _send_shutdown_notification(self) -> None:
        """Send shutdown notification to the error channel."""
        try:
            if not self._error_channel_available or not Config.ERROR_CHANNEL_ID or not self.bot:
                return
            if self._shutdown_notification_sent:
                return
            self._shutdown_notification_sent = True

            shutdown_time = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
            shutdown_message = f"🛑 *Bot Shutdown*\n\n*Time:* `{shutdown_time}`\n*Status:* `Offline`"
            if self._initialization_errors:
                shutdown_message += f"\n*Errors:* `{len(self._initialization_errors)}`"

            await self._send_error_channel_message(shutdown_message)
        except Exception as e:
            logger.error(f"Failed to send shutdown notification: {e}")

    @property
    def _running(self) -> bool:
        """Backward compatibility property for _running."""
        return self._state == ApplicationState.RUNNING

    @_running.setter
    def _running(self, value: bool) -> None:
        """Backward compatibility setter for _running."""
        self._state = ApplicationState.RUNNING if value else ApplicationState.STOPPED

    @property
    def is_running(self) -> bool:
        """Check if the bot application is running."""
        return self._state == ApplicationState.RUNNING

    @property
    def state(self) -> ApplicationState:
        """Get the current application state."""
        return self._state

    @property
    def initialization_errors(self) -> list[str]:
        """Get any initialization errors that occurred."""
        return self._initialization_errors.copy()


def _polling_error_callback(error: Exception) -> None:
    """Log getUpdates failures concisely; PTB keeps retrying on its own."""
    from telegram.error import BadRequest, Conflict, NetworkError

    if isinstance(error, Conflict):
        logger.error(
            "Telegram polling conflict: another process is polling with this bot token "
            "(local run or overlapping container?). Polling retries automatically. %s",
            error,
        )
    elif isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        logger.warning("Transient error while polling Telegram: %s", error)
    else:
        logger.error("Exception happened while polling for updates: %s", error, exc_info=error)
