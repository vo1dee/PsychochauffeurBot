import csv
import os
import re
from collections import OrderedDict, deque
from datetime import date, datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import CallbackContext

from modules.const import KYIV_TZ, Weather
from modules.flares_card import fetch_and_render_flares_card
from modules.http_client import get_http_client
from modules.logger import error_logger, general_logger
from modules.url_processor import extract_urls  # noqa: F401 - re-exported for callers

# Constants
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
CITY_DATA_FILE = os.path.join(DATA_DIR, "user_locations.csv")

_CLOCK_EMOJIS = [
    "🕛",
    "🕧",  # 12:00, 12:30
    "🕐",
    "🕜",  # 1:00,  1:30
    "🕑",
    "🕝",  # 2:00,  2:30
    "🕒",
    "🕞",  # 3:00,  3:30
    "🕓",
    "🕟",  # 4:00,  4:30
    "🕔",
    "🕠",  # 5:00,  5:30
    "🕕",
    "🕡",  # 6:00,  6:30
    "🕖",
    "🕢",  # 7:00,  7:30
    "🕗",
    "🕣",  # 8:00,  8:30
    "🕘",
    "🕤",  # 9:00,  9:30
    "🕙",
    "🕥",  # 10:00, 10:30
    "🕚",
    "🕦",  # 11:00, 11:30
]


def clock_emoji(hour: int, minute: int = 0) -> str:
    """Return the clock emoji closest to the given hour and minute (rounds to nearest half-hour)."""
    if minute < 15:
        h, half = hour, 0
    elif minute < 45:
        h, half = hour, 1
    else:
        h, half = (hour + 1) % 24, 0
    return _CLOCK_EMOJIS[(h % 12) * 2 + half]


class DateParser:
    """Utility class for parsing dates in multiple formats with automatic detection."""

    # Supported date formats in order of preference with regex patterns for strict validation
    DATE_FORMATS = [
        ("%Y-%m-%d", r"^\d{4}-\d{1,2}-\d{1,2}$"),  # YYYY-M-D or YYYY-MM-DD (ISO format)
        ("%d-%m-%Y", r"^\d{1,2}-\d{1,2}-\d{4}$"),  # D-M-YYYY or DD-MM-YYYY (European format)
        ("%d/%m/%Y", r"^\d{1,2}/\d{1,2}/\d{4}$"),  # D/M/YYYY or DD/MM/YYYY (Alternative European format)
        ("%Y/%m/%d", r"^\d{4}/\d{1,2}/\d{1,2}$"),  # YYYY/M/D or YYYY/MM/DD (Alternative ISO format)
        ("%d.%m.%Y", r"^\d{1,2}\.\d{1,2}\.\d{4}$"),  # D.M.YYYY or DD.MM.YYYY (Dot-separated European format)
    ]

    @staticmethod
    def parse_date(date_str: str) -> date:
        """
        Parse date string in multiple formats with automatic format detection.

        Args:
            date_str: Date string to parse

        Returns:
            date: Parsed date object

        Raises:
            ValueError: If date string cannot be parsed in any supported format
        """
        if not date_str or not isinstance(date_str, str):
            raise ValueError("Date string cannot be empty or None")

        date_str = date_str.strip()

        # Check if string is empty after stripping
        if not date_str:
            raise ValueError("Date string cannot be empty or None")

        # Try each format until one works
        for fmt, pattern in DateParser.DATE_FORMATS:
            # First check if the string matches the expected pattern
            if not re.match(pattern, date_str):
                continue

            try:
                parsed_date = datetime.strptime(date_str, fmt).date()
                # Validate that the date is reasonable (not too far in past/future)
                DateParser._validate_date_range(parsed_date)
                return parsed_date
            except ValueError as e:
                # If it's a date range validation error, re-raise it
                if "too far in the past" in str(e) or "too far in the future" in str(e):
                    raise e
                # Otherwise, continue trying other formats
                continue

        # If no format worked, provide helpful error message
        supported_formats = [
            fmt.replace("%Y", "YYYY").replace("%m", "MM").replace("%d", "DD") for fmt, _ in DateParser.DATE_FORMATS
        ]
        raise ValueError(f"Unable to parse date '{date_str}'. Supported formats: {', '.join(supported_formats)}")

    @staticmethod
    def validate_date_range(start_date_str: str, end_date_str: str) -> tuple[date, date]:
        """
        Validate and parse date range ensuring start date is before end date.

        Args:
            start_date_str: Start date string
            end_date_str: End date string

        Returns:
            Tuple[date, date]: Parsed start and end dates

        Raises:
            ValueError: If dates cannot be parsed or start date is after end date
        """
        start_date = DateParser.parse_date(start_date_str)
        end_date = DateParser.parse_date(end_date_str)

        if start_date > end_date:
            raise ValueError(f"Start date ({start_date_str}) cannot be after end date ({end_date_str})")

        return start_date, end_date

    @staticmethod
    def detect_format(date_str: str) -> str | None:
        """
        Detect the format of a date string.

        Args:
            date_str: Date string to analyze

        Returns:
            Optional[str]: Detected format string or None if no format matches
        """
        if not date_str or not isinstance(date_str, str):
            return None

        date_str = date_str.strip()

        for fmt, pattern in DateParser.DATE_FORMATS:
            # First check if the string matches the expected pattern
            if not re.match(pattern, date_str):
                continue

            try:
                datetime.strptime(date_str, fmt)
                return fmt
            except ValueError:
                continue

        return None

    @staticmethod
    def _validate_date_range(parsed_date: date) -> None:
        """
        Validate that a parsed date is within reasonable bounds.

        Args:
            parsed_date: Date to validate

        Raises:
            ValueError: If date is outside reasonable bounds
        """
        today = date.today()
        min_date = date(1900, 1, 1)  # Minimum reasonable date
        max_date = date(today.year + 10, 12, 31)  # Maximum reasonable date (10 years in future)

        if parsed_date < min_date:
            raise ValueError(f"Date {parsed_date} is too far in the past (before {min_date})")

        if parsed_date > max_date:
            raise ValueError(f"Date {parsed_date} is too far in the future (after {max_date})")

    @staticmethod
    def format_date_for_display(date_obj: date, format_style: str = "european") -> str:
        """
        Format a date object for display in a specific style.

        Args:
            date_obj: Date object to format
            format_style: Style to use ('european' for DD-MM-YYYY, 'iso' for YYYY-MM-DD)

        Returns:
            str: Formatted date string
        """
        if format_style == "european":
            return date_obj.strftime("%d-%m-%Y")
        elif format_style == "iso":
            return date_obj.strftime("%Y-%m-%d")
        else:
            raise ValueError(f"Unsupported format style: {format_style}")


