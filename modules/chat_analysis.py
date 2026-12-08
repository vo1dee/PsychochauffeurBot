import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytz

from modules import privacy
from modules.const import KYIV_TZ
from modules.database import Database


def _sender(chat_id: int, row: Any) -> str:
    """Sender name for analysis output; privacy.ANON_LABEL for users in private mode (/private)."""
    if privacy.is_private(row.get("user_id"), chat_id):
        return privacy.ANON_LABEL
    return row["username"] or "Unknown"


async def get_messages_for_chat_today(chat_id: int) -> list[tuple[datetime, str, str]]:
    """
    Fetch all messages from the specified chat_id for the current calendar day.

    Args:
        chat_id: The chat ID to fetch messages from

    Returns:
        List of tuples containing (timestamp, sender_name, text)
    """
    # Get current date in local timezone
    today = datetime.now(KYIV_TZ).date()
    local_start = datetime.combine(today, datetime.min.time(), tzinfo=KYIV_TZ)
    local_end = datetime.combine(today, datetime.max.time(), tzinfo=KYIV_TZ)

    # Convert to UTC for database query
    start_time_utc = local_start.astimezone(UTC).replace(tzinfo=None)
    end_time_utc = local_end.astimezone(UTC).replace(tzinfo=None)

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.timestamp, m.user_id, u.username, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1
            AND m.timestamp >= $2
            AND m.timestamp <= $3
            ORDER BY m.timestamp ASC
        """,
            chat_id,
            start_time_utc,
            end_time_utc,
        )

        # Convert timestamps back to local timezone for display
        return [
            (row["timestamp"].replace(tzinfo=UTC).astimezone(KYIV_TZ), _sender(chat_id, row), row["text"])
            for row in rows
        ]


async def get_last_n_messages_in_chat(chat_id: int, count: int) -> list[tuple[datetime, str, str]]:
    """
    Fetch the last n messages from the specified chat_id.

    Args:
        chat_id: The chat ID to fetch messages from
        count: Number of messages to fetch

    Returns:
        List of tuples containing (timestamp, sender_name, text)
    """
    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.timestamp, m.user_id, u.username, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1
            ORDER BY m.timestamp DESC
            LIMIT $2
        """,
            chat_id,
            count,
        )

        # Return in chronological order
        return [(row["timestamp"], _sender(chat_id, row), row["text"]) for row in reversed(rows)]


async def get_messages_for_chat_last_n_days(chat_id: int, days: int) -> list[tuple[datetime, str, str]]:
    """
    Fetch all messages from the specified chat_id for the last n calendar days.

    Args:
        chat_id: The chat ID to fetch messages from
        days: Number of days to look back (0 = today only)

    Returns:
        List of tuples containing (timestamp, sender_name, text)
    """
    logger = logging.getLogger(__name__)

    # Get current time in local timezone
    end_time = datetime.now(KYIV_TZ)
    start_time = end_time - timedelta(days=days)

    # Convert to UTC for database query
    start_time_utc = start_time.astimezone(UTC)
    end_time_utc = end_time.astimezone(UTC)

    # For PostgreSQL TIMESTAMP WITH TIME ZONE, we can pass timezone-aware datetimes
    # PostgreSQL will handle the conversion correctly
    logger.debug(f"Querying messages for chat {chat_id} from last {days} days ({start_time_utc} to {end_time_utc})")

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        # Query with timezone-aware datetimes - PostgreSQL will handle conversion
        rows = await conn.fetch(
            """
            SELECT m.timestamp, m.user_id, u.username, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1
            AND m.timestamp >= $2
            AND m.timestamp <= $3
            ORDER BY m.timestamp ASC
        """,
            chat_id,
            start_time_utc,
            end_time_utc,
        )

        logger.debug(f"Query returned {len(rows)} messages for chat {chat_id}")

        # Convert timestamps back to local timezone for display
        result = []
        for row in rows:
            timestamp = row["timestamp"]
            # Handle timezone-aware or naive timestamps from database
            if timestamp.tzinfo is None:
                # If naive, assume UTC
                timestamp = timestamp.replace(tzinfo=UTC)
            # Convert to local timezone
            local_timestamp = timestamp.astimezone(KYIV_TZ)
            result.append((local_timestamp, _sender(chat_id, row), row["text"] or ""))

        return result


