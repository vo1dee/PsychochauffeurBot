"""
Usage analytics report command and scheduled weekly report.

Provides /report [days] for on-demand analytics and a weekly_report_callback
for scheduled delivery every Saturday at 23:00 Kyiv time.
"""

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from modules import privacy
from modules.const import KYIV_TZ
from modules.database import Database
from modules.logger import error_logger
from modules.utils import clock_emoji

logger = logging.getLogger(__name__)

WEEKLY_REPORT_CHAT_ID = int(os.getenv("REPORT_CHAT_ID", "0"))
WEEKLY_REPORT_THREAD_ID = int(os.getenv("REPORT_THREAD_ID", "0"))
REPORT_ALLOWED_USER_ID = int(os.getenv("REPORT_ALLOWED_USER_ID", "0"))
MAX_MESSAGE_LENGTH = 4096


def _pct_change(current: int, previous: int) -> str:
    if previous == 0:
        return "new" if current > 0 else "0%"
    change = round((current - previous) / previous * 100)
    if change > 0:
        return f"+{change}%"
    return f"{change}%"


async def fetch_report_data(days: int) -> dict[str, Any]:
    """Fetch all analytics data for the given period and its comparison period."""
    now = datetime.now(KYIV_TZ)
    period_start = now - timedelta(days=days)
    prev_start = period_start - timedelta(days=days)

    now_utc = now.astimezone(UTC)
    period_start_utc = period_start.astimezone(UTC)
    prev_start_utc = prev_start.astimezone(UTC)

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        # 1. Consolidated message metrics for both periods (totals, commands, prev active chats, media, stickers, GIFs, text)
        msg_counts = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE timestamp >= $1 AND timestamp < $2) AS current_total,
                COUNT(*) FILTER (WHERE timestamp >= $1 AND timestamp < $2 AND is_command = true) AS current_commands,
                COUNT(*) FILTER (WHERE timestamp >= $3 AND timestamp < $1) AS prev_total,
                COUNT(*) FILTER (WHERE timestamp >= $3 AND timestamp < $1 AND is_command = true) AS prev_commands,
                COUNT(DISTINCT chat_id) FILTER (WHERE timestamp >= $3 AND timestamp < $1) AS prev_active,
                COUNT(*) FILTER (
                    WHERE timestamp >= $1 AND timestamp < $2
                      AND (raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                           OR raw_telegram_message ? 'video_note')
                ) AS media_current,
                COUNT(*) FILTER (
                    WHERE timestamp >= $3 AND timestamp < $1
                      AND (raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                           OR raw_telegram_message ? 'video_note')
                ) AS media_prev,
                COUNT(*) FILTER (
                    WHERE timestamp >= $1 AND timestamp < $2
                      AND raw_telegram_message ? 'sticker'
                ) AS stickers_current,
                COUNT(*) FILTER (
                    WHERE timestamp >= $3 AND timestamp < $1
                      AND raw_telegram_message ? 'sticker'
                ) AS stickers_prev,
                COUNT(*) FILTER (
                    WHERE timestamp >= $1 AND timestamp < $2
                      AND raw_telegram_message ? 'animation'
                ) AS gifs_current,
                COUNT(*) FILTER (
                    WHERE timestamp >= $3 AND timestamp < $1
                      AND raw_telegram_message ? 'animation'
                ) AS gifs_prev,
                COUNT(*) FILTER (
                    WHERE timestamp >= $1 AND timestamp < $2
                      AND is_command = false
                      AND is_gpt_reply = false
                      AND NOT (raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                               OR raw_telegram_message ? 'video_note' OR raw_telegram_message ? 'sticker'
                               OR raw_telegram_message ? 'animation')
                ) AS text_msgs_current,
                COUNT(*) FILTER (
                    WHERE timestamp >= $3 AND timestamp < $1
                      AND is_command = false
                      AND is_gpt_reply = false
                      AND NOT (raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                               OR raw_telegram_message ? 'video_note' OR raw_telegram_message ? 'sticker'
                               OR raw_telegram_message ? 'animation')
                ) AS text_msgs_prev
            FROM messages
            WHERE timestamp >= $3 AND timestamp < $2
        """,
            period_start_utc,
            now_utc,
            prev_start_utc,
        )

        # 2. Consolidated bot_events metrics (url_modification, video_download, reaction, song_sent)
        event_counts = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE event_type = 'url_modification' AND timestamp >= $1 AND timestamp < $2
                ) AS url_mods_current,
                COUNT(*) FILTER (
                    WHERE event_type = 'url_modification' AND timestamp >= $3 AND timestamp < $1
                ) AS url_mods_prev,
                COUNT(*) FILTER (
                    WHERE event_type = 'video_download' AND timestamp >= $1 AND timestamp < $2
                ) AS vid_downloads_current,
                COUNT(*) FILTER (
                    WHERE event_type = 'video_download' AND timestamp >= $3 AND timestamp < $1
                ) AS vid_downloads_prev,
                COUNT(*) FILTER (
                    WHERE event_type = 'reaction' AND timestamp >= $1 AND timestamp < $2
                ) AS reactions_current,
                COUNT(*) FILTER (
                    WHERE event_type = 'reaction' AND timestamp >= $3 AND timestamp < $1
                ) AS reactions_prev,
                COUNT(*) FILTER (
                    WHERE event_type = 'song_sent' AND timestamp >= $1 AND timestamp < $2
                ) AS songs_current,
                COUNT(*) FILTER (
                    WHERE event_type = 'song_sent' AND timestamp >= $3 AND timestamp < $1
                ) AS songs_prev
            FROM bot_events
            WHERE event_type IN ('url_modification', 'video_download', 'reaction', 'song_sent')
              AND timestamp >= $3 AND timestamp < $2
        """,
            period_start_utc,
            now_utc,
            prev_start_utc,
        )

        # 3. Chat lifecycle counts (total, new in period, inactive >14d) in one scan
        chat_lifecycle = await conn.fetchrow(
            """
            SELECT
                COUNT(*) AS total_chats,
                COUNT(*) FILTER (WHERE first_ts >= $1 AND first_ts < $2) AS new_chats,
                COUNT(*) FILTER (WHERE last_ts < $3) AS inactive_count
            FROM (
                SELECT chat_id, MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts
                FROM messages
                GROUP BY chat_id
            ) sub
        """,
            period_start_utc,
            now_utc,
            (now - timedelta(days=14)).astimezone(UTC),
        )

        # 4. Active chats with titles and message counts (current period)
        active_chats = await conn.fetch(
            """
            SELECT m.chat_id, c.title, COUNT(*) AS cnt
            FROM messages m
            LEFT JOIN chats c ON m.chat_id = c.chat_id
            WHERE m.timestamp >= $1 AND m.timestamp < $2
            GROUP BY m.chat_id, c.title
            ORDER BY cnt DESC
        """,
            period_start_utc,
            now_utc,
        )

        # 5. Top commands
        top_commands = await conn.fetch(
            """
            SELECT command_name, COUNT(*) AS cnt
            FROM messages
            WHERE timestamp >= $1 AND timestamp < $2
              AND is_command = true AND command_name IS NOT NULL
            GROUP BY command_name
            ORDER BY cnt DESC LIMIT 10
        """,
            period_start_utc,
            now_utc,
        )

        # 6. Top users (excluding bots)
        top_users = await conn.fetch(
            """
            SELECT u.user_id, u.username, u.first_name, COUNT(*) AS cnt
            FROM messages m
            JOIN users u ON m.user_id = u.user_id
            WHERE m.timestamp >= $1 AND m.timestamp < $2 AND u.is_bot = false
            GROUP BY u.user_id, u.username, u.first_name
            ORDER BY cnt DESC LIMIT 5
        """,
            period_start_utc,
            now_utc,
        )

        # 7. Hourly and daily distributions in a single scan (Kyiv time)
        time_buckets = await conn.fetch(
            """
            SELECT
                hour,
                day,
                COUNT(*) AS cnt,
                COUNT(*) FILTER (WHERE is_command = true) AS commands
            FROM (
                SELECT
                    EXTRACT(HOUR FROM timestamp AT TIME ZONE 'Europe/Kyiv')::int AS hour,
                    (timestamp AT TIME ZONE 'Europe/Kyiv')::date AS day,
                    is_command
                FROM messages
                WHERE timestamp >= $1 AND timestamp < $2
            ) sub
            GROUP BY GROUPING SETS ((hour), (day))
        """,
            period_start_utc,
            now_utc,
        )
        hourly = sorted(
            ({"hour": r["hour"], "cnt": r["cnt"]} for r in time_buckets if r["hour"] is not None),
            key=lambda r: r["hour"],
        )
        daily = sorted(
            (
                {"day": r["day"], "total": r["cnt"], "commands": r["commands"]}
                for r in time_buckets
                if r["day"] is not None
            ),
            key=lambda r: r["day"],
        )

    return {
        "now": now,
        "period_start": period_start,
        "current_total": msg_counts["current_total"] or 0,
        "current_commands": msg_counts["current_commands"] or 0,
        "prev_total": msg_counts["prev_total"] or 0,
        "prev_commands": msg_counts["prev_commands"] or 0,
        "active_chats": active_chats,
        "prev_active_count": msg_counts["prev_active"] or 0,
        "new_chats": (chat_lifecycle["new_chats"] or 0) if chat_lifecycle else 0,
        "top_commands": top_commands,
        "top_users": top_users,
        "hourly": hourly,
        "daily": daily,
        "inactive_count": (chat_lifecycle["inactive_count"] or 0) if chat_lifecycle else 0,
        "total_chats": (chat_lifecycle["total_chats"] or 0) if chat_lifecycle else 0,
        "url_mods_current": event_counts["url_mods_current"] or 0,
        "url_mods_prev": event_counts["url_mods_prev"] or 0,
        "vid_downloads_current": event_counts["vid_downloads_current"] or 0,
        "vid_downloads_prev": event_counts["vid_downloads_prev"] or 0,
        "media_current": msg_counts["media_current"] or 0,
        "media_prev": msg_counts["media_prev"] or 0,
        "reactions_current": event_counts["reactions_current"] or 0,
        "reactions_prev": event_counts["reactions_prev"] or 0,
        "stickers_current": msg_counts["stickers_current"] or 0,
        "stickers_prev": msg_counts["stickers_prev"] or 0,
        "gifs_current": msg_counts["gifs_current"] or 0,
        "gifs_prev": msg_counts["gifs_prev"] or 0,
        "songs_current": event_counts["songs_current"] or 0,
        "songs_prev": event_counts["songs_prev"] or 0,
        "text_msgs_current": msg_counts["text_msgs_current"] or 0,
        "text_msgs_prev": msg_counts["text_msgs_prev"] or 0,
    }