class MessageCounter:
    """Manages message counts per chat for random GPT responses."""

    counts: dict[int, int]

    def __init__(self) -> None:
        self.counts = {}

    def increment(self, chat_id: int) -> int:
        """Increment message count for a chat and return new count."""
        self.counts[chat_id] = self.counts.get(chat_id, 0) + 1
        return self.counts[chat_id]

    def reset(self, chat_id: int) -> None:
        """Reset message count for a chat."""
        self.counts[chat_id] = 0


class ChatHistoryManager:
    """Manages bounded per-chat message history for context in GPT responses."""

    MAX_HISTORY = 200
    MAX_CHATS = 500

    def __init__(self) -> None:
        self.chat_histories: OrderedDict[int, deque[dict[str, Any]]] = OrderedDict()

    def add_message(self, chat_id: int, message: dict[str, Any]) -> None:
        """Add a message to chat history, evicting oldest messages and chats when capped."""
        if chat_id in self.chat_histories:
            self.chat_histories.move_to_end(chat_id)
        else:
            self.chat_histories[chat_id] = deque(maxlen=self.MAX_HISTORY)
            if len(self.chat_histories) > self.MAX_CHATS:
                self.chat_histories.popitem(last=False)

        self.chat_histories[chat_id].append(message)

    def get_history(self, chat_id: int) -> list[dict[str, Any]]:
        """Get chat history for a specific chat."""
        history = self.chat_histories.get(chat_id)
        return list(history) if history else []

    def find_message(self, chat_id: int, message_id: int | None) -> dict[str, Any] | None:
        """Find a stored message by its Telegram message_id."""
        if message_id is None:
            return None
        history = self.chat_histories.get(chat_id)
        if not history:
            return None
        for message in reversed(history):
            if message.get("message_id") == message_id:
                return message
        return None

    def clear_history(self, chat_id: int) -> None:
        """Clear chat history for a specific chat."""
        self.chat_histories.pop(chat_id, None)


# Global instance
chat_history_manager = ChatHistoryManager()


def ensure_directory(path: str) -> None:
    """Ensure a directory exists."""
    os.makedirs(path, exist_ok=True)


# Weather-related utilities
def country_code_to_emoji(country_code: str) -> str:
    """Convert two-letter country code to flag emoji."""
    return "".join(chr(127397 + ord(c)) for c in country_code.upper())


async def get_weather_emoji(weather_id: int) -> str:
    """Get weather emoji based on OpenWeather condition ID."""
    for rng, emoji in Weather.CONDITION_EMOJIS.items():
        if weather_id in rng:
            return str(emoji)
    return "🌈"


