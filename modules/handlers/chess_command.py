"""
/chess: challenge someone in a group chat to a game of chess.

The chat part is buttons only; the game itself is played in the chess Mini App,
served by the Cloudflare worker (worker/src/chess.ts), which also owns the games,
edits the game card after every move, enforces the time per move and messages
the players privately when it is their turn.

Ways in:
    /chess                 menu: your games in this chat (one tap opens the board), challenge a player
                           (picked from people seen in the chat) or an open challenge
    /chess in private      all your games
    /chess @username       challenge that user
    /chess (as a reply)    challenge the author of that message
    /chess stats [@user]   rating and record (yours, or that user's)
    /chess top             the chat's leaderboard
Also from the menu: a game against the bot (opens the Mini App's new-game screen) and a random
opponent from any chat (queue on the worker, paired by rating; announced in private messages).

Challenges are stateless: everything is in the callback data, so they survive restarts.
Callback data (all under 64 bytes):
    ch:m:<owner>                    back to the menu
    ch:p:<owner>:<page>             player picker page
    ch:t:<owner>:<target>                 challenge settings, defaults (target 0 = open challenge)
    ch:s:<owner>:<target>:<w|b|r>:<days>:<rated>  settings with colour, time per move and rated (1) / casual (0)
    ch:c:<owner>:<target>:<w|b|r>:<days>:<rated>  post the challenge card (colour is the challenger's)
    ch:a:<owner>:<target>:<w|b|r>:<days>:<rated>  accept a challenge (older cards lack <days> / <rated>:
                                                  no time limit / rated)
    ch:k:<owner>                    the chat's leaderboard
    ch:r:<owner>                    look for a random opponent from any chat
    ch:q:<owner>                    stop looking
    ch:d:<owner>:<target>           decline (target) / cancel (challenger)
    ch:x:<owner>                    close the menu
    ch:n                            no-op (label buttons)
"""

from __future__ import annotations

import html
import logging
import os
import random
from datetime import UTC, datetime, timedelta
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from modules import privacy
from modules.d1_api_client import D1ApiError, get_d1_api_client
from modules.database import Database

logger = logging.getLogger(__name__)

PREFIX = "ch:"
PAGE_SIZE = 8
MAX_MEMBERS = 40
CHALLENGE_TTL = timedelta(hours=24)
COLOR_LABELS = {"w": "⚪ білими", "b": "⚫ чорними", "r": "🎲 випадковим кольором"}
# Days per move offered on the settings screen; 0 = no limit.
DAY_OPTIONS = (1, 3, 7, 0)
DEFAULT_DAYS = 1

# Cards being accepted right now, so two taps cannot start two games.
_accepting: set[tuple[int, int]] = set()


def _short_name() -> str:
    return os.getenv("CHESS_APP_SHORT_NAME", "").strip()


def _app_link(bot_username: str) -> str:
    return f"https://t.me/{bot_username}/{_short_name()}"


def _page_url() -> str:
    """The board page itself, for web_app buttons: CHESS_APP_URL, else <D1_API_URL>/chess."""
    explicit = os.getenv("CHESS_APP_URL", "").strip()
    if explicit:
        return explicit
    base = os.getenv("D1_API_URL", "").strip().rstrip("/")
    return f"{base}/chess" if base else ""


def _page_query(start: str) -> str:
    """The page's own URL parameters for a t.me startapp value (see routeFromUrl in chess_page.ts)."""
    if start.startswith("p_"):
        user_id = start[2:]
        return f"?profile={user_id}" if user_id not in {"", "0"} else "?tab=profile"
    if start and start != "new":
        return f"?game={start}"
    return "?tab=games"


def app_button(text: str, bot_username: str, start: str = "", private: bool = False) -> InlineKeyboardButton:
    """A button that opens the Mini App.

    Private chats get a web_app button, which Telegram opens without the Mini App terms
    dialog it shows for t.me direct links. Groups can't have web_app buttons, so they get
    the t.me/<bot>/<app>?startapp= link.
    """
    page = _page_url() if private else ""
    if page:
        return InlineKeyboardButton(text, web_app=WebAppInfo(url=page + _page_query(start)))
    link = _app_link(bot_username) + (f"?startapp={start}" if start else "")
    return InlineKeyboardButton(text, url=link)


