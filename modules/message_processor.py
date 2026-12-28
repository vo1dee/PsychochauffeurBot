"""
Message processing module for handling message-related operations.
"""

import re
from collections import OrderedDict
from typing import Any

from telegram import Update
from telegram.ext import CallbackContext

from modules.const import LinkModification, VideoPlatforms
from modules.logger import general_logger
from modules.url_processor import extract_urls, modify_url

MAX_TRACKED_USERS = 5000

# Bounded per-user message history (LRU-evicted beyond MAX_TRACKED_USERS)
last_user_messages: OrderedDict[int, dict[str, str]] = OrderedDict()

SPEECH_TRANSCRIPT_PREFIX = "🗣️ Recognized speech:"

# "Send (me) the full track" and the like, said in reply to an audio the bot posted.
# Kept to requests so that plain comments on a track don't get an answer.
_TRACK_REQUEST_RE = re.compile(
    r"\b(?:"
    r"(?:прий|при|наді|пере)шли(?:те|іть)?|скин(?:ь|ьте|и|еш)|кинь(?:те)?|відправ(?:те|и|ь)?|отправь(?:те)?|"
    r"повн(?:ий|у|а|іст\w*)|полн(?:ый|ую|ая|остью)|ціл(?:ий|у|а|ком)|цел(?:ый|иком)|"
    r"send|full|whole|entire"
    r")\b",
    re.IGNORECASE,
)

# How the lines about a followed topic start in the bot's messages (modules.follow)
_FOLLOW_MESSAGE_RE = re.compile(r"^(?:🔔 |🔕 Більше не стежу)", re.MULTILINE)

# "Keep me posted", "tell me when it's out" and the like, said in reply to any message of the bot
_FOLLOW_REQUEST_RE = re.compile(
    r"\b(?:"
    r"(?:трима|держ)\w*\b.{0,30}\b[ву] курс[іе]|"
    r"стеж(?:те|ити)?|(?:слідку|відстежу|відслідкову)(?:й|йте|вати)|монітор(?:ь|те|ити)|следи(?:те|ть)?|"
    r"(?:повідом|сповіст|сообщ)(?:и|іть|ь|те|ьте|ити|ите|ить|ляй|ляйте|ляти|ай|айте)?|"
    r"да(?:й|йте|ш|ти) зна(?:ти|ть)|"
    r"(?:скажи|скажеш|сказати|напиши|напишеш|написати|пиши|маякни|маякнеш)\w*\b.{0,60}\b"
    r"(?:коли|якщо|щойно|як тільки|як буде|когда|если)|"
    r"keep (?:me|us) (?:posted|updated|informed)|let (?:me|us) know|(?:tell|notify|ping) (?:me|us) (?:when|if)"
    r")\b",
    re.IGNORECASE | re.DOTALL,
)


def needs_gpt_response(
    update: Update, context: CallbackContext[Any, Any, Any, Any], message_text: str
) -> tuple[bool, str]:
    """Determine if a message needs a GPT response and what type of response it needs."""
    if extract_urls(message_text):
        return False, ""

    bot_username = context.bot.username
    is_private_chat = update.effective_chat and update.effective_chat.type == "private"
    mentioned = f"@{bot_username}" in message_text
    contains_video_platform = any(platform in message_text.lower() for platform in VideoPlatforms.SUPPORTED_PLATFORMS)
    contains_modified_domain = any(domain in message_text for domain in LinkModification.DOMAINS)

    general_logger.info(
        f"GPT response check: bot_username={bot_username}, mentioned={mentioned}, is_private={is_private_chat}",
        extra={
            "chat_id": update.effective_chat.id if update.effective_chat else 0,
            "chattitle": (
                update.effective_chat.title or f"Private_{update.effective_chat.id}"
                if update.effective_chat
                else "Unknown"
            ),
            "username": (
                update.effective_user.username or f"ID:{update.effective_user.id}"
                if update.effective_user
                else "Unknown"
            ),
        },
    )

    if mentioned:
        parts = message_text.split(f"@{bot_username}", 1)
        if parts[0].strip() or (len(parts) > 1 and parts[1].strip()):
            return True, "mention"

    if is_private_chat and not (contains_video_platform or contains_modified_domain):
        return True, "private"

    if (
        is_reply_to_bot_gpt_message(update, context)
        or is_track_request_reply(update, context, message_text)
        or is_follow_request_reply(update, context, message_text)
    ):
        return True, "mention"

    return False, ""


