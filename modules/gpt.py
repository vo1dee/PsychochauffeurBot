"""GPT module for generating text and interacting with the OpenAI API."""

# Standard library imports
import asyncio
import json
import os
import re
from datetime import datetime
from typing import Optional, List, Dict, Any, Union, Callable, Awaitable, Tuple
import base64
from io import BytesIO
import hashlib

# Third-party imports
from PIL import Image
import httpx
import pytz
from telegram import Update, ReactionTypeEmoji
from telegram.constants import ReactionEmoji
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackContext
from typing import Any
from telegram.ext import ContextTypes
from openai import AsyncOpenAI

# Local module imports
from .database import Database
from .chat_streamer import chat_streamer
from .shared_constants import GPTConstants
from modules import privacy
from modules.const import (
    Config
)
from modules.diagnostics import run_api_diagnostics
from modules.url_processor import send_aliexpress_sticker_if_needed
from modules.telegram_markdown import markdown_to_telegram_html, strip_markdown
from modules.logger import general_logger, error_logger, get_daily_log_path, chat_logger
from modules.error_handler import ErrorHandler, ErrorCategory, ErrorSeverity
from config_v2.compat import get_shared_config_manager
from modules.weather_tool import (
    WEATHER_TOOL,
    WEATHER_TOOL_RULES,
    WEATHER_TOOL_RESPONSE_TYPES,
    execute_tool_call,
)
from modules.song_tool import (
    SEND_SONG_TOOL,
    SEND_SONG_TOOL_NAME,
    SEND_SONG_TOOL_RULES,
    make_send_song_handler,
)
from modules.web_search_tool import (
    WEB_SEARCH_ENABLED,
    WEB_SEARCH_TOOL,
    WEB_SEARCH_TOOL_NAME,
    WEB_SEARCH_TOOL_RULES,
    make_web_search_handler,
)
from modules.link_reader import linked_content_context, message_link_texts

from modules.chat_analysis import (
    get_messages_for_chat_today,
    get_last_n_messages_in_chat,
    get_messages_for_chat_last_n_days,
    get_messages_for_chat_date_period,
    get_messages_for_chat_single_date,
    get_user_chat_stats,
    get_user_chat_stats_with_fallback
)


# Constants - now imported from shared_constants
MAX_IMAGE_SIZE = GPTConstants.MAX_IMAGE_SIZE
IMAGE_COMPRESSION_QUALITY = GPTConstants.IMAGE_COMPRESSION_QUALITY
GPT_MODEL_TEXT = GPTConstants.GPT_MODEL_TEXT
GPT_MODEL_VISION = GPTConstants.GPT_MODEL_VISION
GPT_MODEL_IMAGE = GPTConstants.GPT_MODEL_IMAGE
KYIV_TZ = pytz.timezone(GPTConstants.KYIV_TZ)
DEFAULT_MAX_TOKENS = GPTConstants.DEFAULT_MAX_TOKENS
SUMMARY_MAX_TOKENS = GPTConstants.SUMMARY_MAX_TOKENS
CONTEXT_MESSAGES_COUNT = GPTConstants.CONTEXT_MESSAGES_COUNT
MAX_TELEGRAM_MESSAGE_LENGTH = GPTConstants.MAX_TELEGRAM_MESSAGE_LENGTH
MAX_SYSTEM_PROMPT_LENGTH = GPTConstants.MAX_SYSTEM_PROMPT_LENGTH

# Default prompts for fallback
DEFAULT_PROMPTS = {
    "image_analysis": """
        You are an assistant that provides brief, accurate descriptions of images. 
        Describe the main elements in 2-3 concise sentences.
        Focus on objects, people, settings, actions, and context.
        Do not speculate beyond what is clearly visible.
        Keep descriptions factual and objective.
    """,
    "gpt_summary": "Summarize the given text concisely while preserving key information.",
    "command": """You are a helpful assistant answering one-off questions.
    Give a concise, direct answer: 1-3 short sentences or a brief list.
    Include the key details the person would obviously ask next (e.g. for "when is the update": the date and what it brings).
    Skip preambles, disclaimers and follow-up questions unless the user explicitly asks for detail.
    If the user's request appears to be in Russian, respond in Ukrainian instead.""",
    "mention": """You are a helpful assistant taking part in a group chat conversation.
    Messages from chat members are prefixed with the author's name ("Name: text").
    Follow the conversation thread: earlier turns are the replies that led to the current message,
    so keep track of what was already said and answer the latest message in that context.
    Keep replies natural and conversational, and do not prefix your own reply with a name.
    Keep replies short, usually 1-4 sentences, unless asked for detail.
    If the user's request appears to be in Russian, respond in Ukrainian instead.""",
    "private": """You are a helpful assistant for private conversations.
    If the user's request appears to be in Russian, respond in Ukrainian instead.
    Do not reply in Russian under any circumstance.""",
    "random": """You are a friendly assistant who occasionally joins conversations in group chats. 
    IMPORTANT: Always read and understand the conversation context before responding. 
    Reference specific topics, themes, or details from the ongoing discussion. 
    Keep your responses casual and engaging. 
    If the user's request appears to be in Russian, respond in Ukrainian instead. 
    Do not reply in Russian under any circumstance.
    Make your responses feel natural and contextual to the conversation flow.""",
    "weather": "You are a weather assistant. Provide brief, practical clothing and activity advice in Ukrainian based on current conditions. Keep responses to 2-3 sentences.",
    "headache_risk": "Ти асистент з охорони здоров'я. Оцінюй ризик головного болю та мігрені на основі метеорологічних даних. Відповідай виключно українською мовою. Будь конкретним та практичним, 2-3 речення.",
    "recap": """Ти — дотепний хронікер групового чату. Тобі на вхід дають повідомлення
чату за вчорашній день, по одному на рядок, у форматі "[HH:MM] #ID Ім'я або @username: текст",
де #ID — номер повідомлення.
Твоє завдання — написати живий, іронічний рекап вчорашнього дня українською мовою за наступною структурою.

СТРУКТУРА ВІДПОВІДІ (тільки тіло рекапу, без дати й без заголовка — заголовок додає код окремо):
1. Один короткий вступний абзац (2-3 речення), що жваво й з гумором підсумовує настрій та головні теми дня.
2. Від 3 до 8 тематичних секцій — стільки, скільки виправдано реальним обсягом і різноманітністю обговорень
   (для короткого дня — 2-3 секції, для насиченого — до 8). Кожна секція складається з:
   - Заголовка одним рядком у форматі "<b>{емодзі} Назва теми</b>" — емодзі та назва мають відповідати суті теми
     (не завжди однакові емодзі, добирай доречні під кожну тему).
   - Абзацу-розповіді (2-4 речення) про те, що обговорювали, хто що сказав, які були реакції.
   - Однієї або двох дослівних коротких цитат з чату у форматі "<blockquote>текст цитати</blockquote>" —
     цитати мають бути точно скопійовані з вхідних повідомлень, без вигадування, мовою оригіналу,
     без цензури лексики. Одразу після тексту цитати, всередині blockquote, додай маркер "[[msg:ID]]",
     де ID — номер повідомлення, з якого взято цитату (лише цифри, без #). Приклад:
     "<blockquote>текст цитати [[msg:12345]]</blockquote>". Сам номер #ID у текст цитати не включай.
   - Рядка "Активні учасники: " з переліком учасників теми через кому, тегнутих точно так, як вони
     подані у вхідних даних (з @ якщо є username, інакше просто ім'я).

СТИЛЬ:
- Невимушений, іронічний, дружній тон спільноти, без офіційщини.
- Пиши українською мовою незалежно від мови повідомлень (крім самих цитат — цитати залишай мовою оригіналу).
- Не вигадуй події, людей чи цитати, яких не було у вхідних даних.
- Рекап читають наступного ранку: описуй події як вчорашні ("вчора", "вчорашній день") і не називай цей день "сьогодні".
- Не використовуй Markdown (#, **, > та подібне) — лише HTML-теги, які підтримує Telegram: <b>, <i>, <blockquote>.
- Розділяй абзаци та секції порожнім рядком.""",
}

# Configure timeouts and retries for API clients
TIMEOUT_CONFIG = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=10.0)

# Retry configuration for transient errors
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0  # seconds

# Max model turns that may request tool calls before forcing a plain answer
MAX_TOOL_ROUNDS = 3

# OpenRouter specific settings (from first implementation)
USE_OPENROUTER = bool(Config.OPENROUTER_BASE_URL)  # Only use if defined

# Cache for network diagnostic results
last_diagnostic_result: Optional[Any] = None
last_diagnostic_time = datetime.min

class OpenAIAsyncClient:
    def __init__(self, api_key: str, base_url: str) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://vo1dee.com",
            "X-Title": "PsychochauffeurBot"
        }
        self._client = httpx.AsyncClient(timeout=TIMEOUT_CONFIG)

    class Chat:
        def __init__(self, outer: 'OpenAIAsyncClient') -> None:
            self.outer = outer

        class Completions:
            def __init__(self, outer: 'OpenAIAsyncClient.Chat') -> None:
                self.outer = outer

            async def create(self, model: str, messages: List[Dict[str, Any]], max_tokens: int, temperature: float, timeout: Optional[httpx.Timeout] = None, **kwargs: Any) -> Dict[str, Any]:
                payload = {
                    "model": model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature
                }
                payload.update(kwargs)
                url = f"{self.outer.outer.base_url}/chat/completions"
                request_options = {"timeout": timeout} if timeout else {}

                last_exception = None
                for attempt in range(MAX_RETRIES):
                    try:
                        response = await self.outer.outer._client.post(url, headers=self.outer.outer.headers, json=payload, **request_options)
                        response.raise_for_status()
                        result = response.json()
                        return dict(result) if isinstance(result, dict) else {}
                    except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout) as e:
                        last_exception = e
                        if attempt < MAX_RETRIES - 1:
                            wait_time = RETRY_BACKOFF_BASE * (2 ** attempt)
                            general_logger.warning(f"API connection failed (attempt {attempt + 1}/{MAX_RETRIES}): {type(e).__name__}. Retrying in {wait_time}s...")
                            await asyncio.sleep(wait_time)
                        else:
                            error_logger.error(f"API connection failed after {MAX_RETRIES} attempts: {type(e).__name__}", exc_info=True)
                            raise
                raise last_exception  # type: ignore

        @property
        def completions(self) -> 'OpenAIAsyncClient.Chat.Completions':
            return OpenAIAsyncClient.Chat.Completions(self)

    @property
    def chat(self) -> 'OpenAIAsyncClient.Chat':
        return OpenAIAsyncClient.Chat(self)

