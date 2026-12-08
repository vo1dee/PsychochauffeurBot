import logging

from telegram import Update
from telegram.ext import ContextTypes


class ChatStreamer:
    """Streams chat messages to the rotating chat logger."""

    def __init__(self) -> None:
        self._chat_logger = logging.getLogger('chat')
        self._original_handlers = self._chat_logger.handlers[:]

    async def stream_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log a Telegram update to the chat logger."""
        try:
            if update.effective_chat is None:
                return
            chat_id = str(update.effective_chat.id)
            chat_type = update.effective_chat.type
            chat_name = update.effective_chat.title or f"Private_{chat_id}"

            if update.effective_user is None:
                username = "Unknown"
            else:
                username = update.effective_user.username or f"ID:{update.effective_user.id}"

            log_context = {
                'chat_id': chat_id,
                'chat_type': chat_type,
                'chattitle': chat_name,
                'username': username,
            }

            if update.message:
                if update.message.text:
                    self._chat_logger.info(update.message.text, extra=log_context)
                elif update.message.sticker:
                    self._chat_logger.info(
                        f"[STICKER] {update.message.sticker.emoji or 'No emoji'}",
                        extra=log_context,
                    )
                elif update.message.photo:
                    self._chat_logger.info("[PHOTO]", extra=log_context)
                    if update.message.caption:
                        self._chat_logger.info(update.message.caption, extra=log_context)
                elif update.message.video:
                    self._chat_logger.info("[VIDEO]", extra=log_context)
                elif update.message.voice:
                    self._chat_logger.info("[VOICE]", extra=log_context)
                elif update.message.audio:
                    self._chat_logger.info("[AUDIO]", extra=log_context)
                elif update.message.animation:
                    self._chat_logger.info("[ANIMATION]", extra=log_context)
                elif update.message.document:
                    self._chat_logger.info(
                        f"[DOCUMENT] {update.message.document.file_name or 'Unnamed'}",
                        extra=log_context,
                    )
                else:
                    self._chat_logger.info("[OTHER MEDIA]", extra=log_context)
            else:
                self._chat_logger.info("[UNKNOWN MESSAGE TYPE]", extra=log_context)

        except (BrokenPipeError, OSError) as e:
            if getattr(e, 'errno', None) != 32:
                logging.debug(f"Error streaming message (non-critical): {e}")
        except Exception as e:
            logging.error(f"Error streaming message: {e}")

    async def close(self) -> None:
        """Close chat logger handlers and restore originals."""
        for handler in self._chat_logger.handlers[:]:
            handler.close()
            self._chat_logger.removeHandler(handler)
        for handler in self._original_handlers:
            self._chat_logger.addHandler(handler)


chat_streamer: ChatStreamer = ChatStreamer()
