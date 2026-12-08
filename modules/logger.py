import asyncio
import contextvars
import html
import logging
import os
import re
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any

import pytz
from telegram import Bot
from telegram.error import BadRequest, NetworkError

# --- Configuration ---
LOG_LEVEL_CONSOLE = logging.INFO
LOG_LEVEL_GENERAL = logging.INFO
LOG_LEVEL_CHAT = logging.INFO
LOG_LEVEL_ERROR = logging.ERROR
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
LOG_FILE_BACKUP_COUNT = 3
TELEGRAM_ERROR_RATE_LIMIT = 2  # Seconds between messages

# --- Constants ---
KYIV_TZ = pytz.timezone("Europe/Kyiv")
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")

# --- Per-update log context ---
_LOG_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "psychochauffeur_log_context", default=None
)
_MESSAGE_SNIPPET_LEN = 200


def get_log_context() -> dict[str, Any]:
    """Return the chat/user/message context of the update being handled (may be empty)."""
    return dict(_LOG_CONTEXT.get() or {})


def set_log_context(**fields: Any) -> contextvars.Token[dict[str, Any] | None]:
    """Merge fields into the current log context; returns a token for reset_log_context."""
    merged = get_log_context()
    merged.update({k: v for k, v in fields.items() if v is not None})
    return _LOG_CONTEXT.set(merged)


def reset_log_context(token: contextvars.Token[dict[str, Any] | None]) -> None:
    """Restore the log context that was active before set_log_context()."""
    _LOG_CONTEXT.reset(token)


def build_log_context_from_update(update: Any) -> dict[str, Any]:
    """Extract chat, user and message identifiers from a Telegram Update (duck-typed)."""
    ctx: dict[str, Any] = {}
    try:
        chat = getattr(update, "effective_chat", None)
        user = getattr(update, "effective_user", None)
        message = getattr(update, "effective_message", None)
        if chat is not None:
            ctx["chat_id"] = chat.id
            ctx["chat_type"] = getattr(chat, "type", None)
            ctx["chattitle"] = getattr(chat, "title", None) or getattr(chat, "full_name", None) or f"Private_{chat.id}"
        if user is not None:
            ctx["user_id"] = user.id
            ctx["username"] = (
                f"@{user.username}"
                if getattr(user, "username", None)
                else (getattr(user, "full_name", None) or str(user.id))
            )
        if message is not None:
            ctx["message_id"] = getattr(message, "message_id", None)
            text = getattr(message, "text", None) or getattr(message, "caption", None)
            if isinstance(text, str) and text:
                ctx["message_text"] = text[:_MESSAGE_SNIPPET_LEN]
            elif getattr(message, "voice", None) is not None:
                ctx["message_text"] = "<voice>"
            elif getattr(message, "video_note", None) is not None:
                ctx["message_text"] = "<video note>"
            elif getattr(message, "photo", None):
                ctx["message_text"] = "<photo>"
        callback = getattr(update, "callback_query", None)
        if callback is not None and getattr(callback, "data", None):
            ctx["callback_data"] = str(callback.data)[:100]
    except Exception:
        pass
    return {k: v for k, v in ctx.items() if v is not None}


def set_log_context_from_update(update: Any) -> None:
    """Replace the current log context with the identifiers of `update`."""
    _LOG_CONTEXT.set(build_log_context_from_update(update))


def message_link(chat_id: Any, message_id: Any) -> str | None:
    """Return a t.me link to a supergroup/channel message, if one can be built."""
    try:
        cid = str(chat_id)
        if message_id is None or not cid.startswith("-100"):
            return None
        return f"https://t.me/c/{cid[4:]}/{int(message_id)}"
    except (TypeError, ValueError):
        return None


class LogContextFilter(logging.Filter):
    """Fill chat/user/message fields on a record from the per-update context."""

    FIELDS = ("chat_id", "chat_type", "chattitle", "username", "user_id", "message_id", "message_text", "callback_data")

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _LOG_CONTEXT.get()
        if ctx:
            for field in self.FIELDS:
                current = getattr(record, field, None)
                if (current is None or current in ("N/A", "Unknown", "-")) and field in ctx:
                    setattr(record, field, ctx[field])
        return True


