import random
import time
from typing import Any

from telegram import ChatPermissions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import CallbackContext
from telegram.helpers import mention_html

from config_v2.manager import get_config
from config_v2.schema import ChatBehaviorConfig
from modules import privacy
from modules.const import Stickers
from modules.logger import error_logger, general_logger

# Constants
RESTRICT_DURATION_RANGE = (1, 15)  # min and max minutes
# Telegram's own expiry is set this much later than the auto-unrestrict job. If both landed
# on the same second, the job would find the user already unrestricted and skip the notice.
# Telegram's expiry stays as a fallback in case the job is lost (e.g. bot restart).
UNRESTRICT_GRACE_SECONDS = 60


def cancel_unrestrict_jobs(context: CallbackContext[Any, Any, Any, Any], chat_id: int, user_id: int) -> None:
    """Cancel pending auto-unrestrict jobs for a user."""
    if context.job_queue:
        for job in context.job_queue.get_jobs_by_name(f"unrestrict_{chat_id}_{user_id}"):
            job.schedule_removal()


async def restrict_temporarily(
    context: CallbackContext[Any, Any, Any, Any], chat_id: int, user_id: int, user_name: str, minutes: int
) -> int:
    """Mute a user and schedule the auto-unrestrict job, replacing any earlier one.

    Returns Telegram's own expiry timestamp. Raises TelegramError if the restriction fails,
    in which case an earlier job is left in place.
    """
    until_date = int(time.time()) + minutes * 60 + UNRESTRICT_GRACE_SECONDS
    await context.bot.restrict_chat_member(
        chat_id=chat_id, user_id=user_id, permissions=ChatPermissions.no_permissions(), until_date=until_date
    )
    # Otherwise the job of an earlier, shorter mute would end this one too soon
    cancel_unrestrict_jobs(context, chat_id, user_id)
    if context.job_queue:
        context.job_queue.run_once(
            _unrestrict_user,
            when=minutes * 60,
            data={"chat_id": chat_id, "user_id": user_id, "user_name": user_name},
            name=f"unrestrict_{chat_id}_{user_id}",
        )
    return until_date


async def lift_restrictions(context: CallbackContext[Any, Any, Any, Any], chat_id: int, user_id: int) -> None:
    """Remove all restrictions from a user.

    Telegram only lifts a restriction fully when every permission is granted;
    the group's default permissions still apply.
    """
    await context.bot.restrict_chat_member(
        chat_id=chat_id, user_id=user_id, permissions=ChatPermissions.all_permissions()
    )


async def _unrestrict_user(context: CallbackContext[Any, Any, Any, Any]) -> None:
    """Job callback to unrestrict a user and notify them."""
    job = context.job
    if job is None or not isinstance(job.data, dict):
        return
    chat_id = job.data["chat_id"]
    user_id = job.data["user_id"]
    user_name = job.data.get("user_name", "User")

    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        if member.status != "restricted" or getattr(member, "can_send_messages", True):
            general_logger.info(
                f"User {user_id} in chat {chat_id} already unrestricted, skipping auto-unmute notification"
            )
            return
    except TelegramError as e:
        error_logger.error(f"Failed to check restriction status for user {user_id} in chat {chat_id}: {e}")
        return

    try:
        await lift_restrictions(context, chat_id, user_id)
        if privacy.is_private(user_id, chat_id):
            # Private mode (/private): no name or tag in the notice
            text = "🔓 Учасника розпсихопарковано. Можна знову писати."
        else:
            text = f"🔓 {mention_html(user_id, user_name)}, вас розпсихопаркували. Можете знову писати."
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)
        general_logger.info(f"Auto-unrestricted user {user_id} in chat {chat_id}")
    except TelegramError as e:
        error_logger.error(f"Failed to auto-unrestrict user {user_id} in chat {chat_id}: {e}")