def _mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def _name(user_id: int, chat_id: int, name: str | None) -> str:
    """Display name, hidden when the user turned on /private mode."""
    return privacy.display_name(user_id, chat_id, name or "Гравець")


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


# ── Screens ──────────────────────────────────────────────────────────────────


def menu_markup(owner: int, bot_username: str | None = None) -> InlineKeyboardMarkup:
    rows = [
        [_button("👥 Викликати гравця", f"ch:p:{owner}:0")],
        [_button("📣 Відкритий виклик", f"ch:t:{owner}:0")],
    ]
    other = [_button("🌍 Випадковий суперник", f"ch:r:{owner}")]
    if bot_username:
        other.insert(0, app_button("🤖 Гра з ботом", bot_username, "new"))
    rows.append(other)
    extras = [_button("🏆 Топ чату", f"ch:k:{owner}")]
    if bot_username:
        extras.insert(0, app_button("👤 Мій профіль", bot_username, "p_0"))
    rows.append(extras)
    rows.append([_button("✖ Закрити", f"ch:x:{owner}")])
    return InlineKeyboardMarkup(rows)


MENU_TEXT = "♟ <b>Шахи</b>\n\nКого викликати на партію?"
MAX_GAME_BUTTONS = 5


def _time_left(deadline: str | None) -> str:
    """Rough time left until an ISO deadline: "5 год", "2 д", "<1 год"."""
    if not deadline:
        return ""
    try:
        when = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    left = when - datetime.now(UTC)
    hours = left.total_seconds() / 3600
    if hours < 1:
        return "<1 год"
    if hours < 48:
        return f"{int(hours)} год"
    return f"{int(hours // 24)} д"


def game_button_label(game: dict[str, Any], with_chat: bool = False) -> str:
    """ "🟢 Аня · твій хід · 5 год" for a game summary from the worker."""
    turn = "🟢" if game.get("your_turn") else "⏳"
    parts = [
        f"{turn} {game.get('opponent_name') or 'Гравець'}",
        "твій хід" if game.get("your_turn") else "хід суперника",
    ]
    left = _time_left(game.get("turn_deadline"))
    if left:
        parts.append(left)
    if with_chat and game.get("chat_title"):
        parts.append(str(game["chat_title"]))
    label = " · ".join(parts)
    return label if len(label) <= 60 else label[:59] + "…"


def game_rows(
    games: list[dict[str, Any]], bot_username: str, with_chat: bool = False, private: bool = False
) -> list[list[InlineKeyboardButton]]:
    return [
        [app_button(game_button_label(game, with_chat), bot_username, str(game["id"]), private)]
        for game in games[:MAX_GAME_BUTTONS]
    ]


async def _active_games(user_id: int, chat_id: int | None) -> list[dict[str, Any]]:
    """The player's active games (yours to move first); empty when the worker can't be reached."""
    client = await get_d1_api_client(require_dual_write=False)
    if client is None:
        return []
    try:
        data = await client.list_chess_games(user_id, chat_id)
    except D1ApiError as error:
        logger.warning("chess: could not list games: %s", error)
        return []
    active = data.get("active")
    return active if isinstance(active, list) else []