# Instantiate the client for use in this module and diagnostics
client = OpenAIAsyncClient(
    api_key=Config.OPENROUTER_API_KEY,
    base_url=Config.OPENROUTER_BASE_URL or "https://api.openai.com/v1"
)

async def get_system_prompt(response_type: str, chat_config: Dict[str, Any]) -> str:
    """
    Get the system prompt for a specific response type from the chat configuration.
    
    Args:
        response_type: Type of response (command, mention, random, etc.)
        chat_config: Chat configuration dictionary
        
    Returns:
        str: System prompt to use
    """
    try:
        # Get default prompt first as fallback
        default_prompt = DEFAULT_PROMPTS.get(response_type, DEFAULT_PROMPTS["command"])
        
        # First try to get global config as default
        try:
            global_config = await get_shared_config_manager().get_config()
            gpt_module = global_config.get("config_modules", {}).get("gpt", {})
            response_settings = gpt_module.get("overrides", {}).get(response_type, {})
            global_prompt = response_settings.get("system_prompt")
            if global_prompt and isinstance(global_prompt, str) and 5 <= len(global_prompt) <= MAX_SYSTEM_PROMPT_LENGTH:
                default_prompt = global_prompt  # Use global prompt as default
        except Exception as e:
            error_logger.error(f"Error getting global config: {e}")
            
        # Check if chat has custom config enabled
        if not chat_config.get("chat_metadata", {}).get("custom_config_enabled", False):
            return default_prompt  # Return global/default prompt if custom config is not enabled
            
        # Try to get custom prompt from chat config
        gpt_module = chat_config.get("config_modules", {}).get("gpt", {})
        response_settings = gpt_module.get("overrides", {}).get(response_type, {})
        custom_prompt = response_settings.get("system_prompt")
        
        # Validate custom prompt if it exists
        if custom_prompt:
            # Check if prompt is valid
            if not isinstance(custom_prompt, str):
                error_logger.error(f"Invalid system prompt type for {response_type}: {type(custom_prompt)}")
                return default_prompt
                
            # Check if prompt is too short or corrupted
            if len(custom_prompt) < 5:  # Reduced minimum length
                error_logger.error(f"System prompt too short for {response_type}: {len(custom_prompt)}")
                return default_prompt
                
            # Check if prompt is too long
            if len(custom_prompt) > MAX_SYSTEM_PROMPT_LENGTH:
                error_logger.warning(f"System prompt for {response_type} is very long ({len(custom_prompt)} chars). This may impact performance.")
                # Don't truncate, just warn about potential performance impact
                
            # Only check for obvious corruption patterns
            if custom_prompt.strip() == "" or custom_prompt.strip() == "...":
                error_logger.error(f"Empty or invalid system prompt for {response_type}")
                return default_prompt
                
            return custom_prompt
            
        return default_prompt
    except Exception as e:
        error_logger.error(f"Error getting system prompt for {response_type}: {e}")
        return DEFAULT_PROMPTS.get(response_type, DEFAULT_PROMPTS["command"])

async def ensure_api_connectivity() -> str:
    """
    Check and diagnose API connectivity, with caching to prevent excessive checks.
    
    Returns:
        str: Diagnostic result message
    """
    global last_diagnostic_result, last_diagnostic_time
    
    # Only run diagnostics if we haven't done so in the last 5 minutes or last check failed
    now = datetime.now()
    needs_check = (
        last_diagnostic_result is None or
        (now - last_diagnostic_time).total_seconds() > 300 or
        (isinstance(last_diagnostic_result, dict) and last_diagnostic_result.get("status") in [
            "No internet connectivity", 
            "DNS resolution issues", 
            "API endpoint unreachable"
        ])
    )
    
    if needs_check:
        api_endpoint = Config.OPENROUTER_BASE_URL if USE_OPENROUTER else "https://api.openai.com/v1"
        last_diagnostic_result = await run_api_diagnostics(api_endpoint)
        last_diagnostic_time = now
    
    if isinstance(last_diagnostic_result, dict):
        return str(last_diagnostic_result.get("status", "Unknown status"))
    return str(last_diagnostic_result) if last_diagnostic_result else "No diagnostic result"


async def optimize_image(image_bytes: bytes) -> bytes:
    """
    Resize and compress an image to optimize for API calls.
    
    Args:
        image_bytes: Raw image bytes
        
    Returns:
        bytes: Optimized image bytes
    """
    # Open the image
    img: Image.Image = Image.open(BytesIO(image_bytes))
    
    # Resize if needed
    if max(img.size) > MAX_IMAGE_SIZE[0] or max(img.size) > MAX_IMAGE_SIZE[1]:
        ratio = max(MAX_IMAGE_SIZE[0] / max(img.size), MAX_IMAGE_SIZE[1] / max(img.size))
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    
    # Save with compression
    buffer = BytesIO()
    img.save(buffer, format="JPEG", quality=IMAGE_COMPRESSION_QUALITY)
    buffer.seek(0)
    
    return buffer.getvalue()


async def analyze_image(
    image_bytes: bytes, 
    update: Optional[Update] = None, 
    context: Optional[CallbackContext[Any, Any, Any, Any]] = None, 
    return_text: bool = False
) -> str:
    """
    Analyze an image using GPT-4o-mini and log a brief description to chat logs.
    
    Args:
        image_bytes: Raw image bytes
        update: Telegram update object
        context: Telegram callback context
        return_text: Whether to return the description text
        
    Returns:
        str: Image description
    """
    try:
        # Optimize the image
        optimized_image = await optimize_image(image_bytes)
        
        # Encode image to base64
        base64_image = base64.b64encode(optimized_image).decode('utf-8')
        
        # Get chat-specific configuration for system prompt and model
        system_prompt = DEFAULT_PROMPTS["image_analysis"]  # Default fallback
        model = GPT_MODEL_TEXT  # Default fallback
        if update and update.effective_chat:
            chat_id = str(update.effective_chat.id)
            chat_type = update.effective_chat.type
            chat_title = update.effective_chat.title
            try:
                chat_config = await get_shared_config_manager().get_config(chat_id, chat_type, chat_name=chat_title)
                system_prompt = await get_system_prompt("image_analysis", chat_config)
                # Get model from config
                gpt_module = chat_config.get("config_modules", {}).get("gpt", {})
                response_settings = gpt_module.get("overrides", {}).get("image_analysis", {})
                model = response_settings.get("model", GPT_MODEL_TEXT)
            except Exception as e:
                error_logger.error(f"Failed to load chat config for image analysis: {e}")

        # Call GPT with the image using image_analysis response type
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system", 
                    "content": system_prompt
                },
                {
                    "role": "user", 
                    "content": [
                        {"type": "text", "text": "What's in this image? Please describe briefly in 2-3 sentences."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}}
                    ]
                }
            ],
            max_tokens=150,
            temperature=0.2
        )
        
        description = sanitize_response_text(response["choices"][0]["message"]["content"])
        
        # Log the description if update is provided
        if update and update.effective_chat:
            chat_id = str(update.effective_chat.id)
            user_id = update.message.from_user.id if update.message and update.message.from_user else "unknown"
            username = update.message.from_user.username if update.message and update.message.from_user and update.message.from_user.username else f"ID:{user_id}" 
            
            # Add a prefix to make it clear this is an image description in the logs
            log_description = f"[IMAGE DESCRIPTION]: {description}"
            
            # Log to chat_logger so it appears in chat logs
            chat_logger.info(
                log_description,
                extra={
                    'chat_id': chat_id, 
                    'chattitle': update.effective_chat.title if update.effective_chat and update.effective_chat.title else f"Private_{chat_id}", 
                    'chat_type': chat_type,
                    'username': username
                }
            )
            
            general_logger.info(f"Logged image description for user {username} in chat {chat_id}")
        
        return str(description) if description else "No description available"
        
    except Exception as e:
        await handle_error(e, update, return_text=False)
        return "Error analyzing image."


# Response types that keep a running conversation (reply threads + recent chat context)
CONVERSATION_TYPES = {"mention", "private"}
# Response types that reply to users directly; LANGUAGE_RULE is always appended to their
# system prompt so that a chat or global config prompt cannot drop it
USER_FACING_TYPES = {"command", "mention", "private", "random"}
# Response types that read the links shared in the conversation before answering
# (random replies don't: they shouldn't pay for page fetches)
LINK_READER_TYPES = {"command", "mention", "private"}
LINK_READER_ENABLED = os.getenv("LINK_READER_ENABLED", "1").lower() not in {"0", "false", "no", ""}
# Response types that may put a Telegram reaction on the message they answer, with or
# instead of a text reply (a reply that starts with REACTION_MARKER, or is a lone emoji)
REACTION_TYPES = {"mention", "private", "random"}
# Free reaction emoji Telegram accepts, keyed without the U+FE0F variation selector
# that models tend to add (e.g. "❤️" for "❤")
_REACTION_EMOJI = {e.value.replace("\ufe0f", ""): e.value for e in ReactionEmoji}
_REACTION_MARKER_RE = re.compile(r"\[react:\s*([^\]\s]+)\s*\]", re.IGNORECASE)
REACTION_RULE = (
    "Reactions: you can put a Telegram reaction on the message you are answering by "
    "starting your reply with [react:EMOJI], using one emoji from this list: "
    + " ".join(_REACTION_EMOJI.values())
    + ". Use them now and then, the way people do in a chat, not on every reply: e.g. 🔥 for "
    "good news, 🤣 for a joke, ❤ or 🙏 for thanks, 🤯 for something surprising, 👍 or 👌 for "
    "agreement. When the latest message needs no answer because it only acknowledges or wraps "
    "up the exchange (e.g. \"ок\", \"ага, поняв\", \"дякую\", \"лол\"), reply with the "
    "reaction alone, e.g. \"[react:👍]\", and no text. If it asks something or adds anything "
    "to discuss, answer in text as usual (with or without a reaction)."
)
RANDOM_REACTION_RULE = (
    "Nobody asked you to join, so a reaction alone is often enough; add text only when "
    "you have something worth saying."
)
LANGUAGE_RULE = (
    "Language: reply in Ukrainian by default. Short or ambiguous messages that read the same "
    "in Ukrainian and Russian (e.g. \"Ясно\", \"Ок\", \"Да\") count as Ukrainian. "
    "If the user writes in Russian, reply in Ukrainian. Use another language only when the "
    "user clearly writes in it and it is not Russian. Never reply in Russian."
)
# Appended to user-facing prompts alongside LANGUAGE_RULE: the chats are adult friend groups,
# and the model otherwise refuses harmless questions about swear words
CONTENT_RULE = (
    "Content: you are talking to adults in an informal chat. Profanity, slang, crude humor "
    "and questions about rude or vulgar words (their meaning, origin, translation into "
    "another language, pronunciation) are fine: answer them factually and directly, "
    "without refusing, moralizing or adding warnings. When translating, give the word in "
    "the target script plus a transliteration."
)