def ensure_directories() -> bool:
    """Ensure required log and data directories exist."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        return True
    except Exception as e:
        print(f"FATAL: Error creating directories in {PROJECT_ROOT}: {e}", file=sys.stderr)
        return False


# --- Custom Formatters ---


def _kyiv_converter(timestamp: float | None = None) -> time.struct_time:
    if timestamp is None:
        timestamp = time.time()
    return datetime.fromtimestamp(timestamp, KYIV_TZ).timetuple()


class KyivTimezoneFormatter(logging.Formatter):
    """Base formatter that uses Kyiv timezone for timestamps."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.converter = _kyiv_converter

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        """Formats the timestamp to always include milliseconds."""
        dt = datetime.fromtimestamp(record.created, KYIV_TZ)
        if datefmt:
            return dt.strftime(datefmt.replace("%f", f"{dt.microsecond // 1000:03d}"))
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')},{dt.microsecond // 1000:03d} {dt.strftime('%z')}"


class ChatContextFormatter(KyivTimezoneFormatter):
    """Formatter that includes Kyiv timezone and chat context details."""

    def format(self, record: logging.LogRecord) -> str:
        record.chat_id = getattr(record, "chat_id", "N/A")
        record.chat_type = getattr(record, "chat_type", "N/A")
        record.chattitle = getattr(record, "chattitle", "Unknown")
        record.username = getattr(record, "username", "Unknown")
        record.message_id = getattr(record, "message_id", "-")
        return super().format(record)


# --- Custom Filters & Handlers ---


class TransientNetworkErrorFilter(logging.Filter):
    """Filters out transient network errors from Telegram polling."""

    TRANSIENT_PATTERNS = (
        "httpx.RemoteProtocolError",
        "httpx.ReadError",
        "httpx.ReadTimeout",
        "httpx.ConnectError",
        "Server disconnected without sending a response",
        "All connection attempts failed",
        "httpcore.RemoteProtocolError",
        "httpcore.ConnectError",
        "httpcore.ReadError",
        "httpcore.ReadTimeout",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith("telegram.ext"):
            return True

        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, NetworkError) and not isinstance(exc, BadRequest):
            return False

        message = record.getMessage()
        for pattern in self.TRANSIENT_PATTERNS:
            if pattern in message:
                return False

        return True


