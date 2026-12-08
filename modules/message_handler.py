import json
import logging
from typing import Any

from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from .chat_streamer import chat_streamer
from .database import Database
from .logger import error_logger, general_logger
from .url_processor import send_aliexpress_sticker_if_needed

logger = logging.getLogger(__name__)


async def handle_message_logging(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle incoming messages, stream them to logs, trigger side-effects, and persist to DB."""
    try:
        if update.effective_chat:
            general_logger.info(f"Received message in chat {update.effective_chat.id}")
        else:
            general_logger.info("Received message in unknown chat")

        await chat_streamer.stream_message(update, context)

        if update.message:
            should_save = (
                update.message.text
                or update.message.caption
                or update.message.sticker
                or update.message.animation
                or (update.message.from_user and update.message.from_user.is_bot)
            )

            await send_aliexpress_sticker_if_needed(update.message, update.message.text)
            await _maybe_react_to_message(update, context)

            if should_save:
                general_logger.info(f"Attempting to save message: {update.message.text!r}")
                await Database.save_message(update.message)
                general_logger.info("Message saved to database")

    except Exception as e:
        error_logger.error(f"Error processing message: {str(e)}", exc_info=True)


def setup_message_handlers(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Register the group -1 non-blocking message logging handler."""
    if hasattr(application, '_message_logging_handler_set'):
        logger.warning("Message logging handler already registered, skipping duplicate registration")
        return

    application.add_handler(
        MessageHandler(filters.ALL, handle_message_logging, block=False),
        group=-1,
    )
    application._message_logging_handler_set = True


async def _maybe_react_to_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """React with emoji to messages matching configured usernames or keywords."""
    if not update.message or not update.effective_chat:
        return

    chat_id = str(update.effective_chat.id)
    chat_type = update.effective_chat.type

    service_registry = None
    if hasattr(context, 'application') and context.application and hasattr(context.application, 'bot_data'):
        app: Any = context.application
        if hasattr(app, 'bot_data'):
            service_registry = app.bot_data.get('service_registry')

    if not service_registry:
        return

    try:
        config_manager = service_registry.get_service('config_manager')
        chat_title = update.effective_chat.title if update.effective_chat else None
        config = await config_manager.get_config(chat_id, chat_type, chat_name=chat_title)
        reactions_config = config.get("config_modules", {}).get("reactions", {})
    except Exception as e:
        general_logger.warning(f"Could not check reaction config: {e}")
        return

    overrides = reactions_config.get("overrides", {})
    enabled = overrides.get("enabled", reactions_config.get("enabled", False))
    if not enabled:
        return

    target_usernames = [u.lower() for u in overrides.get("target_usernames", [])]
    trigger_keywords = [k.lower() for k in overrides.get("trigger_keywords", [])]
    emoji = overrides.get("emoji", "👀")

    from_user = update.message.from_user
    username_match = (
        from_user is not None
        and from_user.username is not None
        and from_user.username.lower() in target_usernames
    )

    keyword_match = False
    text = update.message.text or update.message.caption or ""
    if text and trigger_keywords:
        text_lower = text.lower()
        keyword_match = any(kw in text_lower for kw in trigger_keywords)

    if not username_match and not keyword_match:
        return

    try:
        await context.bot._post(
            "setMessageReaction",
            data={
                "chat_id": update.effective_chat.id,
                "message_id": update.message.message_id,
                "reaction": json.dumps([{"type": "emoji", "emoji": emoji}]),
            },
        )
    except Exception as e:
        general_logger.debug(f"Failed to set reaction: {e}")
