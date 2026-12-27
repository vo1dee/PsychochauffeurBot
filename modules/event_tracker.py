"""
Lightweight event tracking for bot actions (url_modification, video_download).
"""

from telegram import MessageReactionUpdated, ReactionTypeEmoji

from modules.logger import error_logger


async def record_bot_event(event_type: str, chat_id: int, user_id: int | None = None) -> None:
    """
    Record a bot event to the bot_events table.

    Args:
        event_type: Event type string ('url_modification' or 'video_download')
        chat_id: Telegram chat ID
        user_id: Telegram user ID (optional)
    """
    try:
        from modules.database import Database

        await Database.record_bot_event(event_type, chat_id, user_id)
    except Exception as e:
        error_logger.debug(f"Failed to record bot event '{event_type}': {e}")


async def record_message_reactions(reaction: MessageReactionUpdated) -> None:
    """Store who currently reacts to a message and how, for the recap's key moments."""
    # Anonymous admins and channels react as a chat instead of a user.
    actor = reaction.user or reaction.actor_chat
    if actor is None:
        return
    try:
        from modules.database import Database

        # Custom emoji count too, but have no plain-text form to show.
        emojis = " ".join(r.emoji for r in reaction.new_reaction if isinstance(r, ReactionTypeEmoji))
        await Database.save_message_reactions(
            reaction.chat.id, reaction.message_id, actor.id, len(reaction.new_reaction), emojis, reaction.date
        )
    except Exception as e:
        error_logger.warning(f"Failed to record message reactions: {e}")