class TelegramErrorHandler(logging.Handler):
    """Sends error logs to a Telegram channel asynchronously using a queue."""

    channel_id: str
    message_thread_id: int | None
    rate_limit: int
    bot_token: str
    _queue: asyncio.Queue[logging.LogRecord | None]
    _worker_task: asyncio.Task[Any] | None
    _last_sent_time: float
    _loop: asyncio.AbstractEventLoop | None
    _bot_instance: Bot | None
    _start_lock: asyncio.Lock
    DEDUP_WINDOW = 600.0  # seconds: identical errors inside this window are reported once

    def __init__(self, bot_token: str, channel_id: str, rate_limit: int = 2) -> None:
        super().__init__()
        if ":" in channel_id:
            self.channel_id, thread_id = channel_id.split(":")
            self.message_thread_id = int(thread_id)
        else:
            self.channel_id = channel_id
            self.message_thread_id = None
        self.rate_limit = rate_limit
        self.bot_token = bot_token

        self._queue: asyncio.Queue[logging.LogRecord | None] = asyncio.Queue()
        self._worker_task: asyncio.Task[Any] | None = None
        self._last_sent_time: float = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bot_instance: Bot | None = None
        self._start_lock = asyncio.Lock()
        self._recent: dict[tuple[str, int, str], tuple[float, int]] = {}
        self._suppressed_totals: dict[tuple[str, int, str], int] = {}

    async def _ensure_bot(self) -> None:
        """Creates the bot instance if it doesn't exist."""
        if self._bot_instance is None:
            self._bot_instance = Bot(token=self.bot_token)
            try:
                await self._bot_instance.get_me()
            except Exception as e:
                print(f"ERROR: Failed to connect Telegram bot for error reporting: {e}", file=sys.stderr)
                self._bot_instance = None

    async def _send(self, text: str, parse_mode: str | None) -> None:
        assert self._bot_instance is not None
        kwargs: dict[str, Any] = {
            "chat_id": self.channel_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        if self.message_thread_id is not None:
            kwargs["message_thread_id"] = self.message_thread_id
        await self._bot_instance.send_message(**kwargs)

    async def _send_message_async(self, text: str, plain_text: str | None = None) -> None:
        """Send an HTML report with retries; fall back to the untouched plain text."""
        if not self._bot_instance:
            await self._ensure_bot()
        if not self._bot_instance:
            print(f"ERROR: Telegram bot not available. Cannot send error: {text[:100]}...", file=sys.stderr)
            return

        max_retries = 3
        retry_delay = 2

        for attempt in range(max_retries):
            try:
                await self._send(text, "HTML")
                return
            except BadRequest as e:
                print(f"ERROR: Telegram rejected HTML error report: {e}", file=sys.stderr)
                break
            except Exception as e:
                error_msg = str(e).lower()
                if "chat not found" in error_msg:
                    print(
                        "ERROR: Telegram error channel not accessible. Disabling error notifications.", file=sys.stderr
                    )
                    self._bot_instance = None
                    return
                print(f"ERROR: Attempt {attempt + 1} failed to send error to Telegram: {e}", file=sys.stderr)
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay * (attempt + 1))

        try:
            fallback = plain_text if plain_text is not None else re.sub(r"<[^>]+>", "", html.unescape(text))
            await self._send(fallback[:4000], None)
        except Exception as final_e:
            print(f"ERROR: Final fallback attempt to send error to Telegram failed: {final_e}", file=sys.stderr)

    # --- Report content ---

    @staticmethod
    def _context_lines(record: logging.LogRecord) -> list[tuple[str, str]]:
        """Return (label, value) pairs describing the chat/message behind the error."""

        def present(value: Any) -> bool:
            return value not in (None, "", "-", "N/A", "Unknown")

        chat_id = getattr(record, "chat_id", None)
        title = getattr(record, "chattitle", None)
        chat_type = getattr(record, "chat_type", None)
        user = getattr(record, "username", None)
        user_id = getattr(record, "user_id", None)
        message_id = getattr(record, "message_id", None)
        text = getattr(record, "message_text", None)
        callback = getattr(record, "callback_data", None)

        lines: list[tuple[str, str]] = []
        if present(chat_id) or present(title):
            chat = str(title) if present(title) else ""
            details = ", ".join(str(v) for v in (chat_id, chat_type) if present(v))
            lines.append(("Chat", f"{chat} ({details})".strip() if details else chat))
        if present(user) or present(user_id):
            who = str(user) if present(user) else ""
            if present(user_id) and str(user_id) not in who:
                who = f"{who} ({user_id})".strip()
            lines.append(("User", who))
        if present(message_id):
            link = message_link(chat_id, message_id)
            lines.append(("Message", f"{message_id} {link}" if link else str(message_id)))
        if present(text):
            lines.append(("Text", str(text)))
        if present(callback):
            lines.append(("Callback", str(callback)))
        return lines

    def _record_time(self, record: logging.LogRecord) -> str:
        try:
            return KyivTimezoneFormatter().formatTime(record)
        except Exception:
            return datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")

    def format_plain_message(self, record: logging.LogRecord, suppressed: int = 0) -> str:
        """Plain-text version of the report, used when HTML is rejected."""
        lines = [
            "🚨 Error Report",
            f"Time: {self._record_time(record)}",
            f"Level: {record.levelname}",
            f"Logger: {record.name}",
            f"Location: {record.pathname}:{record.lineno} ({record.funcName})",
        ]
        context = self._context_lines(record)
        lines += [f"{label}: {value}" for label, value in context] or ["Context: none (not tied to an update)"]
        if suppressed:
            lines.append(f"Similar errors suppressed since last report: {suppressed}")
        lines += ["", self.format(record)]
        return "\n".join(lines)[:4000]

    def format_error_message(self, record: logging.LogRecord, suppressed: int = 0) -> str:
        """Format the report as Telegram HTML."""
        esc = html.escape
        context = self._context_lines(record)
        parts = [
            "🚨 <b>Error Report</b>",
            "",
            f"<b>Time:</b> <code>{esc(self._record_time(record))}</code>",
            f"<b>Level:</b> <code>{esc(record.levelname)}</code>",
            f"<b>Logger:</b> <code>{esc(record.name)}</code>",
            f"<b>Location:</b> <code>{esc(f'{record.pathname}:{record.lineno}')}</code> "
            f"(<code>{esc(record.funcName or '')}</code>)",
        ]
        if context:
            for label, value in context:
                parts.append(f"<b>{esc(label)}:</b> {esc(value)}")
        else:
            parts.append("<b>Context:</b> <i>none (not tied to an update)</i>")
        if suppressed:
            parts.append(f"<b>Similar errors suppressed since last report:</b> {suppressed}")

        header = "\n".join(parts)
        budget = 4000 - len(header) - 40
        body = self.format(record)
        if len(body) > budget:
            body = "…" + body[-max(budget, 200) :]
        return f"{header}\n<b>Error:</b>\n<pre>{esc(body)}</pre>"

    # --- Duplicate suppression ---

    _NORMALIZE_RE = re.compile(r"https?://\S+|\d+")

    def _dedup_key(self, record: logging.LogRecord) -> tuple[str, int, str]:
        exc = record.exc_info[1] if record.exc_info else None
        exc_name = type(exc).__name__ if exc else ""
        msg = self._NORMALIZE_RE.sub("#", record.getMessage().split("\n", 1)[0])[:120]
        return (f"{record.name}:{exc_name}", record.lineno, msg)

    def _should_send(self, record: logging.LogRecord) -> tuple[bool, int]:
        """Return (send?, suppressed_count) for identical errors within DEDUP_WINDOW."""
        key = self._dedup_key(record)
        now = time.monotonic()
        for stale in [k for k, (ts, _) in self._recent.items() if now - ts > self.DEDUP_WINDOW]:
            _, count = self._recent.pop(stale)
            if count:
                self._suppressed_totals[stale] = self._suppressed_totals.get(stale, 0) + count
        if len(self._suppressed_totals) > 500:
            self._suppressed_totals.clear()
        if key in self._recent:
            ts, count = self._recent[key]
            self._recent[key] = (ts, count + 1)
            return False, 0
        self._recent[key] = (now, 0)
        suppressed = self._suppressed_totals.pop(key, 0)
        return True, suppressed

    async def _process_queue(self) -> None:
        """Background worker task that sends queued error records to Telegram."""
        await self._ensure_bot()

        while True:
            try:
                record: logging.LogRecord | None = await self._queue.get()
                if record is None:
                    self._queue.task_done()
                    break

                send, suppressed = self._should_send(record)
                if not send:
                    self._queue.task_done()
                    continue

                formatted_msg = self.format_error_message(record, suppressed)
                plain_msg = self.format_plain_message(record, suppressed)

                now = time.monotonic()
                elapsed = now - self._last_sent_time
                if elapsed < self.rate_limit:
                    await asyncio.sleep(self.rate_limit - elapsed)

                await self._send_message_async(formatted_msg, plain_msg)
                self._last_sent_time = time.monotonic()
                self._queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"CRITICAL ERROR in TelegramErrorHandler _process_queue: {e}", file=sys.stderr)
                await asyncio.sleep(5)

    def emit(self, record: logging.LogRecord) -> None:
        """Puts the record onto the async queue without blocking."""
        if self._worker_task is None or self._loop is None:
            print(
                f"WARNING: TelegramErrorHandler not started. Dropping message: {record.getMessage()}", file=sys.stderr
            )
            return

        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, record)
        except Exception as e:
            print(f"ERROR: Failed to queue log message for Telegram: {e}", file=sys.stderr)
            self.handleError(record)

    async def start(self) -> None:
        """Starts the background worker task."""
        async with self._start_lock:
            if self._worker_task is None:
                try:
                    self._loop = asyncio.get_running_loop()
                    self._worker_task = self._loop.create_task(self._process_queue())
                except RuntimeError:
                    print("ERROR: Cannot start TelegramErrorHandler. No running asyncio event loop.", file=sys.stderr)
                except Exception as e:
                    print(f"ERROR: Failed to start TelegramErrorHandler: {e}", file=sys.stderr)

    async def stop(self) -> None:
        """Stops the background worker task gracefully."""
        async with self._start_lock:
            if self._worker_task is not None and self._loop is not None:
                try:
                    self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
                    await asyncio.wait_for(self._worker_task, timeout=5)
                except TimeoutError:
                    self._worker_task.cancel()
                    try:
                        await asyncio.wait_for(self._worker_task, timeout=2)
                    except (TimeoutError, asyncio.CancelledError):
                        pass
                except Exception as e:
                    print(f"ERROR during TelegramErrorHandler stop: {e}", file=sys.stderr)
                    if not self._worker_task.done():
                        self._worker_task.cancel()
                        try:
                            await asyncio.wait_for(self._worker_task, timeout=2)
                        except (TimeoutError, asyncio.CancelledError):
                            pass

                self._worker_task = None
                self._loop = None
                if self._bot_instance:
                    try:
                        await asyncio.wait_for(self._bot_instance.close(), timeout=2)
                    except (TimeoutError, Exception) as e:
                        print(f"WARNING: Error closing bot instance: {e}", file=sys.stderr)
                    self._bot_instance = None