def current_context_rule(
    now: Optional[datetime] = None,
    chat_title: Optional[str] = None,
    author: Optional[str] = None,
) -> str:
    """Facts the model can't know on its own: the real current date and time (it otherwise
    guesses a date from its training data), plus who is asking and where."""
    now = (now or datetime.now(pytz.utc)).astimezone(KYIV_TZ)
    lines = [
        f"Current date and time: {now.strftime('%A, %d %B %Y, %H:%M')} "
        f"(Kyiv time, UTC{now.strftime('%z')[:3]}:{now.strftime('%z')[3:]}). "
        "Netherlands/Central Europe is 1 hour behind Kyiv. Use this as \"today\" and \"now\"; "
        "never assume another date.",
    ]
    if chat_title:
        lines.append(f"Chat: {chat_title}.")
    if author:
        lines.append(f"The current message is from: {author}.")
    return "Context: " + " ".join(lines)


PRIVACY_RULE = (
    f"Privacy: some chat members use private mode and appear as \"{privacy.ANON_LABEL}\". "
    "Never mention, guess or ask for their names, nicknames or @usernames, and do not address "
    "the person you answer by name; refer to people neutrally."
)


def _needs_privacy_rule(update: Update, messages: List[Dict[str, Any]]) -> bool:
    """Whether the asker, the chat, or anyone quoted in the context is in private mode."""
    chat_id = update.effective_chat.id if update.effective_chat else None
    user_id = update.effective_user.id if update.effective_user else None
    if privacy.is_private(user_id, chat_id):
        return True
    marker = f"{privacy.ANON_LABEL}:"
    return any(marker in str(m.get("content") or "") for m in messages)


