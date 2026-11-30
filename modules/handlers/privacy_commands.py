"""
/private — private mode (hide nicknames in everything the bot sends).

/private            show the current status
/private on|off     personal: hide your name in every chat (anyone can use it)
/private all [on]   chat-wide: hide everybody's name in this chat (admins in groups)
/private all off    turn chat-wide private mode off

See modules.privacy for what exactly gets hidden.
"""

import logging

from telegram import Update
from telegram.ext import ContextTypes

from modules import privacy
from modules.handlers.speech_commands import is_admin

logger = logging.getLogger(__name__)

USAGE_TEXT = (
    "🙈 Приватний режим — бот не показує ваш нікнейм/ім'я у своїх відповідях: "
    "підписах до відео й фото (TikTok, Instagram, Twitter/X, YouTube тощо), "
    "виправлених посиланнях, відповідях GPT, /analyze, рекапі, статистиці.\n\n"
    "/private on — увімкнути для себе (у всіх чатах)\n"
    "/private off — вимкнути для себе\n"
    "/private all — увімкнути для всіх у цьому чаті (адміни)\n"
    "/private all off — вимкнути для всього чату (адміни)\n"
    "/private — показати поточний стан"
)

_ON = {"on", "enable", "1", "true", "так", "увімк"}
_OFF = {"off", "disable", "0", "false", "ні", "вимк"}


def _status_text(user_id: int, chat_id: int, is_group: bool) -> str:
    personal = "увімкнено ✅" if privacy.is_user_private(user_id) else "вимкнено"
    lines = [f"Ваш приватний режим: {personal}"]
    if is_group:
        chat_wide = "увімкнено ✅" if privacy.is_chat_private(chat_id) else "вимкнено"
        lines.append(f"Приватний режим для всього чату: {chat_wide}")
    return "\n".join(lines)


async def private_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /private on|off|all [on|off]."""
    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    is_group = chat.type != "private"
    args = [a.lower() for a in (context.args or [])] if hasattr(context, "args") else []

    if not args:
        await message.reply_text(f"{_status_text(user.id, chat.id, is_group)}\n\n{USAGE_TEXT}")
        return

    try:
        if args[0] == "all":
            state = args[1] if len(args) > 1 else "on"
            if state not in _ON | _OFF:
                await message.reply_text(USAGE_TEXT)
                return
            if not is_group:
                await message.reply_text(
                    "У приватному чаті використовуйте /private on або /private off."
                )
                return
            if not await is_admin(update, context):
                await message.reply_text(
                    "❌ Тільки адміністратори можуть вмикати приватний режим для всього чату.\n"
                    "Для себе: /private on"
                )
                return
            enabled = state in _ON
            await privacy.set_chat_privacy(chat.id, enabled)
            await message.reply_text(
                "🙈 Приватний режим увімкнено для всіх у цьому чаті: бот більше не показує нікнейми учасників."
                if enabled
                else "👀 Приватний режим для всього чату вимкнено. Особисті налаштування (/private on) діють і далі."
            )
            return

        if args[0] in _ON | _OFF:
            enabled = args[0] in _ON
            await privacy.set_user_privacy(user.id, enabled)
            await message.reply_text(
                "🙈 Приватний режим увімкнено: бот не показуватиме ваш нікнейм у жодному чаті."
                if enabled
                else "👀 Приватний режим вимкнено."
                + (
                    "\n(У цьому чаті він усе ще діє для всіх — його ввімкнув адмін.)"
                    if is_group and privacy.is_chat_private(chat.id)
                    else ""
                )
            )
            return
    except Exception as e:
        logger.error(f"Failed to update private mode: {e}", exc_info=True)
        await message.reply_text("❌ Не вдалося зберегти налаштування. Спробуйте пізніше.")
        return

    await message.reply_text(USAGE_TEXT)
