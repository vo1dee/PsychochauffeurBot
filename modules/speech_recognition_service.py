"""
Speech Recognition Service for voice and video note processing.

Handles voice/video-note button dispatch, language selection callbacks,
bounded file_id hash persistence, and Speechmatics transcription.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import aiofiles
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackContext

from config_v2.compat import CompatConfigManager as ConfigManager
from modules.keyboards import get_language_keyboard
from modules.logger import error_logger, general_logger
from modules.service_registry import ServiceInterface
from modules.speechmatics import (
    SpeechmaticsLanguageNotExpected,
    SpeechmaticsNoSpeechDetected,
    SpeechmaticsRussianDetected,
    transcribe_telegram_voice,
)

service_logger = logging.getLogger('speech_recognition_service')
service_logger.setLevel(logging.INFO)

MAX_HASH_MAP_ENTRIES = 2000


class SpeechRecognitionService(ServiceInterface):
    """Service for handling speech recognition functionality."""

    def __init__(self, config_manager: ConfigManager) -> None:
        self.config_manager = config_manager
        self.file_id_hash_map: OrderedDict[str, str] = OrderedDict()
        self._hash_map_timestamps: Dict[str, float] = {}
        self._cache_file = Path(__file__).parent.parent / "data" / "file_id_hash_map.json"
        self._cache_ttl = 7 * 24 * 3600  # 7 days
        self.logger = logging.getLogger('speech_recognition_service')

    async def initialize(self) -> None:
        """Load persisted file_id hash map from disk."""
        await self._load_hash_map()
        self.logger.info("SpeechRecognitionService initialized")

    async def shutdown(self) -> None:
        """Persist file_id hash map and clear in-memory caches."""
        try:
            await self._save_hash_map()
            self.file_id_hash_map.clear()
            self._hash_map_timestamps.clear()
            self.logger.info("SpeechRecognitionService shutdown")
        except Exception as e:
            self.logger.error(f"Error during SpeechRecognitionService shutdown: {e}", exc_info=True)

    async def handle_voice_message(
        self, update: Update, context: CallbackContext[Any, Any, Any, Any]
    ) -> None:
        """Handle voice message by sending speech recognition button."""
        async def _op() -> None:
            if not await self._should_process_speech(update):
                return
            if not update.message or not update.message.voice:
                return
            await self._send_speech_recognition_button(update, context, update.message.voice.file_id)

        try:
            await asyncio.wait_for(_op(), timeout=30.0)
        except asyncio.TimeoutError:
            error_logger.error("Timed out handling voice message")
        except Exception as e:
            error_logger.error(f"Error handling voice message: {e}", exc_info=True)

    async def handle_video_note(
        self, update: Update, context: CallbackContext[Any, Any, Any, Any]
    ) -> None:
        """Handle video note message by sending speech recognition button."""
        async def _op() -> None:
            if not await self._should_process_speech(update):
                return
            if not update.message or not update.message.video_note:
                return
            await self._send_speech_recognition_button(
                update, context, update.message.video_note.file_id
            )

        try:
            await asyncio.wait_for(_op(), timeout=30.0)
        except asyncio.TimeoutError:
            error_logger.error("Timed out handling video note")
        except Exception as e:
            error_logger.error(f"Error handling video note: {e}", exc_info=True)

    async def process_speech_recognition(
        self, update: Update, context: CallbackContext[Any, Any, Any, Any]
    ) -> None:
        """Process speech recognition callback from button press."""
        async def _op() -> None:
            query = update.callback_query
            if not query or not query.data:
                return

            await query.answer()

            if not query.data.startswith("speechrec_"):
                await query.edit_message_text(
                    "❌ Invalid callback data format. Please try again with a new voice message. "
                    "If the bot was restarted, old buttons will not work."
                )
                return

            file_hash = query.data[len("speechrec_"):]
            file_id = self.file_id_hash_map.get(file_hash)

            if not file_id:
                general_logger.debug(
                    f"speechrec_callback: file_hash '{file_hash}' not found in file_id_hash_map."
                )
                await query.edit_message_text(
                    "❌ This speech recognition button has expired or is invalid. "
                    "Please send a new voice message and use the new button. "
                    "If the bot was restarted, old buttons will not work."
                )
                return

            await query.edit_message_text("🔄 Recognizing speech, please wait...")

            try:
                transcript = await transcribe_telegram_voice(context.bot, file_id, language="auto")
                if update.effective_chat:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=f"🗣️ Recognized speech:\n{transcript}",
                    )
            except SpeechmaticsNoSpeechDetected:
                if update.effective_chat:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="❌ No speech was detected in the audio. Please try again with a clearer voice message.",
                    )
            except (SpeechmaticsLanguageNotExpected, SpeechmaticsRussianDetected):
                file_hash = hashlib.md5(file_id.encode()).hexdigest()[:16]
                self._store_hash_entry(file_hash, file_id)
                keyboard = get_language_keyboard(file_hash)
                if update.effective_chat:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="❌ Couldn't recognize the language. Please choose the correct language:",
                        reply_markup=keyboard,
                    )
            except Exception as e:
                error_logger.error(f"Speech recognition failed: {e}", exc_info=True)
                if update.effective_chat:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=f"❌ Speech recognition failed: {e}",
                    )

        try:
            await asyncio.wait_for(_op(), timeout=60.0)
        except asyncio.TimeoutError:
            error_logger.error("Speech recognition timed out after 60s")
            if update.effective_chat:
                try:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="❌ Speech recognition timed out. Please try again.",
                    )
                except Exception:
                    pass
        except Exception as e:
            error_logger.error(f"Error in process_speech_recognition: {e}", exc_info=True)

    async def handle_language_selection(
        self, update: Update, context: CallbackContext[Any, Any, Any, Any]
    ) -> None:
        """Handle language selection callback for speech recognition."""
        query = update.callback_query
        if not query or not query.data:
            return

        await query.answer()

        if query.data == "test_callback":
            await query.edit_message_text("✅ Test callback received and handled!")
            return

        if '|' not in query.data:
            general_logger.debug(f"Invalid callback data received: {query.data}")
            await query.edit_message_text("❌ Invalid callback data. Please try again.")
            return

        lang_code, file_hash = query.data.split('|', 1)
        lang_code = lang_code.replace('lang_', '')
        file_id = self.file_id_hash_map.get(file_hash)

        general_logger.debug(f"Language selection callback: {lang_code}, hash: {file_hash} -> {file_id}")

        if not file_id:
            general_logger.debug(
                f"Hash {file_hash} not found in file_id_hash_map. Callback data: {query.data}"
            )
            await query.edit_message_text("❌ This button has expired or is invalid. Please try again.")
            return

        await query.edit_message_text(f"🔄 Processing with {lang_code} language...", reply_markup=None)

        try:
            transcript = await transcribe_telegram_voice(context.bot, file_id, language=lang_code)
            await query.edit_message_text(f"🗣️ Recognized ({lang_code}):\n{transcript}")
        except (SpeechmaticsLanguageNotExpected, SpeechmaticsRussianDetected) as e:
            general_logger.debug(f"Speechmatics identified language not expected: {e}")
            file_hash = hashlib.md5(file_id.encode()).hexdigest()[:16]
            self._store_hash_entry(file_hash, file_id)
            keyboard = get_language_keyboard(file_hash)
            await query.edit_message_text(
                "❌ Couldn't recognize the language or it is not supported. Please choose another language:",
                reply_markup=keyboard,
            )
        except Exception as e:
            general_logger.debug(f"Error during manual language selection: {e}")
            await query.edit_message_text(f"❌ Speech recognition failed: {e}", reply_markup=None)

    async def get_speech_config(self, chat_id: str, chat_type: str) -> Optional[Dict[str, Any]]:
        """Get speech configuration for a chat."""
        config = await self.config_manager.get_config(
            chat_id=chat_id,
            chat_type=chat_type,
            module_name="speechmatics",
        )
        if not config:
            return None
        if isinstance(config, dict) and "config_modules" in config:
            speechmatics_config = config.get("config_modules", {}).get("speechmatics")
            return speechmatics_config if isinstance(speechmatics_config, dict) else None
        return config

    async def is_speech_enabled(self, chat_id: str, chat_type: str) -> bool:
        """Check if speech recognition is enabled for a chat."""
        speech_config = await self.get_speech_config(chat_id, chat_type)
        if not speech_config:
            return False

        overrides = speech_config.get("overrides", {})
        if isinstance(overrides, dict):
            nested_overrides = overrides.get("overrides", {})
            if isinstance(nested_overrides, dict) and "enabled" in nested_overrides:
                return bool(nested_overrides["enabled"])
            if "enabled" in overrides:
                return bool(overrides["enabled"])

        return bool(speech_config.get("enabled", False))

    def validate_callback_data(self, callback_data: str) -> Tuple[bool, Optional[str]]:
        """Validate speech recognition callback data."""
        if callback_data.startswith("speechrec_"):
            file_hash = callback_data[len("speechrec_"):]
            if file_hash in self.file_id_hash_map:
                return True, None
            return False, "Speech recognition button has expired"

        if callback_data.startswith("lang_") and '|' in callback_data:
            _, file_hash = callback_data.split('|', 1)
            if file_hash in self.file_id_hash_map:
                return True, None
            return False, "Language selection button has expired"

        return False, "Invalid callback data format"

    async def _should_process_speech(self, update: Update) -> bool:
        """Check if speech recognition should be processed for this update."""
        if not update.effective_chat:
            return False
        return await self.is_speech_enabled(str(update.effective_chat.id), update.effective_chat.type)

    async def _send_speech_recognition_button(
        self,
        update: Update,
        context: CallbackContext[Any, Any, Any, Any],
        file_id: str,
    ) -> None:
        """Send speech recognition button as reply to voice/video message."""
        if not update.message:
            return

        file_hash = hashlib.md5(file_id.encode()).hexdigest()[:16]
        self._store_hash_entry(file_hash, file_id)
        await self._save_hash_map()

        general_logger.debug(f"Added file_id_hash_map entry: {file_hash} -> {file_id}")

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎤 Recognize Speech", callback_data=f"speechrec_{file_hash}")]
        ])

        await update.message.reply_text(
            "Press the button to recognize speech in this voice or video message.",
            reply_markup=keyboard,
        )

    def _prune_hash_map(self, now: Optional[float] = None) -> None:
        """Drop expired entries and enforce MAX_HASH_MAP_ENTRIES cap."""
        now = now if now is not None else time.time()
        expired = [
            k for k, ts in self._hash_map_timestamps.items()
            if (now - ts) >= self._cache_ttl
        ]
        for k in expired:
            self.file_id_hash_map.pop(k, None)
            self._hash_map_timestamps.pop(k, None)

        while len(self.file_id_hash_map) > MAX_HASH_MAP_ENTRIES:
            oldest_key, _ = self.file_id_hash_map.popitem(last=False)
            self._hash_map_timestamps.pop(oldest_key, None)

    async def _load_hash_map(self) -> None:
        """Load persisted file_id_hash_map from disk."""
        if not self._cache_file.exists():
            return
        try:
            async with aiofiles.open(self._cache_file, 'r') as f:
                data = json.loads(await f.read())
            now = time.time()
            loaded = 0
            for file_hash, entry in data.items():
                ts = entry.get("ts", 0)
                if now - ts < self._cache_ttl:
                    self.file_id_hash_map[file_hash] = entry["file_id"]
                    self._hash_map_timestamps[file_hash] = ts
                    loaded += 1
            self._prune_hash_map(now)
            self.logger.info(
                f"Loaded {len(self.file_id_hash_map)} file_id_hash_map entries from disk "
                f"(skipped {len(data) - loaded} expired)"
            )
        except Exception as e:
            self.logger.warning(f"Failed to load file_id_hash_map from disk: {e}")

    async def _save_hash_map(self) -> None:
        """Persist file_id_hash_map to disk."""
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            self._prune_hash_map(now)
            data = {
                file_hash: {
                    "file_id": file_id,
                    "ts": self._hash_map_timestamps.get(file_hash, now),
                }
                for file_hash, file_id in self.file_id_hash_map.items()
            }
            async with aiofiles.open(self._cache_file, 'w') as f:
                await f.write(json.dumps(data))
            self.logger.info(f"Persisted {len(data)} file_id_hash_map entries to disk")
        except Exception as e:
            self.logger.warning(f"Failed to persist file_id_hash_map: {e}")

    def _store_hash_entry(self, file_hash: str, file_id: str) -> None:
        """Store a hash->file_id mapping with timestamp, pruning if over cap."""
        now = time.time()
        self.file_id_hash_map[file_hash] = file_id
        self.file_id_hash_map.move_to_end(file_hash)
        self._hash_map_timestamps[file_hash] = now
        self._prune_hash_map(now)