def is_reply_to_bot_gpt_message(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> bool:
    """Return whether the message replies to a bot message that continues a conversation."""
    message = update.message
    reply = message.reply_to_message if message else None
    if not reply or not reply.from_user or not update.effective_chat:
        return False
    if reply.from_user.id != context.bot.id:
        return False
    if (reply.text or "").startswith(SPEECH_TRANSCRIPT_PREFIX):
        return True
    from modules.utils import chat_history_manager

    stored = chat_history_manager.find_message(update.effective_chat.id, reply.message_id)
    return bool(stored and stored.get("is_gpt"))


def is_follow_request_reply(update: Update, context: CallbackContext[Any, Any, Any, Any], message_text: str) -> bool:
    """
    Return whether the message asks, in reply to any bot message, to be kept posted, or answers a message
    about a followed topic. Decided from the texts alone: the chat history that marks the bot's answers is
    lost on restart, while follows go on and people reply to older messages.
    """
    reply = update.message.reply_to_message if update.message else None
    if not reply or not reply.from_user or reply.from_user.id != context.bot.id:
        return False
    return bool(_FOLLOW_MESSAGE_RE.search(reply.text or "") or _FOLLOW_REQUEST_RE.search(message_text))


def replied_audio_label(message: Any) -> str | None:
    """Return "Performer - Title" of the audio file the message replies to, if it has a title."""
    audio = getattr(getattr(message, "reply_to_message", None), "audio", None)
    title = getattr(audio, "title", None)
    if not isinstance(title, str) or not title.strip():
        return None
    performer = getattr(audio, "performer", None)
    parts = [performer, title] if isinstance(performer, str) and performer.strip() else [title]
    return " - ".join(part.strip() for part in parts)


def is_track_request_reply(update: Update, context: CallbackContext[Any, Any, Any, Any], message_text: str) -> bool:
    """Return whether the message replies to an audio posted by the bot and asks for the track."""
    reply = update.message.reply_to_message if update.message else None
    if not reply or not reply.from_user or reply.from_user.id != context.bot.id:
        return False
    return bool(replied_audio_label(update.message) and _TRACK_REQUEST_RE.search(message_text))


def update_message_history(user_id: int, message_text: str) -> None:
    """Update the bounded per-user message history."""
    if user_id in last_user_messages:
        entry = last_user_messages[user_id]
        last_user_messages.move_to_end(user_id)
    else:
        entry = {}
        last_user_messages[user_id] = entry
        if len(last_user_messages) > MAX_TRACKED_USERS:
            last_user_messages.popitem(last=False)

    if "current" in entry:
        entry["previous"] = entry["current"]
    entry["current"] = message_text


def get_previous_message(user_id: int) -> str | None:
    """Get the previous message for a user."""
    return last_user_messages.get(user_id, {}).get("previous")


def process_message_content(message_text: str) -> tuple[str, list[str]]:
    """Process message content to extract and modify URLs."""
    urls = extract_urls(message_text)
    modified_links: list[str] = []
    cleaned_text = message_text

    for url in urls:
        modified_url = modify_url(url)
        if modified_url:
            modified_links.append(modified_url)
            cleaned_text = cleaned_text.replace(url, modified_url)

    return cleaned_text, modified_links


def should_restrict_user(
    message_text: str,
    ban_words: list[str] | None = None,
    ban_symbols: list[str] | None = None,
) -> bool:
    """Check if a user should be restricted based on message content."""
    prohibited_chars = {"Ы", "ы", "Ъ", "ъ", "Э", "э", "Ё", "ё"}
    if any(char in message_text for char in prohibited_chars):
        return True

    if ban_symbols and any(sym in message_text for sym in ban_symbols):
        return True

    if ban_words:
        text_lower = message_text.lower()
        if any(word.lower() in text_lower for word in ban_words):
            return True

    return False
