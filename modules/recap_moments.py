"""
Key chat moments for the recap: which messages got the most reactions and replies,
and who wrote the most.

The counts come from SQL and are rendered by code, so they are exact. The LLM sees
them next to each message as a hint of what mattered, and picks only the funniest one,
unless laughing reactions already settle it.
"""

import asyncio
import html
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from modules import privacy
from modules.chat_analysis import recap_window
from modules.const import KYIV_TZ
from modules.database import Database
from modules.image_recognition import ImageRef, describe_image
from modules.logger import error_logger

# A single reaction or reply does not make a message a highlight.
MIN_REACTIONS = 2
MIN_REPLIES = 2
# From this many laughing reactions on, the chat decides what was funniest, not the LLM.
MIN_LAUGHS = 2
# A picture is worth describing from this many reactions and replies together, the most popular first.
MIN_IMAGE_ENGAGEMENT = 2
MAX_RECAP_IMAGES = int(os.getenv("RECAP_MAX_IMAGES", "10"))
_IMAGE_CONCURRENCY = 4

QUOTE_MAX_CHARS = 120
# A joke needs its punchline, so the funniest message is cut only if it is a wall of text.
FUNNIEST_MAX_CHARS = 1000
LAUGH_EMOJIS = frozenset("😁🤣😂😹")

# Shown for messages that are not stored: media without a caption, and the bot's own posts.
UNKNOWN_MESSAGE_LABEL = "медіа або допис бота"

# The LLM names the funniest message with [[funny:ID]]; code cuts the marker out.
_FUNNY_REF_RE = re.compile(r"\[\[\s*funny\s*:\s*#?(\d+)\s*\]\]")


@dataclass
class Moment:
    """A message worth showing. sender is None when its author is unknown."""

    message_id: int
    sender: str | None
    text: str


@dataclass
class Engagement:
    """Reactions, replies and activity over the recap period."""

    reactions: dict[int, int] = field(default_factory=dict)
    emojis: dict[int, Counter[str]] = field(default_factory=dict)
    replies: dict[int, int] = field(default_factory=dict)
    top_reacted: Moment | None = None
    top_replied: Moment | None = None
    top_laughed: Moment | None = None
    most_active: tuple[str, int] | None = None
    # Authors in private mode, whose @mentions must not get into the recap
    private_usernames: set[str] = field(default_factory=set)

    @property
    def top_moments(self) -> list[Moment]:
        return [m for m in (self.top_reacted, self.top_replied, self.top_laughed) if m]

    def laughs(self, message_id: int) -> int:
        """Number of laughing reactions on the message."""
        return sum(count for emoji, count in self.emojis.get(message_id, Counter()).items() if emoji in LAUGH_EMOJIS)

    def emoji_summary(self, message_id: int, limit: int = 3) -> str:
        return "".join(emoji for emoji, _ in self.emojis.get(message_id, Counter()).most_common(limit))

    def note(self, message_id: int) -> str:
        """Annotation for the message's line in the LLM input, e.g. ' (реакцій: 3 🤣🔥, з них сміх: 2; відповідей: 2)'."""
        parts = []
        if count := self.reactions.get(message_id):
            laughs = self.laughs(message_id)
            parts.append(
                f"реакцій: {count} {self.emoji_summary(message_id)}".rstrip()
                + (f", з них сміх: {laughs}" if laughs else "")
            )
        if count := self.replies.get(message_id):
            parts.append(f"відповідей: {count}")
        return f" ({'; '.join(parts)})" if parts else ""


def format_sender(username: str | None, first_name: str | None) -> str:
    if username:
        return f"@{username}"
    return first_name or "Хтось"


# Messages of the period. Unstored messages have no timestamp of their own, so they
# are placed by id: ids only grow within a chat.
_BOUNDS_CTE = """
    WITH bounds AS (
        SELECT MIN(message_id) AS first_id, MAX(message_id) AS last_id
        FROM messages
        WHERE chat_id = $1 AND timestamp >= $2 AND timestamp < $3
    )
"""

