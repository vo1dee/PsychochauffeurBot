"""
Speech recognition command handlers.

Contains handlers for speech-related functionality.
"""

import logging
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from config_v2.manager import telegram_actor
from config_v2.schema import SpeechmaticsConfig

# Service registry will be accessed through context

logger = logging.getLogger(__name__)


async def speech_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /speech command for speech recognition toggle."""
    if not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    if not update.effective_user:
        return
    args = context.args if hasattr(context, "args") else []

    # Get service registry from bot application
    service_registry = None
    if hasattr(context, "application") and context.application and hasattr(context.application, "bot_data"):
        # Type annotation to help mypy understand the context structure
        app: Any = context.application
        if hasattr(app, "bot_data"):
            service_registry = app.bot_data.get("service_registry")

    if not service_registry:
        logger.warning("Service registry not available in context")
        if update.message:
            await update.message.reply_text("❌ Service registry not available.")
        return

    # Get config manager service
    config_manager = service_registry.get_service("config_manager")

    speech_config = await get_speech_config(chat_id, config_manager)
    allow_all = speech_config.allow_all_users

    if not update.message:
        return

    if not allow_all and not await is_admin(update, context):
        await update.message.reply_text("❌ Only admins can use this command.")
        return

    if not args or args[0] not in ("on", "off"):
        await update.message.reply_text("Usage: /speech on|off")
        return

    enabled = args[0] == "on"

    await config_manager.set_leaf(
        chat_id,
        "speechmatics",
        "enabled",
        enabled,
        actor=telegram_actor(update.effective_user),
    )

    if update.message:
        await update.message.reply_text(f"Speech recognition {'enabled' if enabled else 'disabled'}.")


async def get_speech_config(chat_id: str, config_manager: Any) -> SpeechmaticsConfig:
    """Get typed speech configuration for a chat."""
    result: SpeechmaticsConfig = await config_manager.get_typed_config(chat_id, SpeechmaticsConfig)
    return result


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Check if user is admin."""
    chat = update.effective_chat
    user = update.effective_user

    if not chat or not user:
        return False

    if chat.type == "private":
        return True

    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in {"administrator", "creator"}
    except Exception as e:
        logger.warning(f"Failed to check admin status for user {user.id} in chat {chat.id}: {e}")
        return False