# Maximum number of reply-chain messages followed back from the current message
MAX_THREAD_DEPTH = 12
# An /ask sent as a reply also sees this many chat messages from before the replied-to one
ASK_REPLY_BACKGROUND_SIZE = 5
# A bare /ask (no question, no reply) answers what the chat was just talking about:
# the model sees this many recent messages at once and can page further back with a tool
ASK_CHAT_PAGE_SIZE = 10
ASK_CHAT_TOOL_NAME = "get_older_chat_messages"
ASK_CHAT_PROMPT = "Дай відповідь на питання або тему з останніх повідомлень чату."
ASK_CHAT_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": ASK_CHAT_TOOL_NAME,
        "description": (
            f"Load the next {ASK_CHAT_PAGE_SIZE} older chat messages, before the ones you have "
            "already seen. Call it only when the messages you have are not enough to tell what "
            "the question or topic is."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


# CJK scripts (Han, kana, Hangul) the model occasionally leaks into non-CJK replies, e.g. "警告"
_CJK_CHARS = (
    "\u2e80-\u2fdf\u3040-\u30ff\u3100-\u312f\u3190-\u31ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003134f"
)
_CJK_RUN_RE = re.compile(f"(?P<pre>[ \\t]*)[{_CJK_CHARS}]+(?P<post>[ \\t]*)")
_CJK_CHAR_RE = re.compile(f"[{_CJK_CHARS}]")
# Invisible formatting characters: zero-width spaces, BOM, bidi marks/embeddings/isolates.
# The zero-width joiner (U+200D) is kept because emoji sequences rely on it.
_INVISIBLE_RE = re.compile("[\u200b\u200c\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
# A request for a CJK language, so CJK in the reply is intended, e.g. "як китайською ..."
_CJK_LANGUAGE_RE = re.compile(
    r"китай|японськ|японс|корейськ|корейс|ієрогл|иерогл|chinese|mandarin|cantonese|japanese|korean|kanji|hanzi|hangul",
    re.IGNORECASE,
)
# Control characters other than tab and newline
_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f]")


def sanitize_response_text(text: str, keep_cjk: bool = False) -> str:
    """Remove stray characters from a model reply: invisible/control characters and
    CJK fragments leaked into a reply that is otherwise written in another script.
    keep_cjk leaves CJK intact when the user asked for it (e.g. a Chinese translation)."""
    if not text:
        return text
    text = _INVISIBLE_RE.sub("", text.replace("\r\n", "\n"))
    text = _CONTROL_RE.sub("", text)

    cjk_count = 0 if keep_cjk else len(_CJK_CHAR_RE.findall(text))
    if cjk_count:
        letter_count = sum(1 for ch in text if ch.isalpha())
        # Only strip CJK when it is a minority of the letters; a CJK-language reply is left intact
        if cjk_count * 2 < letter_count:
            text = _CJK_RUN_RE.sub(
                lambda m: " " if m.group("pre") and m.group("post") else "", text
            )
    return text.strip()


def _asks_for_cjk(messages: List[Dict[str, Any]]) -> bool:
    """Whether the user side of the conversation mentions a CJK language or contains CJK text."""
    for message in messages:
        if message.get("role") != "user":
            continue
        content = str(message.get("content") or "")
        if _CJK_LANGUAGE_RE.search(content) or _CJK_CHAR_RE.search(content):
            return True
    return False


def _strip_bot_username(text: str, bot_username: Optional[str]) -> str:
    """Remove the bot's @username from a message text."""
    if bot_username:
        text = text.replace(f"@{bot_username}", "")
    return text.strip()


def _format_history_entry(
    entry: Dict[str, Any], bot_username: Optional[str], chat_id: Any = None
) -> Dict[str, str]:
    """Convert a chat history entry into a GPT message, prefixing user messages with the author.

    Authors with private mode on (/private) are shown as privacy.ANON_LABEL, so the model
    never sees, and cannot repeat, their names.
    """
    text = _strip_bot_username(str(entry.get("text", "")), bot_username)
    if not entry.get("is_user"):
        return {"role": "assistant", "content": text}
    author = entry.get("author")
    if author and privacy.is_private(entry.get("user_id"), chat_id):
        author = privacy.ANON_LABEL
    return {"role": "user", "content": f"{author}: {text}" if author else text}


def _chat_history_lines(update: Update, bot_username: Optional[str]) -> List[str]:
    """Recent chat messages (excluding the current one) as "Author: text" lines, oldest first."""
    from modules.utils import chat_history_manager
    if not update.effective_chat:
        return []
    current_id = update.message.message_id if update.message else None
    lines = []
    for msg in chat_history_manager.get_history(update.effective_chat.id):
        if not msg.get("text") or (current_id is not None and msg.get("message_id") == current_id):
            continue
        formatted = _format_history_entry(msg, bot_username, update.effective_chat.id)
        lines.append(f"You: {formatted['content']}" if formatted["role"] == "assistant" else formatted["content"])
    return lines


def _ask_chat_context_message(lines: List[str]) -> Dict[str, str]:
    """System message with the latest chat page for a bare /ask."""
    return {
        "role": "system",
        "content": (
            "The user sent /ask without a question. Answer the question or topic from the "
            "latest chat messages below (oldest first, \"You\" is you). It is most likely in "
            "the last 1-3 messages; older ones are background. If these are not enough to tell "
            f"what to answer, call {ASK_CHAT_TOOL_NAME} to load older messages.\n"
            + "\n".join(lines[-ASK_CHAT_PAGE_SIZE:])
        ),
    }


def _ask_chat_tool_handler(lines: List[str]) -> Callable[[Dict[str, Any]], Awaitable[str]]:
    """Tool handler that pages back through lines, ASK_CHAT_PAGE_SIZE at a time, after the first page."""
    seen = min(len(lines), ASK_CHAT_PAGE_SIZE)

    async def load_older(_tool_call: Dict[str, Any]) -> str:
        nonlocal seen
        end = len(lines) - seen
        page = lines[max(0, end - ASK_CHAT_PAGE_SIZE):end]
        seen += len(page)
        return json.dumps({"messages": page, "has_more": seen < len(lines)}, ensure_ascii=False)

    return load_older


def _quoted_text(update: Update) -> Optional[str]:
    """Return the text the current message quotes from the replied-to message (Telegram partial quote), if any."""
    message = update.message
    quote = getattr(message, "quote", None) if message else None
    text = getattr(quote, "text", None) if quote else None
    return text.strip() if isinstance(text, str) and text.strip() else None


def _quote_context_message(quote: str) -> Dict[str, str]:
    return {
        "role": "system",
        "content": (
            "The user's next message quotes only this part of the message it replies to:\n"
            f"«{quote}»\n"
            "It reacts to that quoted part specifically, not to the replied-to message as a whole."
        ),
    }


def _build_reply_thread(update: Update, chat_history: List[Dict[str, Any]], bot_id: Optional[int]) -> List[Dict[str, Any]]:
    """
    Follow the reply chain of the current message back through the chat history.

    Returns history entries oldest first. Telegram only includes the directly replied-to
    message in an update, so older links of the chain come from the stored history.
    """
    message = update.message
    reply = message.reply_to_message if message else None
    if not reply:
        return []

    by_id = {entry.get("message_id"): entry for entry in chat_history if entry.get("message_id") is not None}
    thread: List[Dict[str, Any]] = []

    entry = by_id.get(reply.message_id)
    if entry is None:
        # Replied-to message is not in history (e.g. after a restart): use what Telegram sent
        reply_text = reply.text or reply.caption
        if not reply_text:
            return []
        is_bot = bool(reply.from_user and bot_id is not None and reply.from_user.id == bot_id)
        author = None
        if reply.from_user and not is_bot:
            author = reply.from_user.first_name or reply.from_user.username
        return [{
            "text": reply_text, "is_user": not is_bot, "author": author,
            "user_id": reply.from_user.id if reply.from_user else None,
            "message_id": reply.message_id,
        }]

    seen = set()
    while entry is not None and len(thread) < MAX_THREAD_DEPTH and entry.get("message_id") not in seen:
        seen.add(entry.get("message_id"))
        thread.append(entry)
        entry = by_id.get(entry.get("reply_to_message_id"))

    thread.reverse()
    return thread


def _ask_reply_context(
    update: Update, context: CallbackContext[Any, Any, Any, Any], reply_text: str
) -> List[Dict[str, str]]:
    """Context for an /ask sent as a reply: the replied-to message together with the reply
    chain leading to it, plus the chat messages just before it as background, so that a
    reply like "when is the update?" can be understood from what it answers."""
    from modules.utils import chat_history_manager
    chat_id = update.effective_chat.id if update.effective_chat else None
    chat_history = chat_history_manager.get_history(chat_id) if chat_id is not None else []
    bot = getattr(context, "bot", None)
    bot_username = getattr(bot, "username", None) if bot else None
    bot_id = getattr(bot, "id", None) if bot else None

    thread = [entry for entry in _build_reply_thread(update, chat_history, bot_id) if entry.get("text")]

    def as_line(entry: Dict[str, Any]) -> str:
        formatted = _format_history_entry(entry, bot_username, chat_id)
        return f"You: {formatted['content']}" if formatted["role"] == "assistant" else formatted["content"]

    messages: List[Dict[str, str]] = []

    # Chat messages right before the replied-to one, minus those already in the thread
    reply_id = update.message.reply_to_message.message_id if update.message and update.message.reply_to_message else None
    reply_index = next(
        (i for i, entry in enumerate(chat_history) if reply_id is not None and entry.get("message_id") == reply_id),
        None,
    )
    if reply_index is not None:
        thread_ids = {entry.get("message_id") for entry in thread}
        background = [
            entry for entry in chat_history[:reply_index]
            if entry.get("text") and entry.get("message_id") not in thread_ids
        ][-ASK_REPLY_BACKGROUND_SIZE:]
        if background:
            messages.append({
                "role": "system",
                "content": (
                    "Chat messages just before the message the question refers to, for background "
                    "(oldest first, \"You\" is you):\n" + "\n".join(as_line(entry) for entry in background)
                ),
            })

    if len(thread) > 1:
        messages.append({
            "role": "user",
            "content": (
                "The question refers to the last message of this reply thread "
                "(oldest first, \"You\" is you):\n" + "\n".join(as_line(entry) for entry in thread)
            ),
        })
    else:
        messages.append({"role": "user", "content": f"The question refers to this message:\n{reply_text}"})
    return messages


async def _link_context_message(
    update: Update, current_message: str, context_messages: List[Dict[str, Any]]
) -> Optional[Dict[str, str]]:
    """Content of the links in the current message, the replied-to message and the reply
    thread (nearest first), as a system message for the model; None if there are no links."""
    message = update.message
    texts: List[Optional[str]] = [current_message, *message_link_texts(message)]
    texts.extend(message_link_texts(getattr(message, "reply_to_message", None)))
    # The reply thread / replied-to text, newest first; the last entry is the current message
    texts.extend(
        entry.get("content") for entry in reversed(context_messages[:-1])
        if entry.get("role") in ("user", "assistant")
    )
    try:
        return await linked_content_context(texts)
    except Exception as e:
        error_logger.error(f"Reading linked content failed: {e}")
        return None


async def get_context_messages(
    update: Update,
    context: CallbackContext[Any, Any, Any, Any],
    response_type: str = "command",
    recent_chat: bool = False,
) -> List[Dict[str, str]]:
    """
    Get context messages for GPT response.

    - "command" (/ask): no general chat history; when it replies to a message, that message
      with the reply chain leading to it and the few chat messages before it, so answers stay
      short and focused on the question. With recent_chat (a bare /ask),
      the latest chat messages instead, so the model can find the question there.
    - "mention"/"private": a conversation - recent chat messages as background plus the
      reply thread leading to the current message as proper user/assistant turns.
    - "random": the last few chat messages.

    Args:
        update: Telegram update object
        context: Telegram callback context
        response_type: Type of response (command, mention, random, etc.)

    Returns:
        List[Dict[str, str]]: List of message dictionaries for context
    """
    messages: List[Dict[str, str]] = []

    # Response types that are purely functional commands and should not use conversation context
    NO_CONTEXT_TYPES = {"weather", "headache_risk", "summary", "gpt_summary", "analyze", "image_analysis"}
    if response_type in NO_CONTEXT_TYPES:
        return messages

    try:
        if not update.message or not update.message.text:
            return messages

        if response_type == "command":
            if recent_chat:
                bot = getattr(context, "bot", None)
                lines = _chat_history_lines(update, getattr(bot, "username", None) if bot else None)
                if lines:
                    messages.append(_ask_chat_context_message(lines))
                return messages
            reply = update.message.reply_to_message
            reply_text = (reply.text or reply.caption) if reply else None
            if reply_text:
                messages.extend(_ask_reply_context(update, context, reply_text))
                quote = _quoted_text(update)
                if quote:
                    messages.append(_quote_context_message(quote))
            return messages

        # Get chat configuration
        chat_id = str(update.effective_chat.id) if update.effective_chat else "unknown"
        chat_type = update.effective_chat.type if update.effective_chat else "unknown"
        chat_title = update.effective_chat.title if update.effective_chat else None
        chat_config = await get_shared_config_manager().get_config(chat_id, chat_type, chat_name=chat_title)

        # Get context messages count from config
        # For random responses, check chat_behavior module first
        if response_type == "random":
            chat_behavior = chat_config.get("config_modules", {}).get("chat_behavior", {})
            if chat_behavior.get("enabled", False):
                random_settings = chat_behavior.get("overrides", {}).get("random_response_settings", {})
                context_messages_count = random_settings.get("context_messages_count", 3)
            else:
                # Fallback to global config
                global_config = await get_shared_config_manager().get_config()
                global_chat_behavior = global_config.get("config_modules", {}).get("chat_behavior", {})
                global_random_settings = global_chat_behavior.get("overrides", {}).get("random_response_settings", {})
                context_messages_count = global_random_settings.get("context_messages_count", 3)
        else:
            # For other response types, use GPT module setting
            gpt_module = chat_config.get("config_modules", {}).get("gpt", {})
            context_messages_count = gpt_module.get("context_messages_count", 3)  # Default to 3 if not specified
        
        # Get previous messages from the global chat history manager
        from modules.utils import chat_history_manager
        chat_history = chat_history_manager.get_history(update.effective_chat.id) if update.effective_chat else []

        if response_type not in CONVERSATION_TYPES:
            # Add up to context_messages_count previous messages
            for msg in chat_history[-context_messages_count:]:
                if msg.get('text'):
                    messages.append({
                        "role": "user" if msg.get('is_user') else "assistant",
                        "content": msg['text']
                    })
            return messages

        bot = getattr(context, "bot", None)
        bot_username = getattr(bot, "username", None) if bot else None
        bot_id = getattr(bot, "id", None) if bot else None
        thread = _build_reply_thread(update, chat_history, bot_id)

        # Recent chat messages (excluding the current message and the thread) as background
        skip_ids = {entry.get("message_id") for entry in thread}
        skip_ids.add(update.message.message_id)
        recent = [
            msg for msg in chat_history
            if msg.get('text') and (msg.get("message_id") is None or msg.get("message_id") not in skip_ids)
        ][-context_messages_count:]
        if recent:
            lines = []
            for msg in recent:
                formatted = _format_history_entry(msg, bot_username, update.effective_chat.id if update.effective_chat else None)
                speaker = "You" if formatted["role"] == "assistant" else None
                lines.append(f"{speaker}: {formatted['content']}" if speaker else formatted["content"])
            messages.append({
                "role": "system",
                "content": "Recent messages in the chat, for background only:\n" + "\n".join(lines)
            })

        thread_chat_id = update.effective_chat.id if update.effective_chat else None
        messages.extend(
            _format_history_entry(entry, bot_username, thread_chat_id) for entry in thread if entry.get("text")
        )
        quote = _quoted_text(update)
        if quote and thread:
            messages.append(_quote_context_message(quote))

    except Exception as e:
        from modules.logger import error_logger
        error_logger.error(f"Error getting context messages: {e}")
        
    return messages


async def get_chat_context(update: Optional[Update]) -> str:
    """
    Get recent chat messages as context for GPT requests.
    Retrieves the last CONTEXT_MESSAGES_COUNT messages from the chat log.
    
    Args:
        update: Telegram update object
        
    Returns:
        str: Recent chat messages concatenated
    """
    chat_id = "unknown"
    last_messages: List[str] = []
    
    if update and hasattr(update, 'effective_chat') and update.effective_chat:
        chat_id = str(update.effective_chat.id)
        log_path = get_daily_log_path(chat_id)
        if os.path.exists(log_path):
            with open(log_path, 'r', encoding='utf-8') as f:
                # Get the last N messages from the log file
                last_messages = f.readlines()[-CONTEXT_MESSAGES_COUNT:]

    return ' '.join(last_messages)


async def verify_api_key() -> bool:
    """
    Verify that the API key is properly configured.
    
    Returns:
        bool: Whether the API key is valid
    """
    if not Config.OPENROUTER_API_KEY or not Config.OPENROUTER_API_KEY.startswith("sk-"):
        error_logger.error("Invalid or missing API key")
        return False
    return True


async def verify_connectivity() -> str:
    """
    Verify internet connectivity.
    
    Returns:
        str: Connectivity status message
    """
    try:
        import socket
        socket.create_connection(("1.1.1.1", 53), timeout=3)
        general_logger.info("Internet connection verified")
        return "Connected"
    except OSError:
        general_logger.warning("Internet connectivity issue detected")
        return "No connectivity"


async def check_api_health() -> bool:
    """
    Check if the API endpoint is healthy.
    
    Returns:
        bool: Whether the API is healthy
    """
    try:
        api_endpoint = Config.OPENROUTER_BASE_URL if USE_OPENROUTER else "https://api.openai.com/v1"
        health_endpoint = f"{api_endpoint}/health" if USE_OPENROUTER else f"{api_endpoint}/models"
        
        async with httpx.AsyncClient(timeout=TIMEOUT_CONFIG) as http_client:
            api_status_response = await http_client.get(
                health_endpoint,
                headers={"Authorization": f"Bearer {Config.OPENROUTER_API_KEY}"}
            )
            is_healthy = api_status_response.status_code == 200
            if not is_healthy:
                general_logger.warning(f"API status check failed: {api_status_response.status_code}")
            return is_healthy
    except Exception as e:
        general_logger.warning(f"API health check failed: {str(e)}")
        return False


async def _complete_with_tools(
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    temperature: float,
    extra_tools: Optional[Dict[str, Tuple[Dict[str, Any], Callable[[Dict[str, Any]], Awaitable[str]]]]] = None,
) -> str:
    """Run a chat completion that may call the get_weather tool (plus any extra_tools, given as
    name -> (schema, handler)), returning the final text."""
    extra_tools = extra_tools or {}
    tools = [WEATHER_TOOL, *(schema for schema, _ in extra_tools.values())]
    final_kwargs: Dict[str, Any] = {}
    for _ in range(MAX_TOOL_ROUNDS):
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                tools=tools,
            )
        except httpx.HTTPStatusError as e:
            # Some models/providers reject the tools parameter; answer without it.
            if e.response is not None and e.response.status_code == 400:
                error_logger.warning(f"Model {model} rejected tools, retrying without them: {e}")
                break
            raise

        message = response["choices"][0]["message"]
        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            return (message.get("content") or "").strip()

        messages.append({
            "role": "assistant",
            "content": message.get("content"),
            "tool_calls": tool_calls,
        })
        for tool_call in tool_calls:
            extra = extra_tools.get(tool_call.get("function", {}).get("name"))
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.get("id"),
                "content": await (extra[1](tool_call) if extra else execute_tool_call(tool_call)),
            })
    else:
        # Out of tool rounds: tools stay declared (the history references them)
        # but the model must answer from the results it already has.
        final_kwargs = {"tools": tools, "tool_choice": "none"}

    response = await client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        **final_kwargs,
    )
    return (response["choices"][0]["message"].get("content") or "").strip()