async def restrict_user(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
    """
    Restricts a user's ability to send messages for a random duration, using chat_behavior config if present.
    """
    if not update.message:
        error_logger.error("No message found in update")
        return

    chat = update.effective_chat
    general_logger.info(
        f"[restrict_user] Called for chat_id={chat.id if chat else None}, chat_type={getattr(chat, 'type', None)}"
    )
    if not chat or chat.type != "supergroup":
        general_logger.info("[restrict_user] Not a supergroup or chat missing, returning early.")
        await update.message.reply_text("This command is only available in supergroups.")
        return

    user = update.message.from_user
    if user and update.message.sticker:
        general_logger.info(
            f"[restrict_user] User: {user.id if user else None}, sticker.file_id={update.message.sticker.file_id}, sticker.file_unique_id={update.message.sticker.file_unique_id}"
        )
    else:
        general_logger.info(f"[restrict_user] User: {user.id if user else None}")
    if not user:
        error_logger.error("No user found in update")
        return

    # --- Load chat_behavior config ---
    chat_id = str(chat.id)
    try:
        cb_cfg = await get_config(chat_id, ChatBehaviorConfig)
        restrictions_enabled = cb_cfg.restrictions_enabled
        restriction_sticker_unique_id = cb_cfg.restriction_sticker_unique_id or None
        general_logger.info(
            f"[restrict_user] restrictions_enabled={restrictions_enabled}, restriction_sticker_unique_id={restriction_sticker_unique_id}"
        )
    except Exception as e:
        error_logger.error(f"Failed to load chat_behavior config: {e}")
        restrictions_enabled = True
        restriction_sticker_unique_id = None

    if not restrictions_enabled:
        general_logger.info(f"[restrict_user] Restrictions are disabled for chat {chat_id}, returning early.")
        return

    try:
        # Check if user is admin
        chat_member = await context.bot.get_chat_member(chat.id, user.id)
        general_logger.info(f"[restrict_user] chat_member.status={chat_member.status}")
        if chat_member.status in {"administrator", "creator"}:
            general_logger.info(f"[restrict_user] Cannot restrict admin/owner {user.id}, returning early.")
            return

        # Set up restriction
        restrict_duration = random.randint(*RESTRICT_DURATION_RANGE)
        general_logger.info(f"Attempting to restrict user {user.id} in chat {chat.id} for {restrict_duration} min")
        try:
            until_date = await restrict_temporarily(
                context, chat.id, user.id, user.first_name or "User", restrict_duration
            )
            general_logger.info(f"Restriction API call succeeded for user {user.id}")
        except TelegramError as e:
            error_logger.error(f"Telegram API error while restricting user {user.id}: {e}")
            await update.message.reply_text("An error occurred while trying to restrict the user.")
            return
        except Exception as e:
            error_logger.error(f"Unexpected error while restricting user {user.id}: {e}")
            await update.message.reply_text("An unexpected error occurred.")
            return

        # Send notification
        await update.message.reply_text(f"Вас запсихопаркували на {restrict_duration} хвилин.")

        # Send sticker (always random from RESTRICTION_STICKERS, never custom config)
        try:
            await context.bot.send_sticker(chat_id=chat.id, sticker=random.choice(Stickers.RESTRICTION_STICKERS))
        except TelegramError as sticker_error:
            error_logger.warning(f"Failed to send restriction sticker: {sticker_error}")

        general_logger.info(f"Restricted user {user.id} for {restrict_duration} min (until_date={until_date})")

    except TelegramError as e:
        error_logger.error(f"Telegram API error while restricting user {user.id}: {e}")
        await update.message.reply_text("An error occurred while trying to restrict the user.")
    except Exception as e:
        error_logger.error(f"Unexpected error while restricting user {user.id}: {e}")
        await update.message.reply_text("An unexpected error occurred.")


async def handle_restriction_sticker(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
    """
    Restricts a user if they send a sticker matching the restriction_sticker_unique_id from config.
    """
    chat = update.effective_chat
    message = update.effective_message
    if not chat or chat.type != "supergroup":
        return
    if not message or not message.sticker:
        return
    user = message.from_user
    if not user:
        return
    chat_id = str(chat.id)
    general_logger.info(
        f"[handle_restriction_sticker] Received sticker: file_id={message.sticker.file_id}, file_unique_id={message.sticker.file_unique_id}"
    )
    try:
        cb_cfg = await get_config(chat_id, ChatBehaviorConfig)
        restriction_sticker_unique_id = cb_cfg.restriction_sticker_unique_id or None
        general_logger.info(
            f"[handle_restriction_sticker] restriction_sticker_unique_id from config: {restriction_sticker_unique_id}"
        )
    except Exception as e:
        error_logger.error(f"Failed to load chat_behavior config: {e}")
        restriction_sticker_unique_id = None
    if not restriction_sticker_unique_id:
        return
    # Check if the sticker matches the restriction_sticker_unique_id
    if message.sticker.file_unique_id != restriction_sticker_unique_id:
        return
    # Check if user is admin
    try:
        chat_member = await context.bot.get_chat_member(chat.id, user.id)
        if chat_member.status in {"administrator", "creator"}:
            return
    except Exception as e:
        error_logger.error(f"Failed to get chat member: {e}")
        return
    # Restrict user
    restrict_duration = random.randint(*RESTRICT_DURATION_RANGE)
    try:
        until_date = await restrict_temporarily(context, chat.id, user.id, user.first_name or "User", restrict_duration)
        await message.reply_text(f"Вас запсихопаркували на {restrict_duration} хвилин.")
        try:
            await context.bot.send_sticker(chat_id=chat.id, sticker=random.choice(Stickers.RESTRICTION_STICKERS))
        except TelegramError as sticker_error:
            error_logger.warning(f"Failed to send restriction sticker: {sticker_error}")
        general_logger.info(
            f"[handle_restriction_sticker] Restricted user {user.id} for {restrict_duration} min (until_date={until_date})"
        )
    except TelegramError as e:
        error_logger.error(f"Telegram API error while restricting user {user.id}: {e}")
        await message.reply_text("An error occurred while trying to restrict the user.")
    except Exception as e:
        error_logger.error(f"Unexpected error while restricting user {user.id}: {e}")
        await message.reply_text("An unexpected error occurred.")
