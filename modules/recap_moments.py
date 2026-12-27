"""
Key chat moments for the recap: which messages got the most reactions and replies,
and who wrote the most.

The counts come from SQL and are rendered by code, so they are exact. The LLM sees
them next to each message as a hint of what mattered, and picks only the funniest one.
"""

import html
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from modules import privacy
from modules.chat_analysis import recap_window
from modules.database import Database

# A single reaction or reply does not make a message a highlight.
MIN_REACTIONS = 2
MIN_REPLIES = 2

QUOTE_MAX_CHARS = 120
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
    most_active: tuple[str, int] | None = None

    def emoji_summary(self, message_id: int, limit: int = 3) -> str:
        return "".join(emoji for emoji, _ in self.emojis.get(message_id, Counter()).most_common(limit))

    def note(self, message_id: int) -> str:
        """Annotation for the message's line in the LLM input, e.g. ' (реакцій: 3 🤣; відповідей: 2)'."""
        parts = []
        if count := self.reactions.get(message_id):
            parts.append(f"реакцій: {count} {self.emoji_summary(message_id)}".rstrip())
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
    WHERE r.chat_id = $1
      AND r.timestamp >= $2
      AND r.replied_to_message_id BETWEEN b.first_id AND b.last_id
      AND r.is_command = FALSE
      AND r.is_gpt_reply = FALSE
      AND COALESCE(ru.is_bot, FALSE) = FALSE
      AND r.raw_telegram_message -> 'reply_to_message' -> 'forum_topic_created' IS NULL
      AND COALESCE(m.is_command, FALSE) = FALSE
      AND m.user_id IS DISTINCT FROM r.user_id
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
        for row in await conn.fetch(_REACTIONS_SQL, chat_id, start, end):
            result.reactions[row["message_id"]] = int(row["total"])
            result.emojis[row["message_id"]] = Counter((row["emojis"] or "").split())
        for row in await conn.fetch(_REPLIES_SQL, chat_id, start, end):
            result.replies[row["message_id"]] = int(row["total"])
        authors = await conn.fetch(_AUTHORS_SQL, chat_id, start, end)

        reacted_id = _top_message(result.reactions, result.replies, MIN_REACTIONS)
        replied_id = _top_message(result.replies, result.reactions, MIN_REPLIES)
        top_ids = sorted({mid for mid in (reacted_id, replied_id) if mid is not None})
        details = (
            {row["message_id"]: row for row in await conn.fetch(_DETAILS_SQL, chat_id, top_ids)} if top_ids else {}
        )

    private_usernames = {row["username"] for row in authors if privacy.is_private(row["user_id"], chat_id)}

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
    if authors:
        result.most_active = (sender(authors[0]), int(authors[0]["total"]))
    return result


def describe_top_media(engagement: Engagement, listed_ids: set[int]) -> str:
    """LLM input for top messages missing from the chat log (captioned media, stickers), or ""."""
    tops = {m.message_id: m for m in (engagement.top_reacted, engagement.top_replied) if m and m.sender}
    lines = [f"#{mid} {m.sender}{engagement.note(mid)}: {m.text}" for mid, m in tops.items() if mid not in listed_ids]
    return "\n".join(["", "", "Популярні медіа за цей день:", *lines]) if lines else ""


def extract_funniest(body: str, valid_ids: set[int]) -> tuple[str, int | None]:
    """Cut the [[funny:ID]] marker out of the LLM's text; the id is None if missing or made up."""
    ids = [int(raw) for raw in _FUNNY_REF_RE.findall(body)]
    funniest = next((mid for mid in ids if mid in valid_ids), None)
    return _FUNNY_REF_RE.sub("", body).strip(), funniest


def most_laughed_at(engagement: Engagement, valid_ids: set[int]) -> int | None:
    """Message with the most laughing reactions: the fallback when the LLM picked no funniest one."""
    laughs = {
        mid: sum(count for emoji, count in emojis.items() if emoji in LAUGH_EMOJIS)
        for mid, emojis in engagement.emojis.items()
        if mid in valid_ids
    }
    return _top_message(laughs, engagement.reactions, 1)


def _quote(moment: Moment) -> str:
    text = " ".join(moment.text.split())
    if len(text) > QUOTE_MAX_CHARS:
        text = text[: QUOTE_MAX_CHARS - 1].rstrip() + "…"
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
    add(funniest, "😂 Найсмішніше")

    lines = [f"{' · '.join(titles[mid])}\n<blockquote>{_quote(moments[mid])}</blockquote>" for mid in titles]
    if engagement.most_active:
        name, count = engagement.most_active
        lines.append(f"⌨️ Найактивніше: {html.escape(name, quote=False)} (повідомлень: {count})")
    if not lines:
        return ""
    return "\n\n".join(["<b>🏆 Ключові моменти</b>", *lines])