# --- Logging System Initialization ---
_telegram_error_handler_instance: TelegramErrorHandler | None = None


def initialize_logging() -> tuple[logging.Logger, logging.Logger, logging.Logger]:
    """Set up general, chat, and error loggers with rotating file and console handlers."""
    if not ensure_directories():
        print("FATAL: Logging directories could not be prepared. Exiting.", file=sys.stderr)
        sys.exit(1)

    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    log_format_with_context = (
        "%(asctime)s - %(name)s - %(levelname)s - "
        "Ctx:[%(chat_id)s][%(chat_type)s][%(chattitle)s][%(username)s][msg:%(message_id)s] - %(message)s"
    )
    time_format = "%Y-%m-%d %H:%M:%S,%f %z"

    kyiv_formatter = KyivTimezoneFormatter(log_format, datefmt=time_format)
    chat_context_formatter = ChatContextFormatter(log_format_with_context, datefmt=time_format)

    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(LOG_LEVEL_CONSOLE)
    console_handler.setFormatter(kyiv_formatter)

    # General logger
    general_logger = logging.getLogger("general")
    general_logger.setLevel(LOG_LEVEL_GENERAL)
    general_file_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "general.log"),
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_FILE_BACKUP_COUNT,
        encoding="utf-8",
    )
    general_file_handler.setFormatter(chat_context_formatter)
    general_logger.addHandler(console_handler)
    general_logger.addHandler(general_file_handler)
    general_logger.propagate = False

    # Chat logger (rotating summary log + console only)
    chat_logger = logging.getLogger("chat")
    chat_logger.setLevel(LOG_LEVEL_CHAT)
    chat_summary_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "chat_summary.log"),
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_FILE_BACKUP_COUNT,
        encoding="utf-8",
    )
    chat_summary_handler.setFormatter(chat_context_formatter)
    chat_logger.addHandler(console_handler)
    chat_logger.addHandler(chat_summary_handler)
    chat_logger.propagate = False

    # Error logger
    error_logger = logging.getLogger("error")
    error_logger.setLevel(LOG_LEVEL_ERROR)
    error_file_handler = RotatingFileHandler(
        os.path.join(LOG_DIR, "error.log"),
        maxBytes=LOG_FILE_MAX_BYTES,
        backupCount=LOG_FILE_BACKUP_COUNT,
        encoding="utf-8",
    )
    error_file_handler.setFormatter(chat_context_formatter)
    error_logger.addHandler(console_handler)
    error_logger.addHandler(error_file_handler)
    error_logger.propagate = False

    # Attach per-update context filter to every handler
    context_filter = LogContextFilter()
    for handler in (console_handler, general_file_handler, chat_summary_handler, error_file_handler):
        handler.addFilter(context_filter)

    # Suppress noisy third-party logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext").setLevel(logging.INFO)

    return general_logger, chat_logger, error_logger