async def get_messages_for_chat_date_period(
    chat_id: int, start_date: str | date, end_date: str | date
) -> list[tuple[datetime, str, str]]:
    """
    Fetch all messages from chat_id between start_date and end_date (inclusive).

    Args:
        chat_id: The chat ID to fetch messages from
        start_date: Start date (YYYY-MM-DD string or date object)
        end_date: End date (YYYY-MM-DD string or date object)

    Returns:
        List of tuples containing (timestamp, sender_name, text)
    """
    # Convert string dates to date objects if needed
    if isinstance(start_date, str):
        start_date = datetime.strptime(start_date, "%Y-%m-%d").date()
    if isinstance(end_date, str):
        end_date = datetime.strptime(end_date, "%Y-%m-%d").date()

    # Create datetime objects in local timezone
    local_start = datetime.combine(start_date, datetime.min.time(), tzinfo=KYIV_TZ)
    local_end = datetime.combine(end_date, datetime.max.time(), tzinfo=KYIV_TZ)

    # Convert to UTC for database query
    start_time_utc = local_start.astimezone(UTC).replace(tzinfo=None)
    end_time_utc = local_end.astimezone(UTC).replace(tzinfo=None)

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.timestamp, m.user_id, u.username, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1
            AND m.timestamp >= $2
            AND m.timestamp <= $3
            ORDER BY m.timestamp ASC
        """,
            chat_id,
            start_time_utc,
            end_time_utc,
        )

        # Convert timestamps back to local timezone for display
        return [
            (row["timestamp"].replace(tzinfo=UTC).astimezone(KYIV_TZ), _sender(chat_id, row), row["text"])
            for row in rows
        ]


async def get_messages_for_chat_single_date(chat_id: int, target_date: date | str) -> list[tuple[datetime, str, str]]:
    """
    Fetch all messages from the specified chat_id for a specific date.

    Args:
        chat_id: The chat ID to fetch messages from
        target_date: The target date (as date object or 'YYYY-MM-DD' string)

    Returns:
        List of tuples containing (timestamp, sender_name, text)
    """
    logger = logging.getLogger(__name__)

    try:
        # Convert string date to date object if needed
        if isinstance(target_date, str):
            target_date = datetime.strptime(target_date, "%Y-%m-%d").date()

        # Create date range in local timezone (Kyiv)
        local_tz = pytz.timezone("Europe/Kyiv")

        # Log the input parameters
        logger.info(f"Getting messages for chat_id: {chat_id}, date: {target_date}")

        # Create start of day and start of next day in local timezone
        local_start = local_tz.localize(datetime.combine(target_date, time.min))
        local_end = local_tz.localize(datetime.combine(target_date + timedelta(days=1), time.min))

        # Convert to UTC for database query
        start_utc = local_start.astimezone(UTC)
        end_utc = local_end.astimezone(UTC)

        logger.debug(f"Querying messages for chat {chat_id}, date {target_date} (UTC: {start_utc} to {end_utc})")

        pool = await Database.get_pool()
        async with pool.acquire() as conn:
            # Half-open interval [start, end) to cover the full Kyiv-local day cleanly
            rows = await conn.fetch(
                """
                SELECT m.timestamp, m.user_id, u.username, m.text
                FROM messages m
                LEFT JOIN users u ON m.user_id = u.user_id
                WHERE m.chat_id = $1
                AND m.timestamp >= $2
                AND m.timestamp < $3
                ORDER BY m.timestamp ASC
            """,
                chat_id,
                start_utc,
                end_utc,
            )

            if not rows:
                logger.info(f"No messages found for chat {chat_id} on {target_date}")
                return []

            # Convert timestamps back to local timezone for display
            messages = []
            error_count = 0

            for row in rows:
                try:
                    timestamp = row["timestamp"]
                    if timestamp is None:
                        logger.warning(f"Skipping message with null timestamp: {row}")
                        error_count += 1
                        continue

                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=UTC)

                    local_time = timestamp.astimezone(local_tz)
                    messages.append(
                        (
                            local_time,
                            _sender(chat_id, row),
                            row["text"] or "",  # Ensure text is never None
                        )
                    )
                except Exception as e:
                    logger.error(f"Error processing message row: {e}", exc_info=True)
                    error_count += 1

            if error_count > 0:
                logger.warning(f"Encountered {error_count} errors while processing messages")

            return messages

    except Exception as e:
        logger.error(f"Error in get_messages_for_chat_single_date: {str(e)}", exc_info=True)
        raise


# Recap "days" start at this Kyiv-local hour rather than midnight, so late-night
# conversations that run past 00:00 stay in the same recap.
RECAP_DAY_START_HOUR = 2


async def get_messages_for_recap(
    chat_id: int, target_date: date
) -> list[tuple[datetime, int, str | None, str | None, str]]:
    """
    Fetch human, non-command messages from chat_id for a Kyiv-local recap day,
    for building a daily recap. A recap day runs from RECAP_DAY_START_HOUR on
    target_date to RECAP_DAY_START_HOUR on the following date.

    Args:
        chat_id: The chat ID to fetch messages from
        target_date: The Kyiv-local date the recap day starts on

    Returns:
        List of tuples containing (local timestamp, message_id, username,
        first_name, text), oldest first. Bot messages, commands and GPT replies are excluded.
    """
    local_tz = pytz.timezone("Europe/Kyiv")
    day_start = time(hour=RECAP_DAY_START_HOUR)
    local_start = local_tz.localize(datetime.combine(target_date, day_start))
    local_end = local_tz.localize(datetime.combine(target_date + timedelta(days=1), day_start))

    start_naive = local_start.astimezone(pytz.UTC).replace(tzinfo=None)
    end_naive = local_end.astimezone(pytz.UTC).replace(tzinfo=None)

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.timestamp, m.message_id, m.user_id, u.username, u.first_name, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1
              AND m.timestamp >= $2
              AND m.timestamp < $3
              AND m.is_command = FALSE
              AND m.is_gpt_reply = FALSE
              AND COALESCE(u.is_bot, FALSE) = FALSE
              AND m.text IS NOT NULL
              AND m.text <> ''
            ORDER BY m.timestamp ASC
        """,
            chat_id,
            start_naive,
            end_naive,
        )

        # Private mode (/private): hide the sender's name, and @mentions of private
        # senders inside any message, so the recap cannot name them.
        private_usernames = {
            row["username"] for row in rows if row["username"] and privacy.is_private(row.get("user_id"), chat_id)
        }
        result = []
        for row in rows:
            username, first_name = row["username"], row["first_name"]
            if privacy.is_private(row.get("user_id"), chat_id):
                username, first_name = None, privacy.ANON_LABEL
            result.append(
                (
                    row["timestamp"].replace(tzinfo=pytz.UTC).astimezone(local_tz),
                    row["message_id"],
                    username,
                    first_name,
                    privacy.scrub_mentions(row["text"], private_usernames),
                )
            )
        return result


