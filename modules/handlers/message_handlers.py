"""
Message handlers for different types of messages.

Contains handlers for text, sticker, location, and voice messages.
"""

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

# Service registry will be accessed through context
from config_v2.manager import get_config
from config_v2.schema import ChatBehaviorConfig, GPTConfig
from modules import privacy
from modules.chat_action import chat_action as _chat_action
from modules.const import Stickers
from modules.gpt import gpt_response
from modules.image_recognition import DEFAULT_IMAGE_QUESTION, IMAGE_RECOGNITION_ENABLED, image_label, message_image
from modules.logger import error_logger, general_logger
from modules.message_processor import (
    get_previous_message,
    needs_gpt_response,
    process_message_content,
    should_restrict_user,
    update_message_history,
)
from modules.url_processor import extract_urls
from modules.user_management import restrict_user

logger = logging.getLogger(__name__)


def is_private_auto_download_url(url: str) -> bool:
    """Return whether a URL should download immediately in a private chat.

    YouTube Shorts are not listed here: they auto-download in every chat via
    the video handler (VideoPlatforms.SUPPORTED_PLATFORMS).
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = parsed.path.lower()
    return host in {"instagram.com", "toinstagram.com"} and path.startswith("/reel")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle incoming non-command text messages."""
    if not update.message or not update.message.text:
        return

    message_text: str = update.message.text.strip()
    if not update.message.from_user:
        return
    user_id = update.message.from_user.id

    # Update message history at the very start
    update_message_history(user_id, message_text)

    # Safeguard: Explicitly ignore commands to prevent interference with CommandHandlers
    if message_text.startswith("/"):
        return

    # --- БЛЯ! TRANSLATION COMMAND ---
    if message_text.lower() == "бля!":
        async with _chat_action(update, context, ChatAction.TYPING):
            await _handle_translation_command(update, user_id)
        return
    # --- END БЛЯ! TRANSLATION COMMAND ---

    if not update.effective_chat:
        return
    chat_id = update.effective_chat.id

    # Get service registry from bot application
    service_registry = None
    if hasattr(context, "application") and context.application and hasattr(context.application, "bot_data"):
        # Type annotation to help mypy understand the context structure
        app: Any = context.application
        if hasattr(app, "bot_data"):
            service_registry = app.bot_data.get("service_registry")

    # Update chat history for context using the global manager
    try:
        if service_registry:
            chat_history_manager = service_registry.get_service("chat_history_manager")
        else:
            # Fallback if service not available
            from modules.utils import chat_history_manager
    except ValueError:
        # Fallback if service not available
        from modules.utils import chat_history_manager
    chat_history_manager.add_message(
        chat_id,
        {
            "text": message_text,
            "is_user": True,
            "user_id": user_id,
            "author": update.message.from_user.first_name or update.message.from_user.username,
            "message_id": update.message.message_id,
            "reply_to_message_id": (
                update.message.reply_to_message.message_id if update.message.reply_to_message else None
            ),
            "timestamp": update.message.date,
        },
    )

    # Check for user restrictions (single cached typed config lookup per message)
    chat_behavior: ChatBehaviorConfig | None = None
    ban_words: list[str] = []
    ban_symbols: list[str] = []
    if service_registry and update.effective_chat:
        try:
            config_manager = service_registry.get_service("config_manager")
            chat_behavior = await config_manager.get_typed_config(str(update.effective_chat.id), ChatBehaviorConfig)
            ban_words = chat_behavior.ban_words
            ban_symbols = chat_behavior.ban_symbols
        except Exception as cfg_err:
            error_logger.warning(f"Failed to load chat behavior config: {cfg_err}", exc_info=True)
    if should_restrict_user(message_text, ban_words=ban_words, ban_symbols=ban_symbols):
        await restrict_user(update, context)
        return

    if update.effective_chat.type == "private":
        urls = extract_urls(message_text)
        if any(is_private_auto_download_url(url) for url in urls):
            video_downloader = context.bot_data.get("video_downloader")
            if video_downloader:
                await video_downloader.handle_video_link(update, context)
                return

    # Process message content and extract URLs
    cleaned_text, modified_links = process_message_content(message_text)

    # Cache YouTube Shorts URLs for ⚡ reaction trigger
    from modules.handlers.song_command import find_youtube_shorts_url

    shorts_url = find_youtube_shorts_url(message_text)
    if shorts_url and update.message and update.effective_chat:
        shorts_cache = context.bot_data.setdefault("shorts_url_cache", {})
        shorts_cache[(update.effective_chat.id, update.message.message_id)] = shorts_url
        if len(shorts_cache) > 1000:
            for k in list(shorts_cache.keys())[:500]:
                del shorts_cache[k]

    # If all modified links are AliExpress, skip sending the "modified link" message
    if modified_links and all(
        (lambda host: host == "aliexpress.com" or host.endswith(".aliexpress.com"))(urlparse(link).hostname or "")
        for link in modified_links
    ):
        return

    # Check for GPT response
    needs_response, response_type = needs_gpt_response(update, context, message_text)
    if needs_response:
        async with _chat_action(update, context, ChatAction.TYPING):
            await gpt_response(
                update,
                context,
                response_type=response_type,
                message_text_override=cleaned_text,
            )
        return

    # --- RANDOM GPT RESPONSE LOGIC ---
    # Only in group chats, not private
    if update.effective_chat and update.effective_chat.type in {"group", "supergroup"}:
        await handle_random_gpt_response(update, context, message_text, cleaned_text, chat_behavior=chat_behavior)

    # Handle modified links if any were found
    if modified_links:
        async with _chat_action(update, context, ChatAction.TYPING):
            await process_urls(update, context, modified_links, cleaned_text)


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle photos and image files: put them in the chat history, and answer the ones sent to the bot.

    A picture is sent to the bot when its caption mentions the bot, when it replies to the bot's
    answer, or when it comes in a private chat. No other picture is looked at here.
    """
    message = update.message
    image = message_image(message)
    if not message or not image or not message.from_user or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    caption = (message.caption or "").strip()

    from modules.utils import chat_history_manager

    chat_history_manager.add_message(
        chat_id,
        {
            "text": image_label(message.message_id, caption),
            "image": image,
            "is_user": True,
            "user_id": message.from_user.id,
            "author": message.from_user.first_name or message.from_user.username,
            "message_id": message.message_id,
            "reply_to_message_id": message.reply_to_message.message_id if message.reply_to_message else None,
            "timestamp": message.date,
        },
    )

    # An album comes as separate messages with one caption: answer only that one
    if message.media_group_id and not caption:
        return

    mention = f"@{context.bot.username}"
    if mention in caption:
        needs_response, response_type = True, "mention"
    else:
        needs_response, response_type = needs_gpt_response(update, context, caption)
    if not needs_response or not IMAGE_RECOGNITION_ENABLED:
        return
    if not (await get_config(str(chat_id), GPTConfig)).image_recognition:
        return

    async with _chat_action(update, context, ChatAction.TYPING):
        await gpt_response(
            update,
            context,
            response_type=response_type,
            message_text_override=caption.replace(mention, "").strip() or DEFAULT_IMAGE_QUESTION,
        )


async def _handle_translation_command(update: Update, user_id: int) -> None:
    """Handle the БЛЯ! translation command."""
    if not update.message or not update.message.from_user:
        return
    from_user = update.message.from_user
    chat_id = update.effective_chat.id if update.effective_chat else None
    username = from_user.username or "User"
    if privacy.is_private(from_user.id, chat_id):
        username = None
    previous_message = get_previous_message(user_id)

    if not previous_message:
        if update.message:
            await update.message.reply_text("Немає попереднього повідомлення для перекладу.")
        return

    from modules.keyboard_translator import auto_translate_text

    converted_text = auto_translate_text(previous_message)
    if privacy.is_direct_chat(from_user.id, chat_id):
        response_text = converted_text  # 1:1 chat: no "хотів сказати" line
    else:
        response_text = f"{'@' + username if username else privacy.ANON_LABEL} хотів сказати: {converted_text}"
    if update.message:
        await update.message.reply_text(response_text)


async def handle_random_gpt_response(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    message_text: str,
    cleaned_text: str,
    chat_behavior: ChatBehaviorConfig | None = None,
) -> None:
    """Handle random GPT responses in group chats."""
    # Block random GPT response if message contains any link
    if extract_urls(message_text):
        return

    if not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)

    # Get service registry from bot application
    service_registry = None
    if hasattr(context, "application") and context.application and hasattr(context.application, "bot_data"):
        # Type annotation to help mypy understand the context structure
        app: Any = context.application
        if hasattr(app, "bot_data"):
            service_registry = app.bot_data.get("service_registry")

    if not service_registry:
        logger.warning("Service registry not available in context")
        return

    try:
        message_counter = service_registry.get_service("message_counter")
        if chat_behavior is None:
            config_manager = service_registry.get_service("config_manager")
            chat_behavior = await config_manager.get_typed_config(chat_id, ChatBehaviorConfig)
    except ValueError as e:
        logger.warning(f"Service not available: {e}")
        return

    # Check if chat_behavior module is enabled
    module_enabled = chat_behavior.enabled
    random_settings = chat_behavior.random_response_settings
    random_enabled = random_settings.enabled

    # Both module and random settings must be enabled
    if module_enabled and random_enabled:
        min_words = random_settings.min_words
        message_threshold = random_settings.message_threshold
        probability = random_settings.probability

        # Only consider messages with enough words
        if len(message_text.split()) >= min_words:
            count = message_counter.increment(update.effective_chat.id)
            general_logger.info(
                f"Random response check: chat_id={chat_id}, "
                f"count={count}/{message_threshold}, probability={probability}"
            )

            if count >= message_threshold:
                import random

                if random.random() < probability:
                    message_counter.reset(update.effective_chat.id)
                    general_logger.info(f"Triggering random response in chat {chat_id}")
                    async with _chat_action(update, context, ChatAction.TYPING):
                        await gpt_response(
                            update,
                            context,
                            response_type="random",
                            message_text_override=cleaned_text,
                        )
                    return
    else:
        # Log why random responses are disabled
        if not module_enabled:
            general_logger.debug(f"Random responses disabled: chat_behavior module not enabled in chat {chat_id}")
        elif not random_enabled:
            general_logger.debug(f"Random responses disabled: random_response_settings not enabled in chat {chat_id}")


async def process_urls(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    urls: list[str],
    message_text: str,
) -> None:
    """Process URLs in the message, sending GIF-only X/Twitter posts as animations."""
    if not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    if not update.message or not update.message.from_user:
        return

    from modules.social_images import is_x_url

    bot_data = getattr(context, "bot_data", None)
    video_downloader = bot_data.get("video_downloader") if isinstance(bot_data, dict) else None

    remaining_urls = list(urls)
    remaining_text = message_text

    if video_downloader and any(is_x_url(u) for u in urls):
        stripped_text = message_text.strip()
        remaining_urls = []
        extracted_urls: list[str] = []
        for url in urls:
            if is_x_url(url):
                # Only delete the original message when it consisted solely of this single link.
                delete_original = stripped_text == url
                if await video_downloader.try_send_x_gif(
                    update,
                    context,
                    url,
                    delete_original=delete_original,
                ):
                    extracted_urls.append(url)
                    continue
            remaining_urls.append(url)

        if not remaining_urls:
            return
        if extracted_urls:
            for extracted_url in extracted_urls:
                remaining_text = remaining_text.replace(extracted_url, "")
            remaining_text = "\n".join(line.strip() for line in remaining_text.splitlines() if line.strip())

    username = update.message.from_user.username or f"ID:{update.message.from_user.id}"
    if privacy.hide_sender(update.message.from_user.id, update.effective_chat.id if update.effective_chat else None):
        username = None  # 1:1 chat or private mode (/private): no name in the reply

    if remaining_urls:
        if update.effective_user:
            from modules.event_tracker import record_bot_event

            asyncio.ensure_future(record_bot_event("url_modification", chat_id, update.effective_user.id))
        await construct_and_send_message(chat_id, username, remaining_text, remaining_urls, update, context)


async def construct_and_send_message(
    chat_id: int,
    username: str | None,
    cleaned_message_text: str,
    modified_links: list[str],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Construct and send a message with modified links."""
    try:
        from telegram.constants import ParseMode

        from modules.keyboards import create_link_keyboard

        # Escape markdown characters
        special_chars = [
            "_",
            "*",
            "[",
            "]",
            "(",
            ")",
            "~",
            "`",
            ">",
            "#",
            "+",
            "-",
            "=",
            "|",
            "{",
            "}",
            ".",
            "!",
        ]
        escaped_username = username or ""
        for char in special_chars:
            escaped_username = escaped_username.replace(char, f"\\{char}")

        escaped_text = cleaned_message_text
        for char in special_chars:
            escaped_text = escaped_text.replace(char, f"\\{char}")

        escaped_links = []
        for url in modified_links:
            escaped_url = url
            for char in special_chars:
                escaped_url = escaped_url.replace(char, f"\\{char}")
            escaped_links.append(escaped_url)

        # Private mode (/private): just the message with the fixed links, no name
        message = f"@{escaped_username} хотів відправити:\n{escaped_text}" if username else escaped_text
        keyboard = create_link_keyboard(escaped_links, context)

        # Check if the original message was a reply to another message
        if update.message and update.message.reply_to_message:
            # If it was a reply, send the modified link message as a reply to the parent message
            await update.message.reply_to_message.reply_text(
                text=message, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN_V2
            )
        else:
            # If it wasn't a reply, send the modified link message as a reply to the original message
            if update.message:
                await update.message.reply_text(
                    text=message,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN_V2,
                )
    except Exception as e:
        error_logger.error(
            f"Failed to send message: {str(e)}",
            extra={
                "chat_id": update.effective_chat.id if update.effective_chat else "N/A",
                "username": (update.effective_user.username if update.effective_user else "N/A"),
                "chat_title": (update.effective_chat.title if update.effective_chat else "N/A"),
            },
            exc_info=True,
        )
        if update.message:
            await update.message.reply_text("❌ Error occurred. This has been reported to the developer.")
        raise