ANALYZE_FORMAT_RULES = (
    "Formatting and wording: write 2-4 short paragraphs of plain prose, no headings or lists. "
    "Mark each username in bold as **username** without the @ sign, and only the username, never the words around it. "
    "Refer to this bot as \"бот\", never by its @username. "
    "Write natural, grammatical Ukrainian: no calques from Russian or English, no run-on sentences, "
    "and keep each sentence about one thing."
)


def _plural_uk(n: int, one: str, few: str, many: str) -> str:
    """Pick the Ukrainian plural form for n (1 повідомлення, 2 повідомлення, 5 повідомлень)."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _analysis_scope(count: int, date_str: str) -> str:
    """"86 повідомлень з останніх 110" for /analyze last N messages, else "86 повідомлень за сьогодні"."""
    word = _plural_uk(count, "повідомлення", "повідомлення", "повідомлень")
    last_n = re.fullmatch(r"останні (\d+) повідомлень", date_str)
    if last_n:
        return f"{count} {word} з останніх {last_n.group(1)}"
    return f"{count} {word} за {date_str}"


def _analysis_done_text(analyzed: int, date_str: str) -> str:
    """Status line once /analyze is done, e.g. "📊 Готово: проаналізовано 86 повідомлень з останніх 110."."""
    return f"📊 Готово: проаналізовано {_analysis_scope(analyzed, date_str)}."


def _split_reaction(text: str) -> Tuple[Optional[str], str]:
    """Split a reply into the reaction it asks for (see REACTION_RULE) and the text to send.
    A reply that is a lone reaction emoji counts as a reaction too."""
    text = text or ""
    match = _REACTION_MARKER_RE.search(text)
    if match:
        emoji = _REACTION_EMOJI.get(match.group(1).replace("\ufe0f", ""))
        rest = re.sub(r"[ \t]{2,}", " ", text[:match.start()] + text[match.end():]).strip()
        # An emoji Telegram does not offer as a reaction is kept as the text when nothing else is left
        return emoji, rest or ("" if emoji else match.group(1))
    emoji = _REACTION_EMOJI.get(text.strip().replace("\ufe0f", ""))
    if emoji:
        return emoji, ""
    return None, text


async def _react_to_message(message: Any, emoji: str) -> bool:
    """Put a reaction on the message; False if Telegram refused (e.g. reactions are limited in the chat)."""
    try:
        return bool(await message.set_reaction(ReactionTypeEmoji(emoji)))
    except TelegramError as e:
        general_logger.info(f"Could not react with {emoji}, replying with text instead: {e}")
        return False


async def _reply_markdown_or_plain(message: Any, text: str) -> Any:
    """Reply with the model's Markdown rendered as Telegram HTML; if Telegram rejects it, resend as plain text."""
    try:
        return await message.reply_text(markdown_to_telegram_html(text), parse_mode="HTML")
    except BadRequest as e:
        if "parse entities" not in str(e).lower():
            raise
        error_logger.warning(f"HTML send failed, retrying as plain text: {e}")
        return await message.reply_text(strip_markdown(text))