async def get_user_chat_stats(chat_id: int, user_id: int) -> dict[str, Any]:
    """
    Get message statistics for a specific user in a chat.

    Args:
        chat_id: The chat ID
        user_id: The user ID

    Returns:
        Dictionary containing message statistics
    """
    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        # Get total messages
        total_messages = await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM messages
            WHERE chat_id = $1 AND user_id = $2
        """,
            chat_id,
            user_id,
        )

        # Get messages in last 7 days
        week_ago = datetime.now(KYIV_TZ) - timedelta(days=7)
        messages_last_week = await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM messages
            WHERE chat_id = $1 AND user_id = $2 AND timestamp >= $3
        """,
            chat_id,
            user_id,
            week_ago,
        )

        # Get command usage
        command_stats = await conn.fetch(
            """
            SELECT split_part(command_name, '@', 1) AS base_command, COUNT(*) as count
            FROM messages
            WHERE chat_id = $1 AND user_id = $2 AND is_command = true
            GROUP BY base_command
            ORDER BY count DESC
        """,
            chat_id,
            user_id,
        )

        # Get most active hour
        active_hour = await conn.fetchval(
            """
            SELECT EXTRACT(HOUR FROM timestamp) as hour, COUNT(*) as count
            FROM messages
            WHERE chat_id = $1 AND user_id = $2
            GROUP BY hour
            ORDER BY count DESC
            LIMIT 1
        """,
            chat_id,
            user_id,
        )

        # Get first and last message timestamps
        first_message = await conn.fetchval(
            """
            SELECT timestamp
            FROM messages
            WHERE chat_id = $1 AND user_id = $2
            ORDER BY timestamp ASC
            LIMIT 1
        """,
            chat_id,
            user_id,
        )

        last_message = await conn.fetchval(
            """
            SELECT timestamp
            FROM messages
            WHERE chat_id = $1 AND user_id = $2
            ORDER BY timestamp DESC
            LIMIT 1
        """,
            chat_id,
            user_id,
        )

        return {
            "total_messages": total_messages,
            "messages_last_week": messages_last_week,
            "command_stats": [(row["base_command"], row["count"]) for row in command_stats],
            "most_active_hour": int(active_hour) if active_hour is not None else None,
            "first_message": first_message,
            "last_message": last_message,
        }


