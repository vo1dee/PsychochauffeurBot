"""
Private mode: keep users' nicknames out of everything the bot sends.

A user turns it on for themselves with ``/private on`` (applies in every chat),
and a chat admin can turn it on for everybody in a chat with ``/private all``.
While it applies, the bot leaves the user's @username and first name out of:

- media captions ("👤 Від: @user" under TikTok/Instagram/Twitter/YouTube/... posts,
  songs and YouTube Shorts),
- the "@user хотів відправити:" line of link fixes (only the fixed text is sent)
  and "@user хотів сказати" of the keyboard-layout translator,
- what GPT is told about who is speaking (so GPT replies cannot name them),
- /analyze input, the daily /recap (sender labels and @mentions inside quotes),
- /stats, /report, /mystats, /missing, /mute, /unmute and the psychopark notices.

Settings live in PostgreSQL (mirrored to D1) and are cached in memory, so the
checks are synchronous and cheap. ``load_privacy_settings`` runs at startup.
"""

import re
from typing import Any, Iterable, Optional, Set

from modules.logger import error_logger, general_logger

# What the bot shows instead of a private user's name.
ANON_LABEL = "Анонім"

SCOPE_USER = "user"
SCOPE_CHAT = "chat"

_private_users: Set[int] = set()
_private_chats: Set[int] = set()
_loaded = False


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def is_loaded() -> bool:
    return _loaded


def is_user_private(user_id: Any) -> bool:
    """Whether the user turned private mode on for themselves."""
    uid = _as_int(user_id)
    return uid is not None and uid in _private_users


def is_chat_private(chat_id: Any) -> bool:
    """Whether private mode is on for everybody in the chat."""
    cid = _as_int(chat_id)
    return cid is not None and cid in _private_chats


def is_private(user_id: Any, chat_id: Any = None) -> bool:
    """Whether the user's name must be hidden in this chat."""
    return is_user_private(user_id) or is_chat_private(chat_id)


def is_direct_chat(user_id: Any, chat_id: Any) -> bool:
    """Whether the chat is the user's private (1:1) chat with the bot.

    Telegram gives a private chat the same id as the user, so the check
    needs no chat object. There is nobody else to tell who sent a message,
    so "👤 Від: @user" / "@user хотів відправити:" lines are left out.
    """
    uid = _as_int(user_id)
    return uid is not None and uid == _as_int(chat_id)


def hide_sender(user_id: Any, chat_id: Any) -> bool:
    """Whether to leave out the "sent by" line: private mode or a 1:1 chat."""
    return is_private(user_id, chat_id) or is_direct_chat(user_id, chat_id)


def sender_name(user: Any, chat_id: Any) -> Optional[str]:
    """
    Username (else first name) for a "👤 Від: @user" line, or None when the
    line should be left out: private mode applies or it is a 1:1 chat.
    """
    if user is None or is_direct_chat(getattr(user, "id", None), chat_id):
        return None
    return user_name(user, chat_id, prefer="username")


def display_name(user_id: Any, chat_id: Any, name: Optional[str]) -> str:
    """``name`` or, when private mode applies, ANON_LABEL."""
    if is_private(user_id, chat_id):
        return ANON_LABEL
    return name or ANON_LABEL


def user_name(user: Any, chat_id: Any, prefer: str = "first_name") -> Optional[str]:
    """
    A Telegram user's name for display, or None when private mode applies
    (or the user is missing / has no name).

    prefer="first_name" gives first name then username (how GPT sees authors);
    prefer="username" gives username then first name (captions).
    """
    if user is None or is_private(getattr(user, "id", None), chat_id):
        return None
    first = getattr(user, "first_name", None)
    uname = getattr(user, "username", None)
    if prefer == "username":
        return uname or first or None
    return first or uname or None


_MENTION_CACHE: dict = {}


def scrub_mentions(text: str, usernames: Iterable[Optional[str]]) -> str:
    """Replace @username mentions of the given users in text with ANON_LABEL."""
    names = sorted({u for u in usernames if u}, key=len, reverse=True)
    if not text or not names:
        return text
    key = tuple(names)
    pattern = _MENTION_CACHE.get(key)
    if pattern is None:
        pattern = re.compile(
            r"@(?:" + "|".join(re.escape(n) for n in names) + r")(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        if len(_MENTION_CACHE) > 256:
            _MENTION_CACHE.clear()
        _MENTION_CACHE[key] = pattern
    return pattern.sub(ANON_LABEL, text)


def _apply(scope: str, target_id: int, enabled: bool) -> None:
    bucket = _private_users if scope == SCOPE_USER else _private_chats
    if enabled:
        bucket.add(target_id)
    else:
        bucket.discard(target_id)


async def load_privacy_settings() -> bool:
    """Load all settings from the database into memory. Returns success."""
    global _loaded
    from modules.database import Database

    try:
        rows = await Database.get_privacy_settings()
    except Exception as e:  # pragma: no cover - logged and retried by caller
        error_logger.error(f"Failed to load private mode settings: {e}")
        return False
    users: Set[int] = set()
    chats: Set[int] = set()
    for row in rows:
        if not row.get("enabled"):
            continue
        (users if row["scope"] == SCOPE_USER else chats).add(int(row["target_id"]))
    _private_users.clear()
    _private_users.update(users)
    _private_chats.clear()
    _private_chats.update(chats)
    _loaded = True
    general_logger.info(
        f"Private mode loaded: {len(users)} users, {len(chats)} chats"
    )
    return True


async def set_user_privacy(user_id: int, enabled: bool) -> None:
    """Turn private mode on/off for a user in every chat."""
    from modules.database import Database

    await Database.upsert_privacy_setting(SCOPE_USER, int(user_id), enabled)
    _apply(SCOPE_USER, int(user_id), enabled)


async def set_chat_privacy(chat_id: int, enabled: bool) -> None:
    """Turn private mode on/off for everybody in a chat."""
    from modules.database import Database

    await Database.upsert_privacy_setting(SCOPE_CHAT, int(chat_id), enabled)
    _apply(SCOPE_CHAT, int(chat_id), enabled)


def _reset_for_tests() -> None:
    global _loaded
    _private_users.clear()
    _private_chats.clear()
    _loaded = False