async def _menu(owner: int, chat_id: int, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    """The /chess menu: the owner's games in this chat on top, then the challenge options."""
    games = await _active_games(owner, chat_id)
    rows = game_rows(games, bot_username) + list(menu_markup(owner, bot_username).inline_keyboard)
    if not games:
        return MENU_TEXT, InlineKeyboardMarkup(rows)
    mine = sum(1 for game in games if game.get("your_turn"))
    head = (
        f"Твої партії тут ({len(games)}" + (f", твій хід у {mine}" if mine else "") + ") — натисни, щоб відкрити дошку."
    )
    return f"♟ <b>Шахи</b>\n\n{head}\nАбо виклич когось на нову партію:", InlineKeyboardMarkup(rows)


def picker_markup(owner: int, members: list[dict[str, Any]], page: int) -> InlineKeyboardMarkup:
    pages = max(1, (len(members) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = members[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    rows = [
        [_button(_member_label(member), f"ch:t:{owner}:{member['user_id']}") for member in chunk[i : i + 2]]
        for i in range(0, len(chunk), 2)
    ]
    if pages > 1:
        rows.append(
            [
                _button("◀", f"ch:p:{owner}:{page - 1}") if page > 0 else _button(" ", "ch:n"),
                _button(f"{page + 1}/{pages}", "ch:n"),
                _button("▶", f"ch:p:{owner}:{page + 1}") if page < pages - 1 else _button(" ", "ch:n"),
            ]
        )
    rows.append([_button("⬅ Назад", f"ch:m:{owner}")])
    return InlineKeyboardMarkup(rows)


def _member_label(member: dict[str, Any]) -> str:
    label = member.get("first_name") or (f"@{member['username']}" if member.get("username") else "Гравець")
    return label if len(label) <= 20 else label[:19] + "…"


def days_label(days: int) -> str:
    """Time per move in words: "1 день на хід", "без ліміту часу"."""
    if not days:
        return "без ліміту часу"
    word = "день" if days == 1 else "дні" if 2 <= days <= 4 else "днів"
    return f"{days} {word} на хід"


def settings_text(target: int, target_name: str | None) -> str:
    who = f"Виклик для {html.escape(target_name or 'Гравець')}" if target else "Відкритий виклик"
    return f"♟ {who}\nОбери свій колір, час на хід і тип партії:"


def settings_markup(owner: int, target: int, color: str, days: int, rated: bool = True) -> InlineKeyboardMarkup:
    def mark(selected: bool, text: str) -> str:
        return f"✓ {text}" if selected else text

    base = f"ch:s:{owner}:{target}"
    r = int(rated)
    colors = [("w", "⚪ Білі"), ("r", "🎲"), ("b", "⚫ Чорні")]
    times = {1: "1 день", 3: "3 дні", 7: "7 днів", 0: "∞"}
    return InlineKeyboardMarkup(
        [
            [_button(mark(c == color, label), f"{base}:{c}:{days}:{r}") for c, label in colors],
            [_button(mark(d == days, times[d]), f"{base}:{color}:{d}:{r}") for d in DAY_OPTIONS],
            [
                _button(mark(rated, "🏆 Рейтингова"), f"{base}:{color}:{days}:1"),
                _button(mark(not rated, "🤝 Товариська"), f"{base}:{color}:{days}:0"),
            ],
            [_button("✅ Надіслати виклик", f"ch:c:{owner}:{target}:{color}:{days}:{r}")],
            [_button("⬅ Назад", f"ch:m:{owner}")],
        ]
    )


def challenge_text(
    owner: int, owner_name: str, target: int, target_name: str | None, color: str, days: int, rated: bool = True
) -> str:
    if target:
        head = "♟ <b>Виклик на шахи</b>"
        who = f"{_mention(owner, owner_name)} викликає {_mention(target, target_name or 'Гравець')}"
    else:
        head = "♟ <b>Відкритий виклик</b>"
        who = f"{_mention(owner, owner_name)} шукає суперника — хто зіграє?"
    kind = "🏆 рейтингова" if rated else "🤝 товариська"
    return (
        f"{head}\n{who}\nВиклик грає {COLOR_LABELS[color]} · ⏱ {days_label(days)} · {kind}.\n\n"
        "<i>Дійсний 24 години.</i>"
    )


def challenge_markup(owner: int, target: int, color: str, days: int, rated: bool = True) -> InlineKeyboardMarkup:
    accept = "✅ Прийняти" if target else "✅ Зіграти"
    decline = "❌ Відхилити" if target else "✖ Скасувати"
    return InlineKeyboardMarkup(
        [
            [
                _button(accept, f"ch:a:{owner}:{target}:{color}:{days}:{int(rated)}"),
                _button(decline, f"ch:d:{owner}:{target}"),
            ]
        ]
    )


# ── Stats ────────────────────────────────────────────────────────────────────

OUTCOME_WORDS = {"win": "перемог", "loss": "поразок", "draw": "нічиїх"}


def stats_text(stats: dict[str, Any], name: str) -> str:
    """/chess stats answer from the worker's profile."""
    lines = [f"♟ <b>{html.escape(name)}</b>: рейтинг <b>{stats.get('rating_label', '1500?')}</b>"]
    games = int(stats.get("games") or 0)
    if not games:
        lines.append("Ще жодної завершеної партії.")
        return "\n".join(lines)
    wins, losses, draws = (int(stats.get(k) or 0) for k in ("wins", "losses", "draws"))
    score = int((wins + draws / 2) / games * 100 + 0.5)  # half up, like the Mini App
    lines.append(f"Партій: {games} · ✅ {wins} · ❌ {losses} · 🤝 {draws} · {score}%")
    if stats.get("provisional"):
        lines.append("<i>Рейтинг попередній: ще кілька рейтингових партій, і він стане точнішим.</i>")
    elif stats.get("best_rating"):
        lines.append(f"Найкращий рейтинг: {stats['best_rating']}")
    streak = stats.get("streak")
    if streak and int(streak.get("count") or 0) > 1:
        lines.append(f"Серія: {streak['count']} {OUTCOME_WORDS.get(streak.get('outcome'), '')} поспіль")
    return "\n".join(lines)


def top_text(players: list[dict[str, Any]], chat_id: int) -> str:
    if not players:
        return "🏆 <b>Топ шахістів</b>\n\nЩе ніхто тут не зіграв рейтингової партії. Надішли /chess!"
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Топ шахістів чату</b>", ""]
    for i, player in enumerate(players):
        place = medals[i] if i < len(medals) else f"{i + 1}."
        name = html.escape(_name(int(player["user_id"]), chat_id, player.get("name")))
        lines.append(f"{place} {name} — <b>{player.get('rating_label')}</b> ({player.get('games')} парт.)")
    lines.append("")
    lines.append("<i>«?» — попередній рейтинг (мало партій).</i>")
    return "\n".join(lines)


async def _stats_reply(message: Message, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user: User) -> None:
    args = context.args or []
    subject_id, subject_name = user.id, user.first_name
    if len(args) > 1 and args[1].startswith("@"):
        found = await Database.find_chat_member_by_username(chat_id, args[1])
        if not found:
            await message.reply_text(f"Не знаю {args[1]} у цьому чаті.")
            return
        subject_id, subject_name = found["user_id"], found["first_name"] or found["username"]
    elif (
        message.reply_to_message
        and message.reply_to_message.from_user
        and not message.reply_to_message.forum_topic_created
    ):
        replied = message.reply_to_message.from_user
        if not replied.is_bot:
            subject_id, subject_name = replied.id, replied.first_name
    client = await get_d1_api_client(require_dual_write=False)
    if client is None:
        return
    try:
        stats = await client.chess_stats(subject_id)
    except D1ApiError as error:
        logger.warning("chess: stats failed: %s", error)
        await message.reply_text("⚠️ Не вдалося отримати статистику, спробуй пізніше.")
        return
    name = _name(subject_id, chat_id, subject_name)
    markup = InlineKeyboardMarkup(
        [
            [
                app_button(
                    "👤 Профіль і історія",
                    context.bot.username,
                    f"p_{subject_id}",
                    private=message.chat.type == ChatType.PRIVATE,
                )
            ]
        ]
    )
    await message.reply_text(stats_text(stats, name), parse_mode=ParseMode.HTML, reply_markup=markup)


async def _top(chat_id: int) -> str:
    client = await get_d1_api_client(require_dual_write=False)
    if client is None:
        return "Шахи не налаштовано."
    try:
        data = await client.chess_top(chat_id)
    except D1ApiError as error:
        logger.warning("chess: leaderboard failed: %s", error)
        return "⚠️ Не вдалося отримати топ, спробуй пізніше."
    players = data.get("players")
    return top_text(players if isinstance(players, list) else [], chat_id)


# ── /chess ───────────────────────────────────────────────────────────────────


async def chess_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /chess."""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    configured = bool(_short_name()) and await get_d1_api_client(require_dual_write=False) is not None
    if chat.type == ChatType.PRIVATE:
        await _private_games(message, context, user.id, configured)
        return
    if not configured:
        await message.reply_text("Шахи не налаштовано (потрібні CHESS_APP_SHORT_NAME і D1_API_URL).")
        return

    subcommand = (context.args or [""])[0].lower()
    if subcommand in {"stats", "стат", "статистика"}:
        await _stats_reply(message, context, chat.id, user)
        return
    if subcommand in {"top", "топ"}:
        await message.reply_text(await _top(chat.id), parse_mode=ParseMode.HTML)
        return

    target = await _target_from_message(message, context, chat.id, user)
    if target is None:
        text, markup = await _menu(user.id, chat.id, context.bot.username)
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return
    if isinstance(target, str):
        await message.reply_text(target)
        return
    target_id, target_name = target
    await message.reply_text(
        settings_text(target_id, _name(target_id, chat.id, target_name)),
        parse_mode=ParseMode.HTML,
        reply_markup=settings_markup(user.id, target_id, "r", DEFAULT_DAYS, True),
    )


PRIVATE_HELP = (
    "♟ Зіграй з ботом або з випадковим суперником з будь-якого чату — кнопки нижче.\n"
    "Щоб викликати друзів, надішли /chess у групі.\n"
    "Сюди я писатиму, коли твій хід і коли час на хід спливає."
)


def private_markup(owner: int, bot_username: str) -> list[list[InlineKeyboardButton]]:
    return [
        [
            app_button("🤖 Гра з ботом", bot_username, "new", private=True),
            _button("🌍 Випадковий суперник", f"ch:r:{owner}"),
        ],
        [app_button("👤 Мій профіль", bot_username, "p_0", private=True)],
    ]


async def _private_games(message: Message, context: ContextTypes.DEFAULT_TYPE, user_id: int, configured: bool) -> None:
    """/chess in a private chat: all the player's active games, one tap to each board."""
    games = await _active_games(user_id, None) if configured else []
    bot_username = context.bot.username
    if not games:
        markup = InlineKeyboardMarkup(private_markup(user_id, bot_username)) if configured else None
        await message.reply_text(PRIVATE_HELP, reply_markup=markup)
        return
    mine = sum(1 for game in games if game.get("your_turn"))
    text = f"♟ <b>Твої партії</b> ({len(games)}" + (f", твій хід у {mine}" if mine else "") + ")"
    if len(games) > MAX_GAME_BUTTONS:
        text += f"\nТут перші {MAX_GAME_BUTTONS}; усі — у «📋 Усі партії»."
    rows = game_rows(games, bot_username, with_chat=True, private=True)
    rows.append([app_button("📋 Усі партії", bot_username, private=True)])
    rows.extend(private_markup(user_id, bot_username))
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


async def _target_from_message(
    message: Message, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user: User
) -> tuple[int, str] | str | None:
    """Opponent from a reply or an @username argument: (id, name), an error text, or None for the menu."""
    reply = message.reply_to_message
    # In forum topics every message "replies" to the topic's first service message; that is no challenge.
    if reply and reply.from_user and reply.forum_topic_created is None:
        opponent = reply.from_user
        if opponent.is_bot:
            return "З ботами в шахи не граю 🙂 Виклич людину."
        if opponent.id == user.id:
            return "Сам із собою? Виклич когось іншого."
        return opponent.id, opponent.first_name
    args = context.args or []
    if args and args[0].startswith("@"):
        found = await Database.find_chat_member_by_username(chat_id, args[0])
        if not found:
            return (
                f"Не знаю {args[0]} у цьому чаті. Нехай напише щось у чат, або відповідай /chess на його повідомлення."
            )
        if found["user_id"] == user.id:
            return "Сам із собою? Виклич когось іншого."
        return found["user_id"], found["first_name"] or found["username"]
    return None


# ── Buttons ──────────────────────────────────────────────────────────────────


async def handle_chess_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle every ch:* button."""
    query = update.callback_query
    if not query or not query.data or not isinstance(query.message, Message):
        return
    message = query.message
    presser = query.from_user
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    def number(index: int, default: int = 0) -> int:
        return int(parts[index]) if len(parts) > index and parts[index].isdigit() else default

    if action == "n":
        await query.answer()
        return
    owner = number(2)
    if not owner:
        await query.answer("Застаріла кнопка")
        return
    # ch:<action>:<owner>:<target or page>:<colour>:<days>:<rated>
    second = number(3)
    rated = number(6, 1) != 0
    color = parts[4] if len(parts) > 4 and parts[4] in COLOR_LABELS else "r"
    days = number(5, DEFAULT_DAYS)
    if days not in DAY_OPTIONS:
        days = DEFAULT_DAYS

    if action in {"a", "d"}:
        if action == "a":
            # Cards posted before time limits existed carry no <days>: those games have no limit.
            await _accept(update, context, owner, second, color, number(5, 0) if len(parts) > 5 else 0, rated)
        else:
            await _decline(update, owner, second)
        return

    if presser.id != owner:
        await query.answer("Це меню відкрив інший гравець. Надішли /chess, щоб створити своє.", show_alert=True)
        return

    chat_id = message.chat.id
    if action == "x":
        await query.answer()
        await _delete_or_clear(message)
    elif action == "m":
        await query.answer()
        text, markup = await _menu(owner, chat_id, context.bot.username)
        await _edit(message, text, markup)
    elif action == "r":
        await _seek(update, context, owner)
    elif action == "q":
        await query.answer()
        client = await get_d1_api_client(require_dual_write=False)
        if client is not None:
            try:
                await client.chess_cancel_seek(owner)
            except D1ApiError as error:
                logger.warning("chess: cancel seek failed: %s", error)
        await _edit(message, "🌍 Пошук скасовано.", InlineKeyboardMarkup([[_button("⬅ Назад", f"ch:m:{owner}")]]))
    elif action == "k":
        await query.answer()
        await _edit(message, await _top(chat_id), InlineKeyboardMarkup([[_button("⬅ Назад", f"ch:m:{owner}")]]))
    elif action == "p":
        await query.answer()
        members = await Database.get_recent_chat_members(chat_id, limit=MAX_MEMBERS + 1)
        members = [m for m in members if m["user_id"] != owner and not privacy.is_private(m["user_id"], chat_id)]
        if not members:
            await _edit(
                message,
                "Я ще нікого тут не бачив 🤷\nСтвори відкритий виклик або відповідай /chess на повідомлення суперника.",
                InlineKeyboardMarkup([[_button("⬅ Назад", f"ch:m:{owner}")]]),
            )
            return
        await _edit(message, "♟ Кого викликати?", picker_markup(owner, members[:MAX_MEMBERS], second))
    elif action in {"t", "s"}:
        await query.answer()
        target = second
        if action == "t":
            color, days, rated = "r", DEFAULT_DAYS, True
        names = await Database.get_user_first_names([target]) if target else {}
        target_name = _name(target, chat_id, names.get(target)) if target else None
        await _edit(message, settings_text(target, target_name), settings_markup(owner, target, color, days, rated))
    elif action == "c":
        await query.answer()
        target = second
        names = await Database.get_user_first_names([target]) if target else {}
        owner_name = _name(owner, chat_id, presser.first_name)
        target_name = _name(target, chat_id, names.get(target)) if target else None
        # A new message (in the same forum topic), so the challenged player gets a notification;
        # edits notify nobody.
        await message.reply_text(
            challenge_text(owner, owner_name, target, target_name, color, days, rated),
            parse_mode=ParseMode.HTML,
            reply_markup=challenge_markup(owner, target, color, days, rated),
            do_quote=False,
        )
        await _delete_or_clear(message)
    else:
        await query.answer("Застаріла кнопка")


SEEK_WAITING_TEXT = (
    "🌍 <b>Шукаю суперника</b> з рейтингом, близьким до твого, серед гравців з усіх чатів.\n"
    "Щойно знайду — напишу тобі в особисті (натисни Start у @{bot}, якщо ще не натискав). Пошук триває до доби."
)


async def _seek(update: Update, context: ContextTypes.DEFAULT_TYPE, owner: int) -> None:
    query = update.callback_query
    assert query is not None and isinstance(query.message, Message)
    message = query.message
    client = await get_d1_api_client(require_dual_write=False)
    if client is None or not _short_name():
        await query.answer("Шахи не налаштовано.", show_alert=True)
        return
    await query.answer()
    try:
        result = await client.chess_seek(owner, query.from_user.first_name or "Гравець")
    except D1ApiError as error:
        logger.error("chess: seek failed: %s", error)
        await _edit(message, "⚠️ Не вдалося почати пошук, спробуй пізніше.", None)
        return
    bot_username = context.bot.username
    if result.get("status") == "matched":
        game = result.get("game") or {}
        button = app_button(
            "♟ Відкрити дошку", bot_username, str(game.get("id")), private=message.chat.type == ChatType.PRIVATE
        )
        text = f"🌍 Суперника знайдено: <b>{html.escape(str(game.get('opponent_name') or 'Гравець'))}</b>! Деталі — в особистих."
        await _edit(message, text, InlineKeyboardMarkup([[button]]))
        return
    await _edit(
        message,
        SEEK_WAITING_TEXT.format(bot=bot_username),
        InlineKeyboardMarkup([[_button("✖ Скасувати пошук", f"ch:q:{owner}")]]),
    )


async def _accept(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner: int,
    target: int,
    color: str,
    days: int,
    rated: bool = True,
) -> None:
    query = update.callback_query
    assert query is not None and isinstance(query.message, Message)
    message = query.message
    presser = query.from_user
    chat_id = message.chat.id

    if target and presser.id != target:
        await query.answer("Цей виклик не для тебе.", show_alert=True)
        return
    if presser.id == owner:
        await query.answer("Не можна прийняти власний виклик.", show_alert=True)
        return
    if datetime.now(UTC) - message.date > CHALLENGE_TTL:
        await query.answer("Виклик застарів.")
        await _edit(message, "♟ Виклик застарів. Надішли /chess, щоб створити новий.", None)
        return
    client = await get_d1_api_client(require_dual_write=False)
    if client is None or not _short_name():
        await query.answer("Шахи не налаштовано.", show_alert=True)
        return

    key = (chat_id, message.message_id)
    if key in _accepting:
        await query.answer()
        return
    _accepting.add(key)
    try:
        await query.answer("Починаємо!")
        names = await Database.get_user_first_names([owner])
        owner_name = _name(owner, chat_id, names.get(owner))
        presser_name = _name(presser.id, chat_id, presser.first_name)
        owner_white = color == "w" or (color == "r" and random.random() < 0.5)
        challenger, opponent = (owner, owner_name), (presser.id, presser_name)
        white, black = (challenger, opponent) if owner_white else (opponent, challenger)
        bot_username = context.bot.username
        try:
            game = await client.create_chess_game(
                chat_id=chat_id,
                card_message_id=message.message_id,
                app_link=_app_link(bot_username),
                white_id=white[0],
                black_id=black[0],
                white_name=white[1],
                black_name=black[1],
                per_move_secs=days * 86400 if days else None,
                chat_title=message.chat.title,
                rated=rated,
            )
        except D1ApiError as error:
            logger.error("chess: could not create a game: %s", error)
            await message.reply_text("⚠️ Не вдалося створити партію, спробуйте ще раз пізніше.", do_quote=False)
            return
        if not game.get("card_updated"):
            # The worker could not edit the card (e.g. Telegram hiccup): show a plain card with the board link.
            logger.warning("chess: worker did not update the card: %s", game.get("card_error"))
            text = (
                "♟ <b>Шахова партія</b>\n"
                f"⚪ {html.escape(white[1])}  —  ⚫ {html.escape(black[1])}\n"
                f"⏱ {days_label(days)}\n\n"
                f"Ходять ⚪ {_mention(white[0], white[1])}"
            )
            link = f"{_app_link(bot_username)}?startapp={game['id']}"
            await _edit(message, text, InlineKeyboardMarkup([[InlineKeyboardButton("♟ Відкрити дошку", url=link)]]))
    finally:
        _accepting.discard(key)


async def _decline(update: Update, owner: int, target: int) -> None:
    query = update.callback_query
    assert query is not None and isinstance(query.message, Message)
    presser = query.from_user
    chat_id = query.message.chat.id
    if presser.id == owner:
        await query.answer()
        await _edit(query.message, "♟ Виклик скасовано.", None)
    elif target and presser.id == target:
        await query.answer()
        name = _name(presser.id, chat_id, presser.first_name)
        await _edit(query.message, f"♟ {html.escape(name)} відхилив(-ла) виклик.", None)
    else:
        await query.answer("Скасувати може лише автор виклику.", show_alert=True)


async def chess_clock_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """JobQueue callback, every 10 minutes: the worker ends overdue games and sends reminders."""
    if not _short_name():
        return
    client = await get_d1_api_client(require_dual_write=False)
    if client is None:
        return
    try:
        done = await client.run_chess_clock()
    except D1ApiError as error:
        logger.warning("chess clock: %s", error)
        return
    if done.get("timeouts") or done.get("reminders"):
        logger.info("chess clock: %s timeouts, %s reminders", done.get("timeouts"), done.get("reminders"))


async def _edit(message: Message, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as error:
        if "not modified" not in str(error).lower():
            raise


async def _delete_or_clear(message: Message) -> None:
    try:
        await message.delete()
    except BadRequest:
        await _edit(message, "♟", None)