async def get_user_chat_stats_with_fallback(chat_id: int, user_id: int, username: str) -> dict[str, Any]:
    from modules.logger import general_logger

    general_logger.info(f"get_user_chat_stats_with_fallback: chat_id={chat_id}, user_id={user_id}, username={username}")

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        # Get all user_ids for this username
        user_ids = [user_id]
        rows = await conn.fetch(
            """
            SELECT user_id FROM users WHERE username = $1
        """,
            username,
        )
        for row in rows:
            if row["user_id"] not in user_ids:
                user_ids.append(row["user_id"])

        general_logger.info(f"get_user_chat_stats_with_fallback: user_ids={user_ids}")

        # Aggregate stats for all user_ids
        total_messages = await conn.fetchval(
            """
            SELECT COUNT(*) FROM messages WHERE chat_id = $1 AND user_id = ANY($2::bigint[])
        """,
            chat_id,
            user_ids,
        )

        general_logger.info(f"get_user_chat_stats_with_fallback: total_messages={total_messages}")

        week_ago = datetime.now(KYIV_TZ) - timedelta(days=7)
        messages_last_week = await conn.fetchval(
            """
            SELECT COUNT(*) FROM messages WHERE chat_id = $1 AND user_id = ANY($2::bigint[]) AND timestamp >= $3
        """,
            chat_id,
            user_ids,
            week_ago,
        )

        command_stats = await conn.fetch(
            """
            SELECT split_part(command_name, '@', 1) AS base_command, COUNT(*) as count
            FROM messages
            WHERE chat_id = $1 AND user_id = ANY($2::bigint[]) AND is_command = true
            GROUP BY base_command
            ORDER BY count DESC
        """,
            chat_id,
            user_ids,
        )

        active_hour = await conn.fetchval(
            """
            SELECT EXTRACT(HOUR FROM timestamp) as hour, COUNT(*) as count
            FROM messages
            WHERE chat_id = $1 AND user_id = ANY($2::bigint[])
            GROUP BY hour
            ORDER BY count DESC
            LIMIT 1
        """,
            chat_id,
            user_ids,
        )

        first_message = await conn.fetchval(
            """
            SELECT timestamp
            FROM messages
            WHERE chat_id = $1 AND user_id = ANY($2::bigint[])
            ORDER BY timestamp ASC
            LIMIT 1
        """,
            chat_id,
            user_ids,
        )

        last_message = await conn.fetchval(
            """
            SELECT timestamp
            FROM messages
            WHERE chat_id = $1 AND user_id = ANY($2::bigint[])
            ORDER BY timestamp DESC
            LIMIT 1
        """,
            chat_id,
            user_ids,
        )

        return {
            "total_messages": total_messages,
            "messages_last_week": messages_last_week,
            "command_stats": [(row["base_command"], row["count"]) for row in command_stats],
            "most_active_hour": int(active_hour) if active_hour is not None else None,
            "first_message": first_message,
            "last_message": last_message,
        }


async def get_last_message_for_user_in_chat(
    chat_id: int, user_id: int | None = None, username: str | None = None
) -> dict[str, Any] | None:
    """
    Get the last message (timestamp, username, text) for a user in a chat.
    If username is provided, will aggregate all user_ids with that username (for username changes).
    Returns None if not found.
    """
    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        user_ids = set()
        if username:
            rows = await conn.fetch(
                """
                SELECT user_id FROM users WHERE username = $1
            """,
                username,
            )
            for row in rows:
                user_ids.add(row["user_id"])
        if user_id is not None:
            user_ids.add(user_id)
        if not user_ids:
            return None
        # Debug log
        try:
            from modules.logger import general_logger

            general_logger.info(
                f"[missing] get_last_message_for_user_in_chat user_ids: {list(user_ids)} for chat_id={chat_id}"
            )
        except Exception:
            pass
        row = await conn.fetchrow(
            """
            SELECT m.timestamp, m.user_id, u.username, m.text
            FROM messages m
            LEFT JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1 AND m.user_id = ANY($2::bigint[])
            ORDER BY m.timestamp DESC
            LIMIT 1
        """,
            chat_id,
            list(user_ids),
        )
        if row:
            return {
                "timestamp": row["timestamp"],
                "user_id": row.get("user_id"),
                "username": _sender(chat_id, row),
                "text": row["text"],
            }
        return None