async def get_city_translation(city: str) -> str:
    """Translate known Ukrainian city names to English."""
    normalized = city.lower().replace(" ", "")
    return str(Weather.CITY_TRANSLATIONS.get(normalized, city))


# get_last_used_city wrapper to use local CITY_DATA_FILE
# Now robust to empty/invalid fields


def get_last_used_city(user_id: int, chat_id: int | None = None) -> str | None:
    """
    Retrieve the last city set by a user, preferring chat-specific entry.
    Uses CITY_DATA_FILE for data storage. Skips rows with invalid user_id/chat_id.
    """
    if not os.path.exists(CITY_DATA_FILE):
        return None
    try:
        with open(CITY_DATA_FILE, newline="", encoding="utf-8") as csvfile:
            reader = csv.DictReader(csvfile)
            # Prefer chat-specific entry
            if chat_id is not None:
                for row in reader:
                    try:
                        uid = int(row.get("user_id", -1))
                        cid = int(row.get("chat_id", -1))
                    except (ValueError, TypeError):
                        continue
                    if uid == user_id and cid == chat_id:
                        city = row.get("city")
                        return "Kyiv" if city and city.lower() == "kiev" else city
            # Fallback to user default
            csvfile.seek(0)
            for row in reader:
                try:
                    uid = int(row.get("user_id", -1))
                    cid_raw = row.get("chat_id")
                    cid = int(cid_raw) if cid_raw and str(cid_raw).isdigit() else 0
                except (ValueError, TypeError):
                    continue
                if uid == user_id and (
                    cid is None or (cid_raw is not None and (str(cid_raw) == "" or str(cid_raw) == "None"))
                ):
                    city = row.get("city")
                    return "Kyiv" if city and city.lower() == "kiev" else city
    except Exception as e:
        error_logger.error(f"Error reading city data: {e}")
        return None
    return None


# Cat API command
async def cat_command(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
    """
    Send random cat image.

    Args:
        update: Telegram update
        context: Callback context
    """
    try:
        client = get_http_client()
        response = await client.get("https://api.thecatapi.com/v1/images/search", timeout=15.0)
        if response.status_code == 200:
            data = response.json()
            cat_image_url = data[0]["url"]
            if update.message:
                await update.message.reply_photo(cat_image_url)
        else:
            if update.message:
                await update.message.reply_text("Sorry, I could not fetch a cat image at the moment.")
    except Exception as e:
        error_logger.error(f"Error fetching cat image: {e}")
        if update.message:
            await update.message.reply_text("An error occurred while fetching a cat image.")


# Command handlers
async def screenshot_command(update: Update, context: CallbackContext[Any, Any, Any, Any]) -> None:
    """
    Handle /flares command to display solar flares and geomagnetic activity.

    Args:
        update: Telegram update
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    status_msg = None
    try:
        current_time = datetime.now(KYIV_TZ)

        # Send initial status message
        status_msg = await update.message.reply_text("🔄 Завантажую дані про сонячну активність...")

        # Fetch MeteoAgent data and render the forecast PNG card in memory
        photo_bytes = await fetch_and_render_flares_card()

        caption = (
            f"🌞 *Прогноз сонячних спалахів та магнітних бурь*\n\n"
            f"{clock_emoji(current_time.hour, current_time.minute)} *Час оновлення:* {current_time.strftime('%H:%M %d.%m.%Y')}\n"
            "🔗 *Джерело:* [MeteoAgent](https://meteoagent.com/solar-flares-storms)"
        )

        try:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id, photo=photo_bytes, caption=caption, parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            error_logger.error(f"Failed to send photo: {e}")
            raise Exception("Не вдалося надіслати зображення") from e

        keyboard = [
            [InlineKeyboardButton("📱 Відкрити повний прогноз", url="https://meteoagent.com/solar-flares-storms")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await update.message.reply_text(
            "ℹ️ Для отримання детальнішої інформації натисніть кнопку нижче:",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )

        general_logger.info(f"Successfully sent solar activity update to chat {update.effective_chat.id}")

    except Exception as e:
        error_logger.error(f"Error in flares command: {e}", exc_info=True)

        error_msg = (
            "❌ Не вдалося завантажити дані про сонячну активність.\n"
            "Спробуйте пізніше або перейдіть за посиланням для перегляду: https://meteoagent.com/solar-flares-storms\n\n"
            "_Якщо помилка повторюється, будь ласка, повідомте про це адміністратора._"
        )

        await update.message.reply_text(error_msg, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    finally:
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass  # cleanup