async def init_telegram_error_handler(bot: Bot, error_channel_id: str | None = None) -> None:
    """Initializes and starts the Telegram error handler once at application startup."""
    if not error_channel_id:
        general_logger.warning("No error_channel_id provided; Telegram error handler will not be started.")
        return

    global _telegram_error_handler_instance
    if _telegram_error_handler_instance is not None:
        general_logger.warning("Telegram error handler is already initialized.")
        return

    try:
        telegram_handler = TelegramErrorHandler(
            bot_token=bot.token,
            channel_id=error_channel_id,
        )
        telegram_handler.setLevel(logging.ERROR)
        telegram_handler.addFilter(LogContextFilter())
        telegram_handler.addFilter(TransientNetworkErrorFilter())
        await telegram_handler.start()

        logging.getLogger().addHandler(telegram_handler)
        logging.getLogger("error").addHandler(telegram_handler)
        general_logger.info("Telegram error handler initialized and attached to root logger.")

        _telegram_error_handler_instance = telegram_handler
    except Exception as e:
        general_logger.error(f"Failed to initialize Telegram error handler: {e}", exc_info=True)


async def shutdown_logging() -> None:
    """Gracefully shuts down logging handlers, including the Telegram error handler."""
    global _telegram_error_handler_instance
    logging.getLogger("general").info("Shutting down logging system...")

    if _telegram_error_handler_instance:
        await _telegram_error_handler_instance.stop()
        logging.getLogger().removeHandler(_telegram_error_handler_instance)
        logging.getLogger("error").removeHandler(_telegram_error_handler_instance)
        _telegram_error_handler_instance = None

    logging.shutdown()


general_logger, chat_logger, error_logger = initialize_logging()
