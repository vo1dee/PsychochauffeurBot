"""
Handler Registry

This module manages the registration and organization of all bot handlers
including commands, message handlers, and callback handlers.
"""

import logging
from typing import Optional, Any

from telegram import Update
from telegram.ext import Application, CallbackContext, filters
from telegram.constants import ChatAction

from modules.service_registry import ServiceInterface
from modules.command_processor import CommandProcessor

logger = logging.getLogger(__name__)


class HandlerRegistry(ServiceInterface):
    """
    Central registry for all bot handlers.

    Coordinates the registration of commands, message handlers,
    and callback handlers with the Telegram application.
    """

    def __init__(
        self,
        command_processor: CommandProcessor,
        service_registry: Optional[Any] = None,
    ):
        self.command_processor = command_processor
        self.service_registry = service_registry
        self._registered = False

    async def initialize(self) -> None:
        """Initialize the handler registry."""
        await self._register_all_commands()
        logger.info("Handler Registry initialized")

    async def shutdown(self) -> None:
        """Shutdown the handler registry."""
        logger.info("Handler Registry shutdown")

    async def register_all_handlers(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Register all handlers with the Telegram application."""
        if self._registered:
            logger.warning(
                "Handlers already registered - skipping duplicate registration"
            )
            return

        logger.info("Starting handler registration process...")

        # Runs first for every update so all logs raised while handling it carry
        # the chat/user/message context (group -100 precedes all other groups).
        self._register_log_context(application)

        # Register message handlers first (group 0)
        await self._register_message_handlers(application)

        # Register command handlers
        await self._register_command_handlers(application)

        # Register callback handlers
        await self._register_callback_handlers(application)

        # Register video handlers (group 1)
        await self._register_video_handlers(application)

        self._registered = True

        # Log handler count for diagnostics
        try:
            handler_count = len(application.handlers[0]) if application.handlers else 0
            logger.info(
                f"All handlers registered with Telegram application (total handlers in group 0: {handler_count})"
            )
        except (AttributeError, KeyError, IndexError):
            logger.info("All handlers registered with Telegram application")

    async def _register_all_commands(self) -> None:
        """Register all command handlers with the command processor."""
        # Import handler functions
        from modules.handlers.basic_commands import (
            start_command,
            ping_command,
            help_command,
        )
        from modules.handlers.gpt_commands import (
            ask_gpt_command,
            analyze_command,
        )
        from modules.handlers.tldr_command import tldr_command
        from modules.stats_command import mystats_command
        from modules.handlers.utility_commands import (
            cat_command,
            screenshot_command,
            count_command,
            missing_command,
            report_command,
            stats_command,
            nasa_command,
        )
        from modules.handlers.song_command import song_command, short_command
        from modules.handlers.webapp_command import webapp_command
        from modules.handlers.admin_commands import mute_command, unmute_command
        from modules.handlers.speech_commands import speech_command
        from modules.handlers.random_commands import random_command
        from modules.handlers.reaction_commands import reaction_command
        from modules.handlers.recap_commands import recap_command
        from modules.handlers.privacy_commands import private_command
        from modules.handlers.message_handlers import (
            handle_message,
            handle_sticker,
            handle_location,
            handle_voice_or_video_note,
        )
        from modules.handlers.group_handlers import handle_member_left

        # Old callback handlers removed - using service-based approach

        # Register basic commands
        self.command_processor.register_text_command(
            "start", start_command, "Start the bot and show welcome message"
        )
        self.command_processor.register_text_command(
            "help", help_command, "Show help information"
        )
        self.command_processor.register_text_command(
            "ping", ping_command, "Test bot responsiveness"
        )

        # Register GPT commands
        self.command_processor.register_text_command(
            "ask", ask_gpt_command, "Ask GPT a question"
        )
        self.command_processor.register_text_command(
            "analyze", analyze_command, "Analyze text with GPT"
        )
        self.command_processor.register_text_command(
            "tldr", tldr_command, "Summarize a message or URL"
        )
        self.command_processor.register_text_command(
            "mystats", mystats_command, "Show your usage statistics"
        )

        # Register utility commands
        self.command_processor.register_text_command(
            "cat", cat_command, "Get a random cat photo", chat_action=ChatAction.UPLOAD_PHOTO
        )
        self.command_processor.register_text_command(
            "flares", screenshot_command, "Get solar flares screenshot", chat_action=ChatAction.UPLOAD_PHOTO
        )
        self.command_processor.register_text_command(
            "count", count_command, "Count messages in chat"
        )
        self.command_processor.register_text_command(
            "missing", missing_command, "Show missing features"
        )
        self.command_processor.register_text_command(
            "webapp",
            webapp_command,
            "Open the demo weather Web App",
            chat_action=None,
        )
        self.command_processor.register_text_command(
            "song",
            song_command,
            "Download YouTube video as MP3",
            chat_action=None,
        )
        self.command_processor.register_text_command(
            "short",
            short_command,
            "Download YouTube Shorts as video",
            chat_action=None,
        )

        # Report command
        self.command_processor.register_text_command(
            "report", report_command, "Generate usage analytics report"
        )

        # Stats command
        self.command_processor.register_text_command(
            "stats", stats_command, "Show chat statistics"
        )

        # NASA APOD command
        self.command_processor.register_text_command(
            "nasa", nasa_command, "NASA Astronomy Picture of the Day", chat_action=ChatAction.UPLOAD_PHOTO
        )

        # Register admin commands
        self.command_processor.register_text_command(
            "mute",
            mute_command,
            "Mute a user for specified time",
            admin_only=True,
            group_only=True,
        )
        self.command_processor.register_text_command(
            "unmute", unmute_command, "Unmute a user", admin_only=True, group_only=True
        )

        # Register speech commands
        self.command_processor.register_text_command(
            "speech", speech_command, "Toggle speech recognition", admin_only=True
        )

        # Register random response commands
        self.command_processor.register_text_command(
            "random", random_command, "Toggle random responses", admin_only=True
        )

        # Register reaction commands
        self.command_processor.register_text_command(
            "reaction", reaction_command, "Toggle emoji reactions", admin_only=True
        )

        # Register daily recap command (admin-only, off by default in every chat)
        self.command_processor.register_text_command(
            "recap", recap_command, "Toggle daily chat recap", admin_only=True
        )

        # Private mode: anyone toggles it for themselves, admins for the whole chat
        # (admin gating for "all" is done inside the handler)
        self.command_processor.register_text_command(
            "private", private_command, "Hide your nickname in bot replies"
        )

        # Register config menu commands (/settings is an alias of /config;
        # admin gating is chat-type aware and done inside the handler)
        from modules.handlers.config_commands import config_command

        self.command_processor.register_text_command(
            "config", config_command, "Налаштування бота для цього чату"
        )
        self.command_processor.register_text_command(
            "settings", config_command, "Alias for /config"
        )

        # Register weather and geomagnetic commands using service registry
        if self.service_registry:
            try:
                weather_handler = self.service_registry.get_service("weather_handler")
                self.command_processor.register_text_command(
                    "weather", weather_handler, "Get weather information"
                )
            except Exception as e:
                logger.warning(f"Weather handler not available: {e}")

            try:
                geomagnetic_handler = self.service_registry.get_service(
                    "geomagnetic_handler"
                )
                self.command_processor.register_text_command(
                    "gm", geomagnetic_handler, "Get geomagnetic activity"
                )
            except Exception as e:
                logger.warning(f"Geomagnetic handler not available: {e}")

        else:
            logger.warning(
                "Service registry not available, skipping service-based command registration"
            )

        # Register message handlers
        self.command_processor.register_message_handler(
            "text_messages",
            handle_message,
            filters.TEXT & ~filters.COMMAND,
            "Handle text messages",
            chat_action=None,
        )
        self.command_processor.register_message_handler(
            "sticker_messages",
            handle_sticker,
            filters.Sticker.ALL,
            "Handle sticker messages",
            chat_action=None,
        )
        self.command_processor.register_message_handler(
            "location_messages",
            handle_location,
            filters.LOCATION,
            "Handle location messages",
        )
        self.command_processor.register_message_handler(
            "voice_messages",
            handle_voice_or_video_note,
            filters.VOICE | filters.VIDEO_NOTE,
            "Handle voice and video note messages",
        )
        self.command_processor.register_message_handler(
            "member_left_messages",
            handle_member_left,
            filters.StatusUpdate.LEFT_CHAT_MEMBER,
            "Handle member left group messages",
            chat_action=None,
        )

        # Register callback handlers using service-based approach
        if self.service_registry:
            try:
                logger.info("Registering service-based callback handlers...")

                # Create a bridge function that uses the callback handler service
                async def service_based_callback_handler(
                    update: Update, context: CallbackContext[Any, Any, Any, Any]
                ) -> None:
                    """Bridge function to route callbacks through the callback handler service."""
                    try:
                        callback_handler_service = (
                            self.service_registry.get_service(
                                "callback_handler_service"
                            )
                            if self.service_registry
                            else None
                        )
                        if callback_handler_service:
                            await callback_handler_service.handle_callback_query(
                                update, context
                            )
                    except Exception as e:
                        logger.error(
                            f"Error in service-based callback handler: {e}",
                            exc_info=True,
                        )
                        # Send error response
                        if update.callback_query:
                            await update.callback_query.answer()
                            await update.callback_query.edit_message_text(
                                f"❌ Callback processing error: {str(e)}"
                            )

                self.command_processor.register_callback_handler(
                    "service_based_callbacks",
                    service_based_callback_handler,
                    description="Handle all callbacks through callback handler service",
                )
                logger.info("Service-based callback handlers registered successfully")

            except Exception as e:
                logger.error(
                    f"Failed to register service-based callback handler: {e}",
                    exc_info=True,
                )
                raise RuntimeError(f"Cannot register callback handlers: {e}")
        else:
            logger.error(
                "No service registry available - cannot register callback handlers"
            )
            raise RuntimeError("Service registry is required for callback handling")

    def _register_log_context(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Tag every update with log context and report unhandled handler errors."""
        from telegram.ext import TypeHandler
        from modules.logger import set_log_context_from_update

        async def _set_context(update: object, context: CallbackContext) -> None:
            set_log_context_from_update(update)

        application.add_handler(TypeHandler(Update, _set_context), group=-100)
        application.add_error_handler(_log_unhandled_error)

    async def _register_message_handlers(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Register message handlers."""
        # Setup message logging handler first
        from modules.message_handler import setup_message_handlers

        setup_message_handlers(application)

        # Register reaction update handler (requires PTB >= 21.0)
        from telegram.ext import MessageReactionHandler
        from modules.handlers.reaction_update_handler import handle_reaction_update
        application.add_handler(MessageReactionHandler(handle_reaction_update))

    async def _register_command_handlers(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Register command handlers."""
        handlers = self.command_processor.get_telegram_handlers()
        for handler in handlers:
            application.add_handler(handler)
        logger.info(f"Registered {len(handlers)} command handlers")

    async def _register_callback_handlers(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Register callback handlers."""
        # Callback handlers are already included in command processor handlers
        pass

    async def _register_video_handlers(
        self, application: Application[Any, Any, Any, Any, Any, Any]
    ) -> None:
        """Register video download handlers."""
        from modules.video_downloader import setup_video_handlers
        from modules.url_processor import extract_urls

        # Get config manager from service registry
        config_manager = None
        if self.service_registry:
            try:
                config_manager = self.service_registry.get_service("config_manager")
            except Exception as e:
                logger.warning(f"Config manager not available for video handlers: {e}")

        setup_video_handlers(
            application, extract_urls_func=extract_urls, config_manager=config_manager
        )


async def _log_unhandled_error(update: object, context: CallbackContext) -> None:
    """Application-level error handler: log with the originating chat/message context."""
    from telegram.error import Conflict, NetworkError, BadRequest
    from modules.logger import build_log_context_from_update

    error = context.error
    extra = build_log_context_from_update(update) if isinstance(update, Update) else {}
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        # Transient Telegram connectivity; PTB retries polling itself.
        logger.warning("Transient Telegram network error: %s", error, extra=extra)
        return
    if isinstance(error, Conflict):
        logger.error(
            "Telegram polling conflict: another process is polling with this bot token "
            "(a local run or a second container?). %s", error, extra=extra,
        )
        return
    logging.getLogger("error").error(
        "Unhandled exception while handling update: %s", error,
        exc_info=error, extra=extra,
    )
