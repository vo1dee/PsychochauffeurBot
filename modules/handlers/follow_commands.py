"""
/follows — what the bot follows in this chat, with buttons to stop.

Also handles the "Зупинити" / "Продовжити" buttons under the bot's own messages.
See modules.follow for how following works.
"""

import html
import logging
from datetime import UTC, datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from modules.database import Database
from modules.follow import (
    EVENT,
    LIST_STOP,
    REOPEN,
    STOP,
    continue_button,
    format_until,
    may_manage,
    resume,
    stop_button,
)

logger = logging.getLogger(__name__)

EMPTY_TEXT = (
    "🔕 Зараз ні за чим не стежу.\n\n"
    "Попроси в розмові зі мною: «тримай у курсі», «якщо з'явиться нова інфа — повідом» "
    "або «скажи, коли вийде трейлер»."
)


def _list_view(follows: list[dict[str, Any]]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not follows:
        return EMPTY_TEXT, None
    lines = ["🔔 <b>Стежу в цьому чаті:</b>"]
    for number, follow in enumerate(follows, 1):
        kind = "подія" if follow["kind"] == EVENT else "новини"
        lines.append(f"{number}. {html.escape(follow['topic'])} — {kind}, до {format_until(follow['expires_at'])}")
    buttons = [
        [InlineKeyboardButton(f"🔕 Зупинити {number}", callback_data=f"fl:{LIST_STOP}:{follow['id']}")]
        for number, follow in enumerate(follows, 1)
    ]
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def follows_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /follows."""
    if not update.message or not update.effective_chat:
        return
    try:
        follows = await Database.get_active_follows(update.effective_chat.id)
    except Exception as e:
        logger.error(f"/follows failed: {e}", exc_info=True)
        await update.message.reply_text("❌ Не вдалося завантажити список. Спробуйте пізніше.")
        return
    text, keyboard = _list_view(follows)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def _swap_button(query: Any, follow_id: int, make_button: Any) -> None:
    """Replace the pressed follow's button, leaving those of other follows in the message alone."""
    markup = query.message.reply_markup
    rows = []
    for row in markup.inline_keyboard if markup else []:
        new_row = []
        for button in row:
            if str(button.callback_data or "").endswith(f":{follow_id}"):
                _, colon, topic = button.text.partition(": ")
                button = make_button(follow_id, f"{colon}{topic}")
            new_row.append(button)
        rows.append(new_row)
    await query.edit_message_reply_markup(InlineKeyboardMarkup(rows))


async def _refresh_list(query: Any, chat_id: int) -> None:
    text, keyboard = _list_view(await Database.get_active_follows(chat_id))
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def _handle(query: Any, action: str, follow: dict[str, Any]) -> None:
    if action in (STOP, LIST_STOP):
        await Database.stop_follow(follow["id"])
        await query.answer("🔕 Більше не стежу")
        if action == LIST_STOP:
            await _refresh_list(query, follow["chat_id"])
        else:
            await _swap_button(query, follow["id"], continue_button)
        return

    if follow["active"]:
        until = follow["expires_at"]
    else:
        until, refused = await resume(follow, datetime.now(UTC))
        if until is None:
            await query.answer(refused, show_alert=True)
            return
    await query.answer(f"🔔 Стежу до {format_until(until)}")
    if action == REOPEN:
        await query.edit_message_text(
            f"🔔 Знову стежу: <b>{html.escape(follow['topic'])}</b> — до {format_until(until)}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[stop_button(follow["id"])]]),
        )
    else:
        await _swap_button(query, follow["id"], stop_button)


async def handle_follow_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle fl:<action>:<follow id> buttons. Answers the query itself."""
    query = update.callback_query
    if not query or not update.effective_chat:
        return
    _, action, raw_id = (query.data or "").split(":")
    try:
        follow = await Database.get_follow(int(raw_id))
        if not follow or follow["chat_id"] != update.effective_chat.id:
            await query.answer("Це стеження вже видалено.", show_alert=True)
            return
        if not await may_manage(update, context, follow):
            await query.answer("Це може зробити лише той, хто попросив стежити, або адмін.", show_alert=True)
            return
        await _handle(query, action, follow)
    except BadRequest as e:
        # A second press of the same button changes nothing in the message
        if "not modified" not in str(e).lower():
            raise
    except Exception as e:
        logger.error(f"Follow button {query.data} failed: {e}", exc_info=True)
        await query.answer("❌ Не вдалося. Спробуй пізніше.", show_alert=True)