_REACTIONS_SQL = (
    _BOUNDS_CTE
    + """
    SELECT r.message_id, SUM(r.reaction_count) AS total, STRING_AGG(r.emojis, ' ') AS emojis
    FROM message_reactions r
    CROSS JOIN bounds b
    LEFT JOIN messages m ON m.chat_id = r.chat_id AND m.message_id = r.message_id
    WHERE r.chat_id = $1
      AND r.reaction_count > 0
      AND r.message_id BETWEEN b.first_id AND b.last_id
      AND COALESCE(m.is_command, FALSE) = FALSE
    GROUP BY r.message_id
"""
)

# Replies by people only, not to themselves. In forum topics Telegram marks every
# message as a reply to the topic's service message; those are not real replies.
_REPLIES_SQL = (
    _BOUNDS_CTE
    + """
    SELECT r.replied_to_message_id AS message_id, COUNT(*) AS total
    FROM messages r
    CROSS JOIN bounds b
    LEFT JOIN users ru ON ru.user_id = r.user_id
    LEFT JOIN messages m ON m.chat_id = r.chat_id AND m.message_id = r.replied_to_message_id
    LEFT JOIN message_images i ON i.chat_id = r.chat_id AND i.message_id = r.replied_to_message_id
    WHERE r.chat_id = $1
      AND r.timestamp >= $2
      AND r.replied_to_message_id BETWEEN b.first_id AND b.last_id
      AND r.is_command = FALSE
      AND r.is_gpt_reply = FALSE
      AND COALESCE(ru.is_bot, FALSE) = FALSE
      AND r.raw_telegram_message -> 'reply_to_message' -> 'forum_topic_created' IS NULL
      AND COALESCE(m.is_command, FALSE) = FALSE
      AND COALESCE(m.user_id, i.user_id) IS DISTINCT FROM r.user_id
    GROUP BY r.replied_to_message_id
"""
)

_AUTHORS_SQL = """
    SELECT m.user_id, u.username, u.first_name, COUNT(*) AS total
    FROM messages m
    JOIN users u ON u.user_id = m.user_id
    WHERE m.chat_id = $1 AND m.timestamp >= $2 AND m.timestamp < $3
      AND m.is_command = FALSE
      AND m.is_gpt_reply = FALSE
      AND u.is_bot = FALSE
    GROUP BY m.user_id, u.username, u.first_name
    ORDER BY total DESC, m.user_id
"""

_DETAILS_SQL = """
    SELECT m.message_id, m.user_id, u.username, u.first_name,
           COALESCE(m.text, m.raw_telegram_message ->> 'caption') AS text,
           CASE
               WHEN m.raw_telegram_message -> 'animation' IS NOT NULL THEN 'гіфка'
               WHEN m.raw_telegram_message -> 'sticker' IS NOT NULL THEN 'стікер'
               WHEN m.raw_telegram_message -> 'photo' IS NOT NULL THEN 'фото'
               WHEN m.raw_telegram_message -> 'video' IS NOT NULL THEN 'відео'
           END AS media
    FROM messages m
    LEFT JOIN users u ON u.user_id = m.user_id
    WHERE m.chat_id = $1 AND m.message_id = ANY($2::bigint[])
"""


def _top_message(counts: dict[int, int], tie_break: dict[int, int], minimum: int) -> int | None:
    """Message with the highest count; ties go to the higher tie_break count, then the earlier message."""
    if not counts:
        return None
    best = max(counts, key=lambda mid: (counts[mid], tie_break.get(mid, 0), -mid))
    return best if counts[best] >= minimum else None


