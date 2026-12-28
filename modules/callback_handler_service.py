"""
Callback Handler Service for centralized callback query processing.

Routes inline keyboard callbacks for config menus, weather cards, speech
recognition, language selection, song selection, TikTok post audio, and link
modification.
"""

import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from telegram import Update
from telegram.ext import CallbackContext

from modules.keyboards import BUTTONS_CONFIG, LANGUAGE_OPTIONS_CONFIG
from modules.logger import error_logger, general_logger
from modules.service_registry import ServiceInterface
from modules.speech_recognition_service import SpeechRecognitionService

service_logger = logging.getLogger("callback_handler_service")
service_logger.setLevel(logging.INFO)


class CallbackHandlerService(ServiceInterface):
    """Service for handling all callback query processing."""

    def __init__(
        self,
        speech_service: SpeechRecognitionService | None = None,
        service_registry: Any | None = None,
    ) -> None:
        self.speech_service = speech_service
        self.service_registry = service_registry
        self.callback_timestamps: dict[str, float] = {}
        self.callback_expiry_seconds = 3600  # 1 hour expiry for callbacks
        self.logger = logging.getLogger("callback_handler_service")

        # NOTE: "^cfg:", "^ch:" and "^fl:" must stay ahead of the link-modification catch-all,
        # which would otherwise swallow some cfg payloads.
        self._callback_handlers: dict[str, Callable[[Update, CallbackContext[Any, Any, Any, Any]], Awaitable[None]]] = {
            r"^cfg:": self._handle_config_callback,
            r"^ch:": self._handle_chess_callback,
            r"^wx:": self._handle_weather_callback,
            r"^fl:[scrl]:\d+$": self._handle_follow_callback,
            r"^speechrec_": self._handle_speech_recognition_callback,
            r"^lang_": self._handle_language_selection_callback,
            r"^test_callback$": self._handle_test_callback,
            r"^song_select:[a-zA-Z0-9_-]+$": self._handle_song_selection_callback,
            r"^sp_select:[A-Za-z0-9]+$": self._handle_song_selection_callback,
            r"^ttaudio:[0-9a-f]{8}$": self._handle_post_audio_callback,
            r"^[a-zA-Z_]+:[0-9a-f]+$": self._handle_link_modification_callback,
        }

    async def initialize(self) -> None:
        """Initialize the callback handler service."""
        self.logger.info("CallbackHandlerService initialized")

    async def shutdown(self) -> None:
        """Shutdown the service and cleanup resources."""
        self.callback_timestamps.clear()
        self.logger.info("CallbackHandlerService shutdown")

    async def handle_callback_query(self, update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
        """Main entry point for handling callback queries."""
        query = update.callback_query
        if not query:
            general_logger.warning("Received update without callback_query")
            return

        callback_data = query.data

        # /config, /weather, /chess and follow callbacks answer the query themselves with custom toasts.
        if not callback_data or not callback_data.startswith(("cfg:", "wx:", "ch:", "fl:")):
            await query.answer()

        if not callback_data:
            await self._send_error_response(query, "❌ Invalid callback data.")
            return

        general_logger.info(f"Processing callback: {callback_data}")

        try:
            self._cleanup_expired_callbacks()
            await self._route_callback(callback_data, update, context)
        except Exception as e:
            error_logger.error(f"Error processing callback {callback_data}: {e}", exc_info=True)
            await self._send_error_response(query, f"❌ Error processing callback: {str(e)}")

    async def _route_callback(
        self,
        callback_data: str,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Route callback to appropriate handler based on data pattern."""
        for pattern, handler in self._callback_handlers.items():
            if re.match(pattern, callback_data):
                await handler(update, context)
                return

        general_logger.warning(f"No handler found for callback data: {callback_data}")
        query = update.callback_query
        if query:
            await self._send_error_response(query, "❌ Unknown callback action.")

    async def _handle_config_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Delegate /config menu buttons to the config commands handler."""
        from modules.handlers.config_commands import handle_config_callback

        await handle_config_callback(update, context)

    async def _handle_chess_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Delegate /chess menu and challenge buttons."""
        from modules.handlers.chess_command import handle_chess_callback

        await handle_chess_callback(update, context)

    async def _handle_follow_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Delegate the stop/continue buttons of followed topics."""
        from modules.handlers.follow_commands import handle_follow_callback

        await handle_follow_callback(update, context)

    async def _handle_post_audio_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Send the background sound of a TikTok photo post."""
        video_downloader = context.bot_data.get("video_downloader")
        if video_downloader:
            await video_downloader.handle_post_audio_callback(update, context)

    async def _handle_weather_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Delegate /weather card buttons to the weather module."""
        from modules.weather import handle_weather_callback

        await handle_weather_callback(update, context)

    async def _handle_speech_recognition_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Handle speech recognition callbacks."""
        if not self.speech_service:
            query = update.callback_query
            if query:
                await self._send_error_response(query, "❌ Speech recognition service not available.")
            return

        await self.speech_service.process_speech_recognition(update, context)

    async def _handle_language_selection_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Handle language selection callbacks."""
        if not self.speech_service:
            query = update.callback_query
            if query:
                await self._send_error_response(query, "❌ Speech recognition service not available.")
            return

        await self.speech_service.handle_language_selection(update, context)

    async def _handle_test_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Handle test callbacks for debugging."""
        query = update.callback_query
        if query:
            await query.edit_message_text("✅ Test callback received and handled!")

    async def _handle_song_selection_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Delegate song selection buttons to song_command handler."""
        from modules.handlers.song_command import handle_song_selection_callback

        await handle_song_selection_callback(update, context)

    async def _handle_link_modification_callback(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
    ) -> None:
        """Handle link modification callbacks (from keyboards.py)."""
        query = update.callback_query
        if not query or not query.data:
            return

        callback_data = query.data
        if ":" not in callback_data:
            await self._send_error_response(query, "Invalid callback data.")
            return

        action, link_hash = callback_data.split(":", 1)

        valid_actions = {btn["action"] for btn in BUTTONS_CONFIG + LANGUAGE_OPTIONS_CONFIG}
        valid_actions.update({"download_video", "download_instagram_service"})

        if action not in valid_actions:
            await self._send_error_response(query, "Unknown action.")
            return

        if not re.fullmatch(r"[0-9a-f]{8}", link_hash):
            await self._send_error_response(query, "Invalid callback identifier.")
            return

        general_logger.info(f"Link modification callback - Action: {action}, Hash: {link_hash}")

        if not query.message or not hasattr(query.message, "chat_id"):
            return

        original_link = context.bot_data.get(link_hash)
        if not original_link:
            await self._send_error_response(
                query,
                "Sorry, this button has expired. Please generate a new link.",
            )
            return

        from modules.keyboards import button_callback

        await button_callback(update, context)

    def validate_callback_data(self, callback_data: str) -> tuple[bool, str | None]:
        """Validate callback data format and expiration."""
        if not callback_data:
            return False, "Empty callback data"

        if self._is_callback_expired(callback_data):
            return False, "Callback has expired"

        if callback_data.startswith("speechrec_"):
            if self.speech_service:
                return self.speech_service.validate_callback_data(callback_data)
            return False, "Speech service not available"

        if callback_data.startswith("lang_") and "|" in callback_data:
            if self.speech_service:
                return self.speech_service.validate_callback_data(callback_data)
            return False, "Speech service not available"

        if ":" in callback_data:
            action, link_hash = callback_data.split(":", 1)
            valid_actions = {btn["action"] for btn in BUTTONS_CONFIG + LANGUAGE_OPTIONS_CONFIG}
            valid_actions.update({"download_video", "download_instagram_service"})
            if action not in valid_actions:
                return False, f"Invalid action: {action}"
            if not re.fullmatch(r"[0-9a-f]{8}", link_hash):
                return False, "Invalid hash format"
            return True, None

        if callback_data == "test_callback":
            return True, None

        return False, "Unknown callback format"

    def register_callback_timestamp(self, callback_data: str) -> None:
        """Register timestamp for callback expiration tracking."""
        self.callback_timestamps[callback_data] = time.time()

    def _is_callback_expired(self, callback_data: str) -> bool:
        """Check if a callback has expired."""
        timestamp = self.callback_timestamps.get(callback_data)
        if not timestamp:
            return False
        return (time.time() - timestamp) > self.callback_expiry_seconds

    def _cleanup_expired_callbacks(self) -> None:
        """Clean up expired callback timestamps."""
        current_time = time.time()
        expired_keys = [
            key
            for key, timestamp in self.callback_timestamps.items()
            if (current_time - timestamp) > self.callback_expiry_seconds
        ]
        for key in expired_keys:
            del self.callback_timestamps[key]
        if expired_keys:
            general_logger.debug(f"Cleaned up {len(expired_keys)} expired callbacks")

    async def _send_error_response(self, query: Any, message: str) -> None:
        """Send error response to callback query."""
        try:
            if hasattr(query, "edit_message_text"):
                await query.edit_message_text(message)
            elif hasattr(query, "message") and hasattr(query.message, "edit_text"):
                await query.message.edit_text(message)
        except Exception as e:
            error_logger.error(f"Failed to send error response: {e}")

    def get_supported_callback_patterns(self) -> set[str]:
        """Get set of supported callback patterns."""
        return set(self._callback_handlers.keys())

    def set_speech_service(self, speech_service: SpeechRecognitionService) -> None:
        """Set the speech recognition service."""
        self.speech_service = speech_service
        self.logger.info("Speech service set for CallbackHandlerService")