async def gpt_response(
    update: Update, 
    context: CallbackContext[Any, Any, Any, Any], 
    response_type: str = "command",
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    message_text_override: Optional[str] = None,
    return_text: bool = False,
    recent_chat: bool = False,
) -> Optional[str]:
    """
    Generate and send a GPT response based on the message context and configuration.
    If return_text is True, return the response as a string instead of sending it.
    recent_chat (bare /ask): answer from the latest chat messages, paging back with a tool.
    """
    try:
        if not (message_text_override or (update.message and update.message.text)):
            return None
        # Button presses have no message of their own: they can only ask for the text back
        if not update.message and not return_text:
            return None

        # Get chat configuration
        chat_id = str(update.effective_chat.id) if update.effective_chat else "unknown"
        chat_type = update.effective_chat.type if update.effective_chat else "unknown"
        chat_title = update.effective_chat.title if update.effective_chat else None
        chat_config = await get_shared_config_manager().get_config(chat_id, chat_type, chat_name=chat_title)

        # Patch: If response_type is 'analyze', use 'summary' system prompt instead
        effective_response_type = "summary" if response_type == "analyze" else response_type

        # Get response settings from config
        gpt_module = chat_config.get("config_modules", {}).get("gpt", {})
        
        # If GPT module is not configured, use default settings
        if not gpt_module:
            max_tokens = max_tokens or DEFAULT_MAX_TOKENS
            temperature = temperature or 0.7
            model = GPT_MODEL_TEXT
            system_prompt = DEFAULT_PROMPTS.get(effective_response_type, DEFAULT_PROMPTS["command"])
        else:
            # Check if module is disabled
            if not gpt_module.get("enabled", True):  # Default to enabled if not specified
                return None

            response_settings = gpt_module.get("overrides", {}).get(effective_response_type, {})

            # Use provided values or fall back to config values
            max_tokens = max_tokens or response_settings.get("max_tokens", DEFAULT_MAX_TOKENS)
            temperature = temperature or response_settings.get("temperature", 0.7)
            model = response_settings.get("model", GPT_MODEL_TEXT)

            # Get system prompt from config
            system_prompt = await get_system_prompt(effective_response_type, chat_config)

        if response_type == "analyze":
            system_prompt = f"{system_prompt}\n\n{ANALYZE_FORMAT_RULES}"
        
        # If the response type is a mention, clean the text to remove the bot's username
        if response_type == 'mention' and message_text_override:
            bot_username = f"@{context.bot.username}" if context.bot and context.bot.username else "PsychochauffeurBot"
            message_text_override = message_text_override.replace(bot_username, "").strip()

        # Get context messages (previous conversation history)
        context_messages = await get_context_messages(update, context, response_type, recent_chat=recent_chat)
        
        # Add the current message
        current_message = message_text_override or (update.message.text if update.message else "")
        if response_type in CONVERSATION_TYPES and update.effective_chat and update.effective_chat.type != "private":
            # In group conversations, tell the model who is talking
            # privacy.ANON_LABEL when the author has private mode on (/private)
            author = privacy.display_name(
                update.effective_user.id,
                update.effective_chat.id,
                update.effective_user.first_name or update.effective_user.username,
            ) if update.effective_user else None
            if author:
                current_message = f"{author}: {current_message}"
        current_user_message = {"role": "user", "content": current_message or ""}
        
        # Random responses: the current message is already the last history entry, so replace it
        if response_type == "random" and message_text_override and context_messages:
            for i in range(len(context_messages)-1, -1, -1):
                if context_messages[i]["role"] == "user":
                    context_messages[i]["content"] = message_text_override
                    break
            else:
                context_messages.append(current_user_message)
        else:
            # Add current message to the end of context messages
            context_messages.append(current_user_message)
        
        # Read the links in the current message and the conversation it continues
        if LINK_READER_ENABLED and response_type in LINK_READER_TYPES and update.message:
            link_context = await _link_context_message(update, current_message, context_messages)
            if link_context:
                context_messages.insert(len(context_messages) - 1, link_context)

        # Prepare messages for GPT
        messages = [
            {"role": "system", "content": system_prompt},
            *context_messages
        ]
        
        if effective_response_type in USER_FACING_TYPES:
            asker = privacy.user_name(
                update.effective_user, update.effective_chat.id if update.effective_chat else None
            )
            messages[0]["content"] = (
                f"{messages[0]['content']}\n\n{LANGUAGE_RULE}\n\n{CONTENT_RULE}\n\n"
                f"{current_context_rule(chat_title=chat_title, author=asker)}"
            )
            if _needs_privacy_rule(update, messages):
                messages[0]["content"] = f"{messages[0]['content']}\n\n{PRIVACY_RULE}"
        can_react = effective_response_type in REACTION_TYPES and bool(update.message) and not return_text
        if can_react:
            messages[0]["content"] = f"{messages[0]['content']}\n\n{REACTION_RULE}"
            if effective_response_type == "random":
                messages[0]["content"] = f"{messages[0]['content']} {RANDOM_REACTION_RULE}"

        # Call GPT API (with the weather tool for conversational response types)
        if effective_response_type in WEATHER_TOOL_RESPONSE_TYPES:
            messages[0]["content"] = f"{messages[0]['content']}\n\n{WEATHER_TOOL_RULES}"
            extra_tools = {}
            if WEB_SEARCH_ENABLED:
                messages[0]["content"] = f"{messages[0]['content']}\n\n{WEB_SEARCH_TOOL_RULES}"
                extra_tools[WEB_SEARCH_TOOL_NAME] = (WEB_SEARCH_TOOL, make_web_search_handler())
            if (
                not return_text
                and effective_response_type != "random"
                and update.message
                and context.bot_data
                and context.bot_data.get("video_downloader")
            ):
                messages[0]["content"] = f"{messages[0]['content']}\n\n{SEND_SONG_TOOL_RULES}"
                extra_tools[SEND_SONG_TOOL_NAME] = (SEND_SONG_TOOL, make_send_song_handler(update, context))
            if recent_chat:
                lines = _chat_history_lines(update, context.bot.username if context.bot else None)
                if len(lines) > ASK_CHAT_PAGE_SIZE:
                    extra_tools[ASK_CHAT_TOOL_NAME] = (ASK_CHAT_TOOL, _ask_chat_tool_handler(lines))
            response_text = await _complete_with_tools(model, messages, max_tokens, temperature, extra_tools)
        else:
            response = await client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature
            )
            response_text = (response["choices"][0]["message"].get("content") or "").strip()
        response_text = sanitize_response_text(response_text, keep_cjk=_asks_for_cjk(messages))
        reaction, response_text = _split_reaction(response_text) if can_react else (None, response_text)
        
        # Check if response is too long for Telegram
        if len(response_text) > MAX_TELEGRAM_MESSAGE_LENGTH:
            # Truncate the response and add a note
            truncated_text = response_text[:MAX_TELEGRAM_MESSAGE_LENGTH - 100]  # Leave room for the note
            response_text = f"{truncated_text}\n\n[Message truncated due to length limit]"
            error_logger.warning(f"Response truncated from {len(response_text)} to {MAX_TELEGRAM_MESSAGE_LENGTH} characters")
        
        # Log the response
        bot_username = context.bot.username if context.bot and context.bot.username else "PsychochauffeurBot"
        chat_logger.info(
            f"[react:{reaction}] {response_text}".strip() if reaction else response_text,
            extra={
                'chat_id': update.effective_chat.id if update.effective_chat else "unknown",
                'chattitle': update.effective_chat.title if update.effective_chat and update.effective_chat.title else f"Private_{chat_id}",
                'chat_type': update.effective_chat.type if update.effective_chat else "unknown",
                'username': bot_username
            }
        )
        
        if return_text:
            return str(response_text) if response_text else None
        else:
            sent_message = None
            if update.message and reaction and not await _react_to_message(update.message, reaction):
                # Reactions refused in this chat: a reaction-only reply is sent as the emoji instead
                response_text = response_text or reaction
                reaction = None
            if update.message and response_text:
                sent_message = await _reply_markdown_or_plain(update.message, response_text)
                # Same dog sticker as for user messages when the assistant posts an AliExpress link
                await send_aliexpress_sticker_if_needed(sent_message or update.message, response_text)

            # Store bot response in chat history for context; is_gpt lets replies to it continue the conversation
            from modules.utils import chat_history_manager
            if update.effective_chat:
                # Kept in REACTION_RULE's form so later turns see which reactions the bot gave
                chat_history_manager.add_message(update.effective_chat.id, {
                    'text': f"[react:{reaction}] {response_text}".strip() if reaction else response_text,
                    'is_user': False,
                    'is_gpt': True,
                    'user_id': None,
                    'message_id': getattr(sent_message, 'message_id', None),
                    'reply_to_message_id': update.message.message_id if update.message else None,
                    'timestamp': update.message.date if update.message else None
                })
            return None
        
    except Exception as e:
        await handle_error(e, update, return_text=return_text)
        return None