async def handle_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle sticker messages."""
    if not update.message or not update.message.sticker:
        return

    sticker = update.message.sticker
    general_logger.info(f"Received sticker: {sticker.file_id} ({sticker.file_unique_id})")

    # Check if this is a restriction sticker
    if sticker.file_unique_id in [
        "AgAD9hQAAtMUCVM",
        "AgADrBgAAk_x0Es",
        "AgADJSsAArOEUEo",
        "AgAD32YAAvgziEo",
    ]:
        from modules.user_management import handle_restriction_sticker

        await handle_restriction_sticker(update, context)


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle location messages by replying with a sticker."""
    if not update.message or not update.message.location:
        return

    location = update.message.location
    general_logger.info(f"Received location: lat={location.latitude}, lon={location.longitude}")

    try:
        # Reply with the location sticker
        await update.message.reply_sticker(sticker=Stickers.LOCATION)
        general_logger.info("Sent location sticker in response to location message")
    except Exception as e:
        error_logger.error(
            f"Failed to send location sticker: {e}",
            extra={
                "chat_id": update.effective_chat.id if update.effective_chat else "N/A",
                "username": (update.effective_user.username if update.effective_user else "N/A"),
                "chat_title": (update.effective_chat.title if update.effective_chat else "N/A"),
            },
            exc_info=True,
        )
        if update.message:
            await update.message.reply_text("❌ Error occurred. This has been reported to the developer.")


async def handle_voice_or_video_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice and video note messages."""
    if not update.effective_chat or not update.message:
        return

    try:
        service_registry = None
        if hasattr(context, "application") and context.application and hasattr(context.application, "bot_data"):
            app: Any = context.application
            if hasattr(app, "bot_data"):
                service_registry = app.bot_data.get("service_registry")

        if not service_registry:
            logger.warning("Service registry not available in context")
            return

        if not service_registry.is_registered("speech_recognition_service"):
            logger.warning("speech_recognition_service is not registered")
            return

        speech_service = service_registry.get_service("speech_recognition_service")
        if update.message.voice:
            await speech_service.handle_voice_message(update, context)
        elif update.message.video_note:
            await speech_service.handle_video_note(update, context)

    except Exception as e:
        error_logger.error(f"Error in handle_voice_or_video_note: {e}", exc_info=True)
