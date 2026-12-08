"""TLDR command handler — fetches URL content or summarizes replied message text."""

import re
from urllib.parse import urlparse

from telegram import Update
from telegram.ext import ContextTypes

from config_v2.manager import config_manager, get_config
from config_v2.schema import GPTConfig
from modules.gpt import GPT_MODEL_TEXT, client
from modules.link_reader import REDDIT_DOMAIN_PATTERN, fetch_url_text, fetch_x_post_text
from modules.logger import error_logger
from modules.social_images import is_x_url

CHUNK_SIZE = 4000
MAX_CONTENT_LENGTH = 40_000
URL_PATTERN = re.compile(r"https?://\S+")

# Reddit blocks anonymous requests from server IPs, so its failures get their own explanation
REDDIT_BLOCKED = "Reddit не пускає бота до постів."
REDDIT_HINT = "Скопіюйте текст поста в повідомлення і дайте /tldr у відповідь на нього."

_SYSTEM_PROMPTS = {
    "ukrainian": "Ти асистент, який підсумовує контент. Надай стислий та інформативний підсумок українською мовою.",
    "english": "You are a summarization assistant. Provide a concise and informative summary in English.",
    "original": "You are a summarization assistant. Provide a concise and informative summary. Preserve the original language of the content.",
}

_CHUNK_PROMPTS = {
    "ukrainian": "Підсумуй цю частину тексту стисло українською:",
    "english": "Summarize this part of the text concisely in English:",
    "original": "Summarize this part of the text concisely, preserving the original language:",
}

_MERGE_PROMPTS = {
    "ukrainian": "Об'єднай ці часткові підсумки в один зв'язний підсумок українською мовою:",
    "english": "Combine these partial summaries into one coherent summary in English:",
    "original": "Combine these partial summaries into one coherent summary, preserving the original language:",
}


async def _fetch_url_text(url: str) -> str | None:
    """Readable text of the linked page (X post, Reddit post or web page), or None."""
    if is_x_url(url):
        return await fetch_x_post_text(url, timeout=15)
    return await fetch_url_text(url, MAX_CONTENT_LENGTH, timeout=15.0)


async def _gpt_call(system_prompt: str, user_content: str) -> str | None:
    """Make a single GPT call and return the response text."""
    try:
        response = await client.chat.completions.create(
            model=GPT_MODEL_TEXT,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            max_tokens=500,
            temperature=0.4,
        )
        return response["choices"][0]["message"]["content"].strip() or None
    except Exception as e:
        error_logger.error(f"GPT call failed in tldr: {e}")
        return None


async def _summarize_chunked(text: str, lang: str) -> str:
    """Chunk text, summarize each chunk, then merge into a final summary."""
    chunks = [text[i : i + CHUNK_SIZE] for i in range(0, len(text), CHUNK_SIZE)]
    system_prompt = _SYSTEM_PROMPTS[lang]
    chunk_prompt = _CHUNK_PROMPTS[lang]

    if len(chunks) == 1:
        result = await _gpt_call(system_prompt, f"{chunk_prompt}\n\n{chunks[0]}")
        return result or "Не вдалося згенерувати підсумок."

    chunk_summaries = []
    for i, chunk in enumerate(chunks):
        summary = await _gpt_call(
            system_prompt,
            f"{chunk_prompt} ({i + 1}/{len(chunks)})\n\n{chunk}",
        )
        if summary:
            chunk_summaries.append(summary)

    if not chunk_summaries:
        return "Не вдалося згенерувати підсумок."
    if len(chunk_summaries) == 1:
        return chunk_summaries[0]

    merge_prompt = _MERGE_PROMPTS[lang]
    merged = await _gpt_call(
        system_prompt,
        f"{merge_prompt}\n\n" + "\n\n---\n\n".join(chunk_summaries),
    )
    return merged or "\n\n".join(chunk_summaries)


def _parse_args(args: list | None) -> tuple[str, str | None]:
    """Language and inline URL from the command's arguments, in any order."""
    lang = "ukrainian"
    inline_url: str | None = None
    for arg in args or []:
        lowered = arg.lower()
        if lowered in ("english", "original"):
            lang = lowered
        elif inline_url is None and URL_PATTERN.match(arg):
            inline_url = arg
    return lang, inline_url


async def tldr_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Summarize a replied-to message or a URL.

    Usage: /tldr [english|original] as a reply, or /tldr [english|original] <link>.
    """
    if not update.message:
        return

    lang, inline_url = _parse_args(context.args)
    replied = update.message.reply_to_message

    if not inline_url and not replied:
        await update.message.reply_text(
            "Використовуйте /tldr у відповідь на повідомлення або посилання, або /tldr <посилання>.\n"
            "Мова: /tldr (укр), /tldr english, /tldr original"
        )
        return

    # Respect per-chat GPT enable/disable config
    if update.effective_chat:
        chat_id = str(update.effective_chat.id)
        try:
            await config_manager().ensure_chat(
                chat_id,
                update.effective_chat.type,
                update.effective_chat.title or "",
            )
        except AssertionError:
            pass
        gpt_cfg = await get_config(chat_id, GPTConfig)
        if not gpt_cfg.enabled:
            return

    # A link given with the command wins over the replied-to message
    if inline_url:
        replied_text = inline_url
    elif replied:
        replied_text = replied.text or replied.caption or ""
    else:
        replied_text = ""
    url_match = URL_PATTERN.search(replied_text)

    status_msg = await update.message.reply_text("🔄 Читаю та аналізую...")

    content: str | None = None
    url_error: str | None = None
    url_hint = ""

    if url_match:
        url = url_match.group(0).rstrip(".,;)")
        content = await _fetch_url_text(url)
        if content is None:
            if REDDIT_DOMAIN_PATTERN.match(url):
                url_error, url_hint = REDDIT_BLOCKED, f"\n{REDDIT_HINT}"
            else:
                url_error = f"Не вдалося завантажити сторінку ({urlparse(url).netloc or url[:60]})."

    # Fallback text is the message minus any bare URL (no point asking GPT to summarize a URL string)
    non_url_text = URL_PATTERN.sub("", replied_text).strip()
    text_to_summarize = content or non_url_text or replied_text

    if not text_to_summarize:
        await status_msg.edit_text("❌ Немає тексту для підсумовування.")
        return

    if url_error:
        if non_url_text:
            await update.message.reply_text(f"⚠️ {url_error} Підсумовую текст повідомлення.")
        else:
            await status_msg.edit_text(f"❌ {url_error}{url_hint}")
            return

    summary = await _summarize_chunked(text_to_summarize, lang)

    try:
        await status_msg.edit_text(summary)
    except Exception:
        await update.message.reply_text(summary)