async def ask_gpt_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the /ask command."""
    prompt = ""
    if update.message and update.message.text:
        command_parts = update.message.text.split(' ', 1)
        if len(command_parts) > 1:
            prompt = command_parts[1]

    recent_chat = False
    if not prompt:
        from modules.utils import chat_history_manager
        reply = update.message.reply_to_message if update.message else None
        if reply and (reply.text or reply.caption):
            # A bare /ask sent as a reply asks about the replied-to message
            prompt = "Дай відповідь на це повідомлення."
        elif update.effective_chat and any(
            msg.get("text") for msg in chat_history_manager.get_history(update.effective_chat.id)
        ):
            # Otherwise it asks about what the chat was just talking about
            prompt = ASK_CHAT_PROMPT
            recent_chat = True
        else:
            prompt = "Привіт! Як я можу вам допомогти?"

    # Commands are not stored by the message handler; keep the question in history so that
    # replying to the answer can continue the conversation with it as context
    # (not the stand-in prompt of a bare /ask, which would show up as chat for the next one)
    from modules.utils import chat_history_manager
    if update.message and update.effective_chat and not recent_chat:
        user = update.message.from_user
        chat_history_manager.add_message(update.effective_chat.id, {
            'text': prompt,
            'is_user': True,
            'user_id': user.id if user else None,
            'author': (user.first_name or user.username) if user else None,
            'message_id': update.message.message_id,
            'reply_to_message_id': None,
            'timestamp': update.message.date
        })

    await gpt_response(update, context, response_type="command", message_text_override=prompt, recent_chat=recent_chat)


async def answer_from_gpt(
    prompt: str, 
    update: Optional[Update] = None, 
    context: Optional[CallbackContext[Any, Any, Any, Any]] = None,  
    return_text: bool = False
) -> Optional[str]:
    """
    Ask GPT for a response. Alias for gpt_response.
    
    Args:
        prompt: User prompt
        update: Telegram update object
        context: Telegram callback context
        return_text: Whether to return the response text
        
    Returns:
        Optional[str]: GPT response if return_text is True, otherwise None
    """
    if not update or not context:
        if return_text:
            # For testing purposes, create a minimal mock response
            try:
                # Get API key from config
                global_config = await get_shared_config_manager().get_config("global", "global")
                api_key = global_config.get("config_modules", {}).get("gpt", {}).get("api_key")
                
                if not api_key:
                    return None
                
                client = AsyncOpenAI(api_key=api_key)
                response = await client.chat.completions.create(
                    model="gpt-3.5-turbo",
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=150
                )
                
                return str(response.choices[0].message.content)
            except Exception:
                return None
        return None
        
    # Call gpt_response with the new signature
    result = await gpt_response(update, context, response_type="command", return_text=return_text)
    return result if return_text else None


async def log_user_response(update: Update, response_text: str) -> None:
    """
    Send a GPT response to the user and log it.
    
    Args:
        update: Telegram update object
        response_text: Response text to send
    """
    user_id = update.message.from_user.id if update.message and update.message.from_user else "unknown"
    chat_id = update.effective_chat.id if update.effective_chat else "unknown"
    general_logger.info(f"Sending GPT response to user {user_id} in chat {chat_id}")
    if update.message:
        await update.message.reply_text(response_text)


async def handle_error(
    e: Exception, 
    update: Optional[Update], 
    return_text: bool
) -> None:
    """
    Handle errors in GPT-related functions.
    
    Args:
        e: The exception that occurred
        update: Telegram update object (optional)
        return_text: Whether to return text instead of sending a message
    """
    # Telegram failed to deliver our reply (bad formatting, rate limit, Telegram outage):
    # the GPT API answered fine, so network diagnostics would point at the wrong cause.
    if isinstance(e, TelegramError):
        diagnosis = "Telegram send error"
    else:
        diagnosis = await ensure_api_connectivity()

    # Determine feedback message based on diagnosis
    if diagnosis == "Telegram send error":
        feedback_message = "Вибачте, не вдалося надіслати відповідь. Спробуйте ще раз."
    elif diagnosis == "No internet connectivity":
        feedback_message = "Вибачте, відсутнє з'єднання з Інтернетом. Спробуйте пізніше."
    elif diagnosis == "DNS resolution issues":
        feedback_message = "Вибачте, проблема з DNS-розпізнаванням. Спробуйте пізніше."
    elif diagnosis == "API endpoint unreachable":
        feedback_message = "Вибачте, сервіс GPT тимчасово недоступний. Спробуйте пізнише."
    else:
        feedback_message = "Вибачте, помилка з'єднання з сервісом GPT. Спробуйте пізнише."
    
    # Create context with relevant information
    context = {
        "function": "gpt_response",
        "return_text": return_text,
        "user_id": update.effective_user.id if update and hasattr(update, 'effective_user') and update.effective_user else None,
        "chat_id": update.effective_chat.id if update and hasattr(update, 'effective_chat') and update.effective_chat else None,
        "error_diagnostic": diagnosis,
    }

    # Handle the error with our standardized system
    await ErrorHandler.handle_error(
        error=e,
        update=update,
        context=None,  # ErrorHandler expects CallbackContext, not dict
        feedback_message=feedback_message,
        propagate=True
    )


async def gpt_summary_function(messages: List[str]) -> str:
    """
    Generate a summary of messages using GPT.
    
    Args:
        messages: List of messages to summarize
        
    Returns:
        str: Summary text
    """
    try:
        # Join the messages into a single string
        messages_text = "\n".join(messages)

        # Create the prompt for GPT
        prompt = f"Підсумуйте наступні повідомлення:\n\n{messages_text}\n\nПідсумок:"

        # Get system prompt and model from config or use default
        system_prompt = DEFAULT_PROMPTS["gpt_summary"]  # Default fallback
        model = GPT_MODEL_TEXT  # Default fallback
        try:
            chat_config = await get_shared_config_manager().get_config()
            system_prompt = await get_system_prompt("gpt_summary", chat_config)
            # Get model from config
            gpt_module = chat_config.get("config_modules", {}).get("gpt", {})
            response_settings = gpt_module.get("overrides", {}).get("summary", {})
            model = response_settings.get("model", GPT_MODEL_TEXT)
        except Exception as e:
            error_logger.error(f"Failed to load config for summary: {e}")

        # Call the API to get the summary
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            max_tokens=SUMMARY_MAX_TOKENS,
            temperature=0.4
        )

        # Extract the summary from the response
        summary = sanitize_response_text(response["choices"][0]["message"]["content"])
        return str(summary) if summary else "No summary available"
    except Exception as e:
        error_logger.error(f"Error in GPT summarization: {e}")
        return "Не вдалось згенерувати підсумок."


async def summarize_messages(messages: List[str]) -> str:
    """
    Wrapper for gpt_summary_function with error handling.
    
    Args:
        messages: List of messages to summarize
        
    Returns:
        str: Summary text
    """
    try:
        summary = await gpt_summary_function(messages)
        return summary
    except Exception as e:
        error_logger.error(f"Error summarizing messages: {e}")
        return "Could not generate summary."


async def analyze_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Analyze chat messages based on various criteria and provide a summary.
    Enhanced with flexible date parsing, comprehensive error handling, and detailed logging.
    
    Supported syntaxes:
    - /analyze: Analyze today's messages
    - /analyze last <number> messages: Analyze last N messages
    - /analyze last <number> days: Analyze messages from last N days
    - /analyze period <date1> <date2>: Analyze messages in date range (supports DD-MM-YYYY, YYYY-MM-DD, DD/MM/YYYY, DD.MM.YYYY)
    - /analyze date <date>: Analyze messages for specific date (supports DD-MM-YYYY, YYYY-MM-DD, DD/MM/YYYY, DD.MM.YYYY)
    
    Args:
        update: Telegram update object
        context: Telegram callback context
    """
    # Import DateParser from utils
    from modules.utils import DateParser
    
    # Get chat and user info
    chat_id = int(update.effective_chat.id) if update.effective_chat else 0
    user_id = int(update.effective_user.id) if update.effective_user else 0
    username = update.effective_user.username if update.effective_user and update.effective_user.username else f"ID:{user_id}"
    
    # Log command execution start
    general_logger.info(
        f"Analyze command started - Chat: {chat_id}, User: {username} ({user_id}), "
        f"Args: {context.args if context.args else 'None'}"
    )
    
    # Performance monitoring
    start_time = datetime.now()
    
    try:
        # Admin-only cache flush
        if context.args and context.args[0].lower() == "flush-cache":
            member = await update.effective_chat.get_member(int(user_id)) if update.effective_chat and isinstance(user_id, (int, str)) else None
            if not (member and member.status in ("administrator", "creator")):
                error_message = "❌ Тільки адміністратор може очищати кеш аналізу."
                general_logger.warning(f"Non-admin user {username} attempted cache flush in chat {chat_id}")
                if update.message:
                    await update.message.reply_text(error_message)
                return
            if update.effective_chat:
                await Database.invalidate_analysis_cache(chat_id)
            success_message = "✅ Кеш аналізу очищено для цього чату."
            general_logger.info(f"Cache flushed by admin {username} in chat {chat_id}")
            if update.message:
                await update.message.reply_text(success_message)
            return

        # Check database connectivity before proceeding
        try:
            db_healthy = await Database.health_check()
            if not db_healthy:
                error_message = (
                    "❌ Проблема з підключенням до бази даних. "
                    "Спробуйте пізніше або зверніться до адміністратора."
                )
                error_logger.error(f"Database health check failed for analyze command in chat {chat_id}")
                if update.message:
                    await update.message.reply_text(error_message)
                return
        except Exception as db_error:
            error_message = (
                "❌ Не вдається підключитися до бази даних. "
                "Спробуйте пізніше або зверніться до адміністратора."
            )
            error_logger.error(f"Database connection error in analyze command: {db_error}", exc_info=True)
            if update.message:
                await update.message.reply_text(error_message)
            return

        # Get config
        cache_cfg = get_shared_config_manager().get_analysis_cache_config()
        cache_enabled = cache_cfg["enabled"]
        cache_ttl = cache_cfg["ttl"]

        # Initialize variables
        messages = []
        date_str = "сьогодні"
        time_period_key = None

        # Parse command arguments with enhanced validation
        if not context.args:
            # Default: analyze today's messages
            general_logger.info(f"Analyzing today's messages for chat {chat_id}")
            messages = await get_messages_for_chat_today(chat_id)
            time_period_key = "today"
        else:
            args = context.args
            command_type = args[0].lower()
            
            if command_type == "last":
                # Handle "last N messages/days" commands
                if len(args) < 3:
                    error_message = (
                        "❌ Неправильний формат команди. Використовуйте:\n"
                        "/analyze last <число> messages\n"
                        "або\n"
                        "/analyze last <число> days\n\n"
                        "Приклад: /analyze last 10 messages"
                    )
                    general_logger.warning(f"Invalid 'last' command format from user {username}: {args}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
                try:
                    number = int(args[1])
                    if number <= 0:
                        raise ValueError("Number must be positive")
                    if number > 10000:  # Reasonable limit
                        raise ValueError("Number too large (max 10000)")
                except ValueError as e:
                    error_message = (
                        "❌ Будь ласка, вкажіть коректне число (1-10000).\n"
                        "Приклад: /analyze last 50 messages"
                    )
                    general_logger.warning(f"Invalid number in 'last' command from user {username}: {args[1]} - {e}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
                unit = args[2].lower()
                if unit == "messages":
                    general_logger.info(f"Analyzing last {number} messages for chat {chat_id}")
                    messages = await get_last_n_messages_in_chat(chat_id, number)
                    date_str = f"останні {number} повідомлень"
                    time_period_key = f"last_{number}_messages"
                elif unit == "days":
                    general_logger.info(f"Analyzing last {number} days for chat {chat_id}")
                    messages = await get_messages_for_chat_last_n_days(chat_id, number)
                    date_str = f"останні {number} {_plural_uk(number, 'день', 'дні', 'днів')}"
                    time_period_key = f"last_{number}_days"
                else:
                    error_message = (
                        "❌ Неправильний формат команди. Використовуйте:\n"
                        "/analyze last <число> messages\n"
                        "або\n"
                        "/analyze last <число> days\n\n"
                        "Приклади:\n"
                        "• /analyze last 20 messages\n"
                        "• /analyze last 7 days"
                    )
                    general_logger.warning(f"Invalid unit in 'last' command from user {username}: {unit}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
            elif command_type == "period":
                # Handle date range analysis with flexible date parsing
                if len(args) != 3:
                    error_message = (
                        "❌ Неправильний формат команди. Використовуйте:\n"
                        "/analyze period <дата1> <дата2>\n\n"
                        "Підтримувані формати дат:\n"
                        "• YYYY-MM-DD (наприклад: 2024-01-15)\n"
                        "• DD-MM-YYYY (наприклад: 15-01-2024)\n"
                        "• DD/MM/YYYY (наприклад: 15/01/2024)\n"
                        "• DD.MM.YYYY (наприклад: 15.01.2024)\n\n"
                        "Приклад: /analyze period 01-01-2024 31-01-2024"
                    )
                    general_logger.warning(f"Invalid 'period' command format from user {username}: {args}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
                try:
                    # Use DateParser for flexible date parsing
                    start_date, end_date = DateParser.validate_date_range(args[1], args[2])
                    
                    # Additional validation for reasonable date ranges
                    date_diff = (end_date - start_date).days
                    if date_diff > 365:  # More than a year
                        raise ValueError("Date range too large (max 365 days)")
                    
                    general_logger.info(f"Analyzing period {start_date} to {end_date} for chat {chat_id}")
                    messages = await get_messages_for_chat_date_period(
                        int(chat_id) if isinstance(chat_id, (int, str)) and str(chat_id).isdigit() else 0, 
                        start_date, 
                        end_date
                    )
                    date_str = f"період {DateParser.format_date_for_display(start_date)} - {DateParser.format_date_for_display(end_date)}"
                    time_period_key = f"period_{start_date}_{end_date}"
                    
                except ValueError as e:
                    error_message = (
                        f"❌ Помилка в датах: {str(e)}\n\n"
                        "Підтримувані формати:\n"
                        "• YYYY-MM-DD (наприклад: 2024-01-15)\n"
                        "• DD-MM-YYYY (наприклад: 15-01-2024)\n"
                        "• DD/MM/YYYY (наприклад: 15/01/2024)\n"
                        "• DD.MM.YYYY (наприклад: 15.01.2024)\n\n"
                        "Переконайтеся, що початкова дата передує кінцевій."
                    )
                    general_logger.warning(f"Date parsing error in 'period' command from user {username}: {args[1]}, {args[2]} - {e}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
            elif command_type == "date":
                # Handle single date analysis with flexible date parsing
                if len(args) != 2:
                    error_message = (
                        "❌ Неправильний формат команди. Використовуйте:\n"
                        "/analyze date <дата>\n\n"
                        "Підтримувані формати дат:\n"
                        "• YYYY-MM-DD (наприклад: 2024-01-15)\n"
                        "• DD-MM-YYYY (наприклад: 15-01-2024)\n"
                        "• DD/MM/YYYY (наприклад: 15/01/2024)\n"
                        "• DD.MM.YYYY (наприклад: 15.01.2024)\n\n"
                        "Приклад: /analyze date 15-01-2024"
                    )
                    general_logger.warning(f"Invalid 'date' command format from user {username}: {args}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
                    
                try:
                    # Use DateParser for flexible date parsing
                    target_date = DateParser.parse_date(args[1])
                    
                    # Ensure chat_id is passed as is, don't convert to 0 if not a number
                    chat_id_to_use = chat_id
                    if isinstance(chat_id, (int, str)) and str(chat_id).isdigit():
                        chat_id_to_use = int(chat_id)
                        
                    general_logger.info(f"Analyzing date {target_date} for chat {chat_id_to_use}")
                    messages = await get_messages_for_chat_single_date(
                        chat_id_to_use,
                        target_date
                    )
                    date_str = DateParser.format_date_for_display(target_date)
                    time_period_key = f"date_{target_date}"
                    
                except ValueError as e:
                    error_message = (
                        f"❌ Неправильний формат дати: {str(e)}\n\n"
                        "Підтримувані формати:\n"
                        "• YYYY-MM-DD (наприклад: 2024-01-15)\n"
                        "• DD-MM-YYYY (наприклад: 15-01-2024)\n"
                        "• DD/MM/YYYY (наприклад: 15/01/2024)\n"
                        "• DD.MM.YYYY (наприклад: 15.01.2024)\n\n"
                        "Приклад: /analyze date 15-01-2024"
                    )
                    general_logger.warning(f"Date parsing error in 'date' command from user {username}: {args[1]} - {e}")
                    if update.message:
                        await update.message.reply_text(error_message)
                    return
            else:
                # Unknown command type
                error_message = (
                    "❌ Невідомий тип команди аналізу.\n\n"
                    "Підтримувані команди:\n"
                    "• /analyze - аналіз сьогоднішніх повідомлень\n"
                    "• /analyze last <число> messages - аналіз останніх N повідомлень\n"
                    "• /analyze last <число> days - аналіз останніх N днів\n"
                    "• /analyze date <дата> - аналіз конкретної дати\n"
                    "• /analyze period <дата1> <дата2> - аналіз періоду"
                )
                general_logger.warning(f"Unknown command type from user {username}: {command_type}")
                if update.message:
                    await update.message.reply_text(error_message)
                return
        if not messages:
            no_messages_text = f"📊 Немає повідомлень для аналізу за {date_str}."
            general_logger.info(f"No messages found for analysis in chat {chat_id} for period: {date_str}")
            if update.message:
                await update.message.reply_text(no_messages_text)
            return

        # Format messages for GPT analysis
        messages_text = []
        for timestamp, sender, text in messages:
            if text:
                time_str = timestamp.strftime('%H:%M')
                messages_text.append(f"[{time_str}] {sender}: {text}")
        
        analysis_text = "\n".join(messages_text)
        message_content_hash = hashlib.sha256(analysis_text.encode("utf-8")).hexdigest()
        
        general_logger.info(f"Formatted {len(messages_text)} messages for analysis in chat {chat_id}")

        # Check cache
        if cache_enabled and time_period_key:
            try:
                cached = await Database.get_analysis_cache(chat_id, time_period_key, message_content_hash, cache_ttl)
                if cached:
                    general_logger.info(f"Returning cached analysis for chat {chat_id}, key: {time_period_key}")
                    if update.message:
                        await _reply_markdown_or_plain(update.message, f"⚡️ (З кешу)\n{cached}")
                    return
            except Exception as cache_error:
                error_logger.warning(f"Cache retrieval failed for chat {chat_id}: {cache_error}")
                # Continue without cache

        # Send initial status message
        status_message = None
        try:
            if update.message:
                status_message = await update.message.reply_text(
                    f"🔄 Аналізую {_analysis_scope(len(messages_text), date_str)}..."
                )
        except Exception as status_error:
            error_logger.warning(f"Failed to send status message: {status_error}")

        # Get GPT analysis with error handling
        gpt_result = None
        try:
            general_logger.info(f"Requesting GPT analysis for {len(messages_text)} messages in chat {chat_id}")
            gpt_result = await gpt_response(
                update, 
                context, 
                response_type="analyze", 
                message_text_override=analysis_text, 
                return_text=True
            )
            
            if not gpt_result or gpt_result.strip() == "":
                gpt_result = "❌ Не вдалося отримати аналіз від GPT. Спробуйте пізніше."
                error_logger.warning(f"Empty GPT response for chat {chat_id}")
            else:
                general_logger.info(f"GPT analysis completed successfully for chat {chat_id}")
                
        except Exception as gpt_error:
            gpt_result = (
                "❌ Виникла помилка при отриманні аналізу від GPT. "
                "Можливо, сервіс тимчасово недоступний. Спробуйте пізніше."
            )
            error_logger.error(f"GPT analysis failed for chat {chat_id}: {gpt_error}", exc_info=True)

        # Store successful result in cache
        if cache_enabled and time_period_key and gpt_result and not gpt_result.startswith("❌"):
            try:
                await Database.set_analysis_cache(chat_id, time_period_key, message_content_hash, gpt_result)
                general_logger.info(f"Analysis cached for chat {chat_id}, key: {time_period_key}")
            except Exception as cache_error:
                error_logger.warning(f"Failed to cache analysis for chat {chat_id}: {cache_error}")

        # Update status message
        try:
            if status_message:
                await status_message.edit_text(_analysis_done_text(len(messages_text), date_str))
        except Exception as edit_error:
            error_logger.warning(f"Failed to edit status message: {edit_error}")

        # Send the analysis result
        try:
            if update.message and gpt_result:
                await _reply_markdown_or_plain(update.message, gpt_result)

                # Log successful completion
                execution_time = (datetime.now() - start_time).total_seconds()
                general_logger.info(
                    f"Analyze command completed successfully - Chat: {chat_id}, User: {username}, "
                    f"Messages: {len(messages_text)}, Period: {date_str}, "
                    f"Execution time: {execution_time:.2f}s"
                )
        except Exception as send_error:
            error_logger.error(f"Failed to send analysis result to chat {chat_id}: {send_error}", exc_info=True)
            # Try to send a simple error message
            try:
                if update.message:
                    await update.message.reply_text(
                        "❌ Аналіз завершено, але виникла помилка при відправці результату."
                    )
            except Exception as fallback_error:
                error_logger.warning(f"Failed to send fallback error message: {fallback_error}")

    except Exception as e:
        # Comprehensive error handling for any unexpected errors
        execution_time = (datetime.now() - start_time).total_seconds()
        error_context = {
            "chat_id": chat_id,
            "user_id": user_id,
            "username": username,
            "command_args": context.args if context.args else None,
            "execution_time": execution_time
        }

        error_logger.error(
            f"Unexpected error in analyze command: {e}",
            extra=error_context,
            exc_info=True
        )
        
        # Determine appropriate error message based on error type
        if "database" in str(e).lower() or "connection" in str(e).lower():
            user_error_message = (
                "❌ Проблема з підключенням до бази даних. "
                "Спробуйте пізніше або зверніться до адміністратора."
            )
        elif "timeout" in str(e).lower():
            user_error_message = (
                "❌ Операція перевищила час очікування. "
                "Спробуйте з меншим обсягом даних або пізніше."
            )
        else:
            user_error_message = (
                "❌ Виникла несподівана помилка при аналізі повідомлень. "
                "Спробуйте пізніше або зверніться до адміністратора."
            )
        
        try:
            if update.message:
                await update.message.reply_text(user_error_message)
        except Exception as send_error:
            error_logger.error(f"Failed to send error message to user: {send_error}")
            
        # Log final error summary
        general_logger.error(
            f"Analyze command failed - Chat: {chat_id}, User: {username}, "
            f"Error: {str(e)[:100]}, Execution time: {execution_time:.2f}s"
        )

async def initialize_gpt() -> None:
    """Initialize GPT module."""
    await get_shared_config_manager().initialize()

async def handle_photo_analysis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Automatically analyzes any photo sent to the chat if enabled in configuration.
    Logs the description to the database and text logs silently.
    """
    if not update.message or not update.effective_chat:
        return

    try:
        # Get chat configuration
        chat_id = str(update.effective_chat.id)
        chat_type = update.effective_chat.type
        chat_title = update.effective_chat.title if update.effective_chat else None
        chat_config = await get_shared_config_manager().get_config(chat_id, chat_type, chat_name=chat_title)

        # Check if image analysis is enabled for this chat
        # Default to False if image_analysis config is missing or not explicitly enabled
        image_analysis_config = chat_config.get("config_modules", {}).get("gpt", {}).get("overrides", {}).get("image_analysis", {})
        if not image_analysis_config or not image_analysis_config.get("enabled", False):
            general_logger.info(f"Image analysis is disabled for chat {chat_id} (missing or not enabled in config), skipping photo analysis")
            return

        # Get the highest resolution photo
        photo = update.message.photo[-1]
        
        # Download the photo
        photo_file = await photo.get_file()
        image_bytes = await photo_file.download_as_bytearray()

        general_logger.info(f"Automatically analyzing photo in chat {chat_id}")

        # Analyze the image (this also logs to the .txt file)
        description = await analyze_image(bytes(image_bytes), update, context)

        # Save the description to the database, linked to the original message
        await Database.save_image_analysis_as_message(update.message, description)
        
        general_logger.info(f"Successfully saved image analysis for chat {chat_id}")

    except Exception as e:
        # Log the error, but do not notify the user to keep it silent
        error_logger.error(f"Error during automatic photo analysis: {e}", exc_info=True)

# Add this at the end of the file
__all__ = [
    'gpt_response', 'ask_gpt_command', 'answer_from_gpt', 'analyze_image', 
    'analyze_command', 'initialize_gpt', 'handle_photo_analysis'
]