async def get_engagement(chat_id: int, start_date: date, end_date: date) -> Engagement:
    """Collect reactions, replies and activity for the recap days start_date..end_date (inclusive)."""
    start, end = recap_window(start_date, end_date)
    result = Engagement()

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        await Database.ensure_reactions_table(conn)
        await Database.ensure_images_table(conn)
        for row in await conn.fetch(_REACTIONS_SQL, chat_id, start, end):
            result.reactions[row["message_id"]] = int(row["total"])
            result.emojis[row["message_id"]] = Counter((row["emojis"] or "").split())
        for row in await conn.fetch(_REPLIES_SQL, chat_id, start, end):
            result.replies[row["message_id"]] = int(row["total"])
        authors = await conn.fetch(_AUTHORS_SQL, chat_id, start, end)

        reacted_id = _top_message(result.reactions, result.replies, MIN_REACTIONS)
        replied_id = _top_message(result.replies, result.reactions, MIN_REPLIES)
        laughed_id = _top_message({mid: result.laughs(mid) for mid in result.emojis}, result.reactions, 1)
        top_ids = sorted({mid for mid in (reacted_id, replied_id, laughed_id) if mid is not None})
        details = (
            {row["message_id"]: row for row in await conn.fetch(_DETAILS_SQL, chat_id, top_ids)} if top_ids else {}
        )

    private_usernames = {
        row["username"] for row in authors if row["username"] and privacy.is_private(row["user_id"], chat_id)
    }
    result.private_usernames = private_usernames

    def sender(row: Any) -> str:
        if privacy.is_private(row["user_id"], chat_id):
            return privacy.ANON_LABEL
        return format_sender(row["username"], row["first_name"])

    def moment(message_id: int | None) -> Moment | None:
        if message_id is None:
            return None
        row = details.get(message_id)
        if row is None:
            return Moment(message_id, None, "")
        text = privacy.scrub_mentions(row["text"] or "", private_usernames)
        if row["media"]:
            text = f"[{row['media']}] {text}".rstrip()
        return Moment(message_id, sender(row), text)

    result.top_reacted = moment(reacted_id)
    result.top_replied = moment(replied_id)
    result.top_laughed = moment(laughed_id)
    if authors:
        result.most_active = (sender(authors[0]), int(authors[0]["total"]))
    return result


async def describe_popular_images(
    engagement: Engagement, chat_id: int, bot: Any
) -> list[tuple[datetime, int, str | None, str | None, str]]:
    """
    Put the pictures the chat reacted to into words. Returns them in the form of the recap's
    text messages: (local timestamp, message_id, username, first_name, text). Pictures among the
    top moments get the same text there. Descriptions are stored, so none is paid for twice.
    """
    score = {
        mid: engagement.reactions.get(mid, 0) + engagement.replies.get(mid, 0)
        for mid in engagement.reactions.keys() | engagement.replies.keys()
    }
    top_ids = {m.message_id for m in engagement.top_moments}
    candidates = [mid for mid, total in score.items() if total >= MIN_IMAGE_ENGAGEMENT or mid in top_ids]
    if not candidates:
        return []
    images = await Database.get_message_images(chat_id, candidates)
    images.sort(key=lambda row: (row["message_id"] not in top_ids, -score[row["message_id"]], row["message_id"]))
    images = images[:MAX_RECAP_IMAGES]

    limit = asyncio.Semaphore(_IMAGE_CONCURRENCY)

    async def describe(row: dict[str, Any]) -> str | None:
        if row["description"]:
            return str(row["description"])
        async with limit:
            description = await describe_image(bot, ImageRef(row["file_id"], row["file_unique_id"]))
        if description:
            await Database.set_image_description(chat_id, row["message_id"], description)
        return description

    descriptions = await asyncio.gather(*(describe(row) for row in images), return_exceptions=True)

    result = []
    texts: dict[int, Moment] = {}
    for row, description in zip(images, descriptions, strict=True):
        if isinstance(description, BaseException):
            error_logger.error(f"Recap: failed to describe a picture: {type(description).__name__}: {description}")
            description = None
        username, first_name = row["username"], row["first_name"]
        if privacy.is_private(row["user_id"], chat_id):
            username, first_name = None, privacy.ANON_LABEL
        text = f"[фото: {description}]" if description else "[фото]"
        text = privacy.scrub_mentions(f"{text} {row['caption'] or ''}".rstrip(), engagement.private_usernames)
        texts[row["message_id"]] = Moment(row["message_id"], format_sender(username, first_name), text)
        if description or row["caption"]:
            sent_at = row["sent_at"].replace(tzinfo=UTC).astimezone(KYIV_TZ)
            result.append((sent_at, row["message_id"], username, first_name, text))

    for name in ("top_reacted", "top_replied", "top_laughed"):
        top = getattr(engagement, name)
        if top and top.message_id in texts:
            setattr(engagement, name, texts[top.message_id])
    return result