def _html(text: str) -> str:
    """Escape HTML special characters in dynamic text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _peak_start_hour(hourly: list) -> int | None:
    """Return the start hour (0-23) of the busiest 2-hour window, or None if no data."""
    if not hourly:
        return None
    hour_map = {r["hour"]: r["cnt"] for r in hourly}
    best_start, best_total = 0, 0
    for h in range(24):
        total = hour_map.get(h, 0) + hour_map.get((h + 1) % 24, 0)
        if total > best_total:
            best_start, best_total = h, total
    return best_start


def _peak_time_range(hourly: list) -> str:
    """Find the best 2-hour window from hourly data."""
    start = _peak_start_hour(hourly)
    if start is None:
        return "N/A"
    end = (start + 2) % 24
    return f"{start:02d}:00–{end:02d}:00"


def _user_label(user: Any) -> str:
    """@username / first name, or ANON_LABEL for users with personal private mode on."""
    if privacy.is_user_private(user.get("user_id")):
        return privacy.ANON_LABEL
    return f"@{user['username']}" if user["username"] else _html(user["first_name"])


def _build_insights(data: dict[str, Any], days: int) -> str:
    """Build the single-line insights paragraph."""
    parts: list[str] = []

    active_count = len(data["active_chats"])
    total_chats = data["total_chats"]
    retention = round(active_count / total_chats * 100) if total_chats > 0 else 0
    parts.append(f"Retention {retention}%")

    # Power users
    if data["top_users"]:
        names = [_user_label(u) for u in data["top_users"][:3]]
        parts.append(f"power users: {', '.join(names)}")

    # Anomaly detection: find biggest daily spike/drop
    daily = data["daily"]
    day_names_full = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    if daily and len(daily) >= 2:
        avg = sum(r["total"] for r in daily) / len(daily)
        if avg > 0:
            best = max(daily, key=lambda r: r["total"])
            worst = min(daily, key=lambda r: r["total"])
            best_pct = round((best["total"] - avg) / avg * 100)
            worst_pct = round((worst["total"] - avg) / avg * 100)
            best_dow = day_names_full[best["day"].weekday()]
            worst_dow = day_names_full[worst["day"].weekday()]
            if best_pct >= 20:
                top_cmd_name = ""
                if data["top_commands"]:
                    top_cmd_name = f" driven by /{data['top_commands'][0]['command_name'].split('@')[0]} usage"
                parts.append(f"big {best_dow} spike (+{best_pct}%){top_cmd_name}")
            elif worst_pct <= -20:
                parts.append(f"notable {worst_dow} dip ({worst_pct}%)")

    # Trend sentence
    cur_total = data["current_total"]
    prev_total = data["prev_total"]
    if prev_total > 0:
        change = round((cur_total - prev_total) / prev_total * 100)
        if change > 5:
            parts.append("activity trending up overall")
        elif change < -5:
            parts.append("activity cooled vs previous period")
        else:
            parts.append("activity stable vs previous period")

    return ". ".join(parts) + "."


def format_report(data: dict[str, Any], days: int) -> str:
    """Format analytics data into a concise, insight-driven HTML report."""
    start_str = data["period_start"].strftime("%b %d")
    end_str = data["now"].strftime("%b %d")

    cur_total = data["current_total"]
    prev_total = data["prev_total"]
    cur_cmds = data["current_commands"]
    prev_cmds = data["prev_commands"]
    active = data["active_chats"]
    active_count = len(active)
    new_chats = data["new_chats"]
    inactive = data["inactive_count"]

    lines = [
        f"📊 <b>Weekly Intelligence Report ({start_str}–{end_str})</b>",
        "",
        f"📨 <b>Messages:</b> {cur_total:,} ({_pct_change(cur_total, prev_total)})",
        f"📝 <b>Text messages:</b> {data['text_msgs_current']:,} ({_pct_change(data['text_msgs_current'], data['text_msgs_prev'])})",
        f"📈 <b>Commands:</b> {cur_cmds} ({_pct_change(cur_cmds, prev_cmds)})",
        f"🔗 <b>URL modifications:</b> {data['url_mods_current']:,} ({_pct_change(data['url_mods_current'], data['url_mods_prev'])})",
        f"📥 <b>Video downloads:</b> {data['vid_downloads_current']:,} ({_pct_change(data['vid_downloads_current'], data['vid_downloads_prev'])})",
        f"🖼 <b>Media sent:</b> {data['media_current']:,} ({_pct_change(data['media_current'], data['media_prev'])})",
        f"👍 <b>Reactions:</b> {data['reactions_current']:,} ({_pct_change(data['reactions_current'], data['reactions_prev'])})",
        f"🎭 <b>Stickers sent:</b> {data['stickers_current']:,} ({_pct_change(data['stickers_current'], data['stickers_prev'])})",
        f"🎞 <b>GIFs sent:</b> {data['gifs_current']:,} ({_pct_change(data['gifs_current'], data['gifs_prev'])})",
        f"🎵 <b>Songs sent:</b> {data['songs_current']:,} ({_pct_change(data['songs_current'], data['songs_prev'])})",
        f"👥 <b>Active chats:</b> {active_count} ({new_chats} new)",
    ]

    if data["top_commands"]:
        cmd_name = data["top_commands"][0]["command_name"].split("@")[0]
        lines.append(f"🔥 <b>Most used feature:</b> /{_html(cmd_name)}")

    lines.append(f"😴 <b>Dead chats:</b> {inactive} (no activity in 14 days)")
    _peak_h = _peak_start_hour(data["hourly"])
    _peak_icon = clock_emoji(_peak_h) if _peak_h is not None else "⏱"
    lines.append(f"{_peak_icon} <b>Peak time:</b> {_peak_time_range(data['hourly'])}")

    # Top commands
    if data["top_commands"]:
        lines.append("")
        lines.append("🏆 <b>Top commands:</b>")
        for i, cmd in enumerate(data["top_commands"][:5], 1):
            name = cmd["command_name"].split("@")[0]
            lines.append(f" {i}. /{_html(name)} — {cmd['cnt']}")

    # Top users
    if data["top_users"]:
        lines.append("")
        lines.append("👤 <b>Top users:</b>")
        for i, user in enumerate(data["top_users"][:5], 1):
            name = _user_label(user)
            lines.append(f" {i}. {name} — {user['cnt']:,}")

    # Chat activity
    if active:
        total_msgs = sum(c["cnt"] for c in active)
        lines.append("")
        lines.append("📡 <b>Chat activity:</b>")
        for chat in active[:4]:
            title = _html(chat["title"] or f"Private {chat['chat_id']}")
            pct = round(chat["cnt"] / total_msgs * 100) if total_msgs > 0 else 0
            lines.append(f" • {title} — {chat['cnt']:,} ({pct}%)")
        remaining = len(active) - 4
        if remaining > 0:
            remaining_msgs = sum(c["cnt"] for c in active[4:])
            pct = round(remaining_msgs / total_msgs * 100) if total_msgs > 0 else 0
            lines.append(f" • {remaining} other chats — {remaining_msgs:,} ({pct}%)")

    # Insights
    lines.append("")
    lines.append(f"🔍 <b>Insights:</b> {_build_insights(data, days)}")

    report = "\n".join(lines)

    if len(report) > MAX_MESSAGE_LENGTH:
        report = report[: MAX_MESSAGE_LENGTH - 20] + "\n...(truncated)"

    return report


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /report [days] command. Restricted to owner in the report chat."""
    if not update.message:
        return

    chat_id = update.effective_chat.id if update.effective_chat else None
    user_id = update.effective_user.id if update.effective_user else None
    if chat_id != WEEKLY_REPORT_CHAT_ID or user_id != REPORT_ALLOWED_USER_ID:
        return

    try:
        args = context.args if hasattr(context, "args") else []
        days = int(args[0]) if args else 7
        if days < 1 or days > 365:
            await update.message.reply_text("❌ Number of days must be between 1 and 365.")
            return
    except (ValueError, IndexError):
        await update.message.reply_text("❌ Usage: /report or /report 30")
        return

    try:
        progress_msg = await update.message.reply_text("⏳ Generating report...")
        data = await fetch_report_data(days)
        text = format_report(data, days)
        await progress_msg.edit_text(text, parse_mode="HTML")
    except Exception as e:
        error_logger.error(f"Error in /report command: {e}", exc_info=True)
        try:
            await update.message.reply_text("❌ Error generating report. Try again later.")
        except Exception:
            pass


async def weekly_report_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Scheduled callback: send weekly report every Saturday at 23:00 Kyiv time."""
    try:
        data = await fetch_report_data(7)
        text = format_report(data, 7)
        await context.bot.send_message(
            chat_id=WEEKLY_REPORT_CHAT_ID,
            text=text,
            parse_mode="HTML",
            message_thread_id=WEEKLY_REPORT_THREAD_ID,
        )
        logger.info("Weekly report sent successfully")
    except Exception as e:
        error_logger.error(f"Error sending weekly report: {e}", exc_info=True)