def describe_top_media(engagement: Engagement, listed_ids: set[int]) -> str:
    """LLM input for top messages missing from the chat log (captioned media, stickers), or ""."""
    tops = {m.message_id: m for m in engagement.top_moments if m.sender}
    lines = [f"#{mid} {m.sender}{engagement.note(mid)}: {m.text}" for mid, m in tops.items() if mid not in listed_ids]
    return "\n".join(["", "", "Популярні медіа за цей день:", *lines]) if lines else ""


def extract_funniest(body: str, valid_ids: set[int]) -> tuple[str, int | None]:
    """Cut the [[funny:ID]] marker out of the LLM's text; the id is None if missing or made up."""
    ids = [int(raw) for raw in _FUNNY_REF_RE.findall(body)]
    funniest = next((mid for mid in ids if mid in valid_ids), None)
    return _FUNNY_REF_RE.sub("", body).strip(), funniest


def pick_funniest(engagement: Engagement, llm_pick: Moment | None) -> Moment | None:
    """
    The funniest message: the one people laughed at most, if at least MIN_LAUGHS times,
    otherwise the LLM's pick. The LLM also settles ties for the most laughs.
    """
    top = engagement.top_laughed
    if top is None or llm_pick is None:
        return llm_pick or top
    top_laughs = engagement.laughs(top.message_id)
    if top_laughs < MIN_LAUGHS or engagement.laughs(llm_pick.message_id) == top_laughs:
        return llm_pick
    return top


def _quote(moment: Moment, max_chars: int) -> str:
    text = " ".join(moment.text.split())
    if len(text) > max_chars:
        # Cut between words, unless a single long word (e.g. a link) fills the quote.
        cut = text[:max_chars]
        text = (cut.rsplit(" ", 1)[0] if " " in cut else cut[:-1]).rstrip() + "…"
    if moment.sender is None:
        text = UNKNOWN_MESSAGE_LABEL
    else:
        text = f"{moment.sender}: {text}" if text else moment.sender
    return f"{html.escape(text, quote=False)} [[msg:{moment.message_id}]]"


def format_moments(engagement: Engagement, funniest: Moment | None) -> str:
    """
    Render the "key moments" section, or "" if there is nothing to show. A message
    that wins several titles is shown once. Links are left as [[msg:ID]] markers.
    """
    titles: dict[int, list[str]] = {}
    moments: dict[int, Moment] = {}

    def add(moment: Moment | None, title: str) -> None:
        if moment is not None:
            moments.setdefault(moment.message_id, moment)
            titles.setdefault(moment.message_id, []).append(title)

    if top := engagement.top_reacted:
        emojis = engagement.emoji_summary(top.message_id)
        add(top, f"🔥 Найбільше реакцій: {engagement.reactions[top.message_id]} {emojis}".rstrip())
    if top := engagement.top_replied:
        add(top, f"💬 Найбільше відповідей: {engagement.replies[top.message_id]}")
    if funniest:
        laughs = engagement.laughs(funniest.message_id)
        add(funniest, f"😂 Найсмішніше (реакцій сміху: {laughs})" if laughs else "😂 Найсмішніше")

    lines = []
    for mid, names in titles.items():
        max_chars = FUNNIEST_MAX_CHARS if funniest and mid == funniest.message_id else QUOTE_MAX_CHARS
        lines.append(f"{' · '.join(names)}\n<blockquote>{_quote(moments[mid], max_chars)}</blockquote>")
    if engagement.most_active:
        name, count = engagement.most_active
        lines.append(f"⌨️ Найактивніше: {html.escape(name, quote=False)} (повідомлень: {count})")
    if not lines:
        return ""
    return "\n\n".join(["<b>🏆 Ключові моменти</b>", *lines])
