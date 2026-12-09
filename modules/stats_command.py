"""
Per-chat activity statistics command.

Provides /stats [days|all] for on-demand chat-specific analytics
with engagement insights, weekday activity charts, and trend analysis.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from config_v2.manager import get_config
from config_v2.schema import ChatBehaviorConfig
from modules import privacy
from modules.chat_analysis import get_user_chat_stats_with_fallback
from modules.const import KYIV_TZ
from modules.database import Database
from modules.logger import error_logger, general_logger
from modules.report_command import _pct_change, _peak_start_hour, _peak_time_range
from modules.utils import clock_emoji

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 4096
DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
BLOCKS = " ▏▎▍▌▋▊▉█"


def _html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _empty_stats_data(now: datetime, period_start: datetime, is_all_time: bool) -> dict[str, Any]:
    return {
        "now": now,
        "period_start": period_start,
        "is_all_time": is_all_time,
        "days": (now - period_start).days or 1,
        "current_total": 0,
        "current_commands": 0,
        "prev_total": 0,
        "prev_commands": 0,
        "active_users": [],
        "new_users_count": 0,
        "inactive_users_count": 0,
        "top_commands": [],
        "hourly": [],
        "weekday": [],
        "avg_response_seconds": None,
        "prev_avg_response_seconds": None,
        "url_mods_current": 0,
        "url_mods_prev": 0,
        "vid_downloads_current": 0,
        "vid_downloads_prev": 0,
        "media_current": 0,
        "media_prev": 0,
        "reactions_current": 0,
        "reactions_prev": 0,
        "stickers_current": 0,
        "stickers_prev": 0,
        "gifs_current": 0,
        "gifs_prev": 0,
        "songs_current": 0,
        "songs_prev": 0,
        "text_msgs_current": 0,
        "text_msgs_prev": 0,
        "top_users": [],
    }


async def fetch_stats_data(chat_id: int, days: int | None = None) -> dict[str, Any]:
    """Fetch all chat-specific analytics data for the given period."""
    now = datetime.now(KYIV_TZ)
    now_utc = now.astimezone(UTC)
    is_all_time = days is None

    pool = await Database.get_pool()
    async with pool.acquire() as conn:
        if is_all_time:
            earliest = await conn.fetchval("SELECT MIN(timestamp) FROM messages WHERE chat_id = $1", chat_id)
            if earliest is None:
                return _empty_stats_data(now, now, is_all_time=True)
            period_start_utc = earliest
            period_start = earliest.astimezone(KYIV_TZ)
            prev_start_utc = None
            actual_days = (now_utc - period_start_utc).days or 1
        else:
            period_start = now - timedelta(days=days)
            period_start_utc = period_start.astimezone(UTC)
            prev_start_utc = (period_start - timedelta(days=days)).astimezone(UTC)
            actual_days = days

        _prev_bound = prev_start_utc if prev_start_utc is not None else period_start_utc

        # 1. Consolidated message counts (total, commands, media, stickers, GIFs, text)
        msg_counts = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE timestamp >= $1 AND timestamp < $2) AS current_total,
                COUNT(*) FILTER (WHERE timestamp >= $1 AND timestamp < $2 AND is_command = true) AS current_commands,
                COUNT(*) FILTER (WHERE timestamp >= $3 AND timestamp < $1) AS prev_total,
                COUNT(*) FILTER (WHERE timestamp >= $3 AND timestamp < $1 AND is_command = true) AS prev_commands,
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
            WHERE chat_id = $4 AND timestamp >= $3 AND timestamp < $2
        """,
            period_start_utc,
            now_utc,
            _prev_bound,
            chat_id,
        )

        # 2. Consolidated bot_events counts (url_modification, video_download, reaction, song_sent)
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
            WHERE chat_id = $4
              AND event_type IN ('url_modification', 'video_download', 'reaction', 'song_sent')
              AND timestamp >= $3 AND timestamp < $2
        """,
            period_start_utc,
            now_utc,
            _prev_bound,
            chat_id,
        )

        # 3. Active users + top users leaderboard (single non-bot grouped query)
        active_users = await conn.fetch(
            """
            SELECT m.user_id, u.username, u.first_name, COUNT(*) AS cnt
            FROM messages m
            JOIN users u ON m.user_id = u.user_id
            WHERE m.chat_id = $1 AND m.timestamp >= $2 AND m.timestamp < $3
              AND u.is_bot = false
            GROUP BY m.user_id, u.username, u.first_name
            ORDER BY cnt DESC
        """,
            chat_id,
            period_start_utc,
            now_utc,
        )
        # Private mode (/private): leaderboard shows these users as ANON_LABEL
        top_users = [{**dict(u), "private": privacy.is_private(u["user_id"], chat_id)} for u in active_users[:5]]

        # 4. New users (first message in this chat falls in current period)
        new_users = await conn.fetchval(
            """
            SELECT COUNT(*) FROM (
                SELECT user_id FROM messages
                WHERE chat_id = $1
                GROUP BY user_id
                HAVING MIN(timestamp) >= $2 AND MIN(timestamp) < $3
            ) sub
        """,
            chat_id,
            period_start_utc,
            now_utc,
        )

        # 5. Inactive users (active in previous period, absent in current)
        inactive_users = 0
        if prev_start_utc is not None:
            inactive_users = await conn.fetchval(
                """
                SELECT COUNT(*) FROM (
                    SELECT DISTINCT user_id FROM messages
                    WHERE chat_id = $1 AND timestamp >= $2 AND timestamp < $3
                    EXCEPT
                    SELECT DISTINCT user_id FROM messages
                    WHERE chat_id = $1 AND timestamp >= $3 AND timestamp < $4
                ) sub
            """,
                chat_id,
                prev_start_utc,
                period_start_utc,
                now_utc,
            )

        # 6. Top commands
        top_commands = await conn.fetch(
            """
            SELECT command_name, COUNT(*) AS cnt
            FROM messages
            WHERE chat_id = $1 AND timestamp >= $2 AND timestamp < $3
              AND is_command = true AND command_name IS NOT NULL
            GROUP BY command_name
            ORDER BY cnt DESC LIMIT 5
        """,
            chat_id,
            period_start_utc,
            now_utc,
        )

        # 7. Hourly and weekday distributions in a single scan (Kyiv time)
        time_buckets = await conn.fetch(
            """
            SELECT hour, dow, COUNT(*) AS cnt
            FROM (
                SELECT
                    EXTRACT(HOUR FROM timestamp AT TIME ZONE 'Europe/Kyiv')::int AS hour,
                    EXTRACT(DOW FROM timestamp AT TIME ZONE 'Europe/Kyiv')::int AS dow
                FROM messages
                WHERE chat_id = $1 AND timestamp >= $2 AND timestamp < $3
            ) sub
            GROUP BY GROUPING SETS ((hour), (dow))
        """,
            chat_id,
            period_start_utc,
            now_utc,
        )
        hourly = sorted(
            ({"hour": r["hour"], "cnt": r["cnt"]} for r in time_buckets if r["hour"] is not None),
            key=lambda r: r["hour"],
        )
        weekday = sorted(
            ({"dow": r["dow"], "cnt": r["cnt"]} for r in time_buckets if r["dow"] is not None),
            key=lambda r: r["dow"],
        )

        # 8. Median response times for current and previous periods (single self-join)
        avg_response_seconds, prev_avg_response_seconds = await _calc_response_times(
            conn, chat_id, period_start_utc, now_utc, _prev_bound, has_prev=prev_start_utc is not None
        )

    has_prev = prev_start_utc is not None
    return {
        "now": now,
        "period_start": period_start,
        "is_all_time": is_all_time,
        "days": actual_days,
        "current_total": msg_counts["current_total"] or 0,
        "current_commands": msg_counts["current_commands"] or 0,
        "prev_total": (msg_counts["prev_total"] or 0) if has_prev else 0,
        "prev_commands": (msg_counts["prev_commands"] or 0) if has_prev else 0,
        "active_users": active_users,
        "new_users_count": new_users or 0,
        "inactive_users_count": inactive_users or 0,
        "top_commands": top_commands,
        "hourly": hourly,
        "weekday": weekday,
        "avg_response_seconds": avg_response_seconds,
        "prev_avg_response_seconds": prev_avg_response_seconds,
        "url_mods_current": event_counts["url_mods_current"] or 0,
        "url_mods_prev": (event_counts["url_mods_prev"] or 0) if has_prev else 0,
        "vid_downloads_current": event_counts["vid_downloads_current"] or 0,
        "vid_downloads_prev": (event_counts["vid_downloads_prev"] or 0) if has_prev else 0,
        "media_current": msg_counts["media_current"] or 0,
        "media_prev": (msg_counts["media_prev"] or 0) if has_prev else 0,
        "reactions_current": event_counts["reactions_current"] or 0,
        "reactions_prev": (event_counts["reactions_prev"] or 0) if has_prev else 0,
        "stickers_current": msg_counts["stickers_current"] or 0,
        "stickers_prev": (msg_counts["stickers_prev"] or 0) if has_prev else 0,
        "gifs_current": msg_counts["gifs_current"] or 0,
        "gifs_prev": (msg_counts["gifs_prev"] or 0) if has_prev else 0,
        "songs_current": event_counts["songs_current"] or 0,
        "songs_prev": (event_counts["songs_prev"] or 0) if has_prev else 0,
        "text_msgs_current": msg_counts["text_msgs_current"] or 0,
        "text_msgs_prev": (msg_counts["text_msgs_prev"] or 0) if has_prev else 0,
        "top_users": top_users,
    }


async def _calc_response_times(
    conn: Any,
    chat_id: int,
    period_start_utc: datetime,
    now_utc: datetime,
    prev_bound_utc: datetime,
    *,
    has_prev: bool,
) -> tuple[float | None, float | None]:
    """Calculate median response time (seconds) for current and previous periods in one query."""
    row = await conn.fetchrow(
        """
        SELECT
            PERCENTILE_CONT(0.5) WITHIN GROUP (
                ORDER BY EXTRACT(EPOCH FROM (reply.timestamp - original.timestamp))
            ) FILTER (WHERE reply.timestamp >= $1 AND reply.timestamp < $2) AS current_median,
            PERCENTILE_CONT(0.5) WITHIN GROUP (
                ORDER BY EXTRACT(EPOCH FROM (reply.timestamp - original.timestamp))
            ) FILTER (WHERE reply.timestamp >= $3 AND reply.timestamp < $1) AS prev_median
        FROM messages reply
        JOIN messages original
            ON original.chat_id = reply.chat_id
            AND original.message_id = reply.replied_to_message_id
        WHERE reply.chat_id = $4
            AND reply.timestamp >= $3 AND reply.timestamp < $2
            AND reply.replied_to_message_id IS NOT NULL
            AND reply.is_gpt_reply = false
            AND EXTRACT(EPOCH FROM (reply.timestamp - original.timestamp)) > 0
            AND EXTRACT(EPOCH FROM (reply.timestamp - original.timestamp)) < 86400
    """,
        period_start_utc,
        now_utc,
        prev_bound_utc,
        chat_id,
    )
    if not row:
        return None, None
    current_median = float(row["current_median"]) if row["current_median"] is not None else None
    prev_median = float(row["prev_median"]) if (has_prev and row["prev_median"] is not None) else None
    return current_median, prev_median


def _build_weekday_chart(weekday_data: list) -> str:
    """Build ASCII weekday activity chart with unicode blocks."""
    dow_map = {r["dow"]: r["cnt"] for r in weekday_data}
    max_cnt = max(dow_map.values()) if dow_map else 0
    if max_cnt == 0:
        return "  No activity data"

    peak_dow = max(dow_map, key=lambda d: dow_map[d])
    max_bar_width = 16
    lines = []
    for dow in range(7):
        cnt = dow_map.get(dow, 0)
        name = DAY_NAMES[dow]
        if max_cnt > 0 and cnt > 0:
            ratio = cnt / max_cnt
            full_blocks = int(ratio * max_bar_width)
            remainder = (ratio * max_bar_width) - full_blocks
            partial_idx = int(remainder * 8)
            bar = BLOCKS[-1] * full_blocks
            if partial_idx > 0 and full_blocks < max_bar_width:
                bar += BLOCKS[partial_idx]
        else:
            bar = ""
        marker = " \u2190 peak" if dow == peak_dow else ""
        lines.append(f"{name} {bar} {cnt:,}{marker}")
    return "\n".join(lines)


def _format_response_time(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        return f"{int(seconds // 60)}m {int(seconds % 60)}s"
    else:
        return f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m"


def _build_engagement_trend(data: dict[str, Any]) -> str:
    active_count = len(data["active_users"])
    new_count = data["new_users_count"]
    cur = data["current_total"]
    prev = data["prev_total"]

    if data["is_all_time"] or prev == 0:
        if active_count > 0:
            return f"{active_count} users contributed to this chat's history."
        return "No significant activity recorded."

    change_pct = round((cur - prev) / prev * 100) if prev > 0 else 0
    if change_pct > 20:
        trend = "Activity surging"
    elif change_pct > 5:
        trend = "Activity growing"
    elif change_pct > -5:
        trend = "Activity stable"
    elif change_pct > -20:
        trend = "Activity declining"
    else:
        trend = "Activity dropped significantly"

    extras = []
    if new_count > 0:
        extras.append(f"{new_count} new participant{'s' if new_count != 1 else ''}")
    if data["inactive_users_count"] > 0:
        extras.append(f"{data['inactive_users_count']} went quiet")
    if extras:
        trend += f" ({', '.join(extras)})"
    return trend + "."


def _build_ai_analysis(data: dict[str, Any]) -> str:
    sentences: list[str] = []
    cur_total = data["current_total"]
    prev_total = data["prev_total"]
    days = data["days"]

    # Volume characterization
    msgs_per_day = round(cur_total / days, 1) if days > 0 else 0
    if msgs_per_day > 50:
        sentences.append(f"Highly active chat averaging {msgs_per_day} messages/day.")
    elif msgs_per_day > 10:
        sentences.append(f"Moderate activity with ~{msgs_per_day} messages/day.")
    elif msgs_per_day > 0:
        sentences.append(f"Light activity at ~{msgs_per_day} messages/day.")
    else:
        sentences.append("No messages recorded in this period.")
        return sentences[0]

    # Period-over-period comparison
    if not data["is_all_time"] and prev_total > 0:
        change = round((cur_total - prev_total) / prev_total * 100)
        direction = "up" if change > 0 else "down"
        if abs(change) >= 5:
            driver = ""
            if data["top_commands"]:
                cmd = data["top_commands"][0]["command_name"].split("@")[0]
                driver = f", driven by /{cmd} usage"
            sentences.append(f"Volume is {direction} {abs(change)}% vs the previous period{driver}.")

    # Weekday pattern
    weekday = data.get("weekday", [])
    if weekday:
        dow_map = {r["dow"]: r["cnt"] for r in weekday}
        if dow_map:
            peak_dow = max(dow_map, key=lambda d: dow_map[d])
            low_dow = min(dow_map, key=lambda d: dow_map[d])
            peak_cnt = dow_map[peak_dow]
            low_cnt = dow_map[low_dow]
            if low_cnt > 0 and peak_cnt > low_cnt * 1.5:
                sentences.append(
                    f"{DAY_NAMES[peak_dow]} is the peak day ({peak_cnt:,} msgs), "
                    f"while {DAY_NAMES[low_dow]} is the quietest ({low_cnt:,})."
                )

    # Response time insight
    avg_rt = data.get("avg_response_seconds")
    if avg_rt is not None:
        if avg_rt < 60:
            sentences.append("Very fast replies indicate real-time engagement.")
        elif avg_rt < 300:
            sentences.append("Quick response times suggest active monitoring.")
        elif avg_rt < 3600:
            sentences.append("Response pace is typical for asynchronous chats.")

    # Peak time
    hourly = data.get("hourly", [])
    if hourly:
        peak_range = _peak_time_range(hourly)
        sentences.append(f"The {peak_range} Kyiv window is the dominant activity zone.")

    return " ".join(sentences[:4])


def format_stats(data: dict[str, Any]) -> str:
    """Format chat stats into HTML output."""
    days = data["days"]
    is_all_time = data["is_all_time"]
    cur_total = data["current_total"]
    prev_total = data["prev_total"]
    active_count = len(data["active_users"])
    new_count = data["new_users_count"]
    inactive_count = data["inactive_users_count"]

    header = "📊 <b>Chat Statistics (All Time)</b>" if is_all_time else f"📊 <b>Chat Statistics (Last {days} Days)</b>"
    lines = [header, ""]

    # Messages
    if is_all_time:
        lines.append(f"💬 <b>Messages sent:</b> {cur_total:,}")
    else:
        lines.append(f"💬 <b>Messages sent:</b> {cur_total:,} ({_pct_change(cur_total, prev_total)})")

    # Text messages
    text_msgs_cur = data["text_msgs_current"]
    text_msgs_prev = data["text_msgs_prev"]
    if is_all_time:
        lines.append(f"📝 <b>Text messages:</b> {text_msgs_cur:,}")
    else:
        lines.append(f"📝 <b>Text messages:</b> {text_msgs_cur:,} ({_pct_change(text_msgs_cur, text_msgs_prev)})")

    # URL modifications
    url_mods_cur = data["url_mods_current"]
    url_mods_prev = data["url_mods_prev"]
    if url_mods_cur > 0 or not is_all_time:
        mods_str = f"{url_mods_cur:,}"
        if not is_all_time:
            mods_str += f" ({_pct_change(url_mods_cur, url_mods_prev)})"
        lines.append(f"🔗 <b>URL modifications:</b> {mods_str}")

    # Video downloads
    vid_dl_cur = data["vid_downloads_current"]
    vid_dl_prev = data["vid_downloads_prev"]
    if vid_dl_cur > 0 or not is_all_time:
        dl_str = f"{vid_dl_cur:,}"
        if not is_all_time:
            dl_str += f" ({_pct_change(vid_dl_cur, vid_dl_prev)})"
        lines.append(f"📥 <b>Video downloads:</b> {dl_str}")

    # Media sent
    media_cur = data["media_current"]
    media_prev = data["media_prev"]
    if media_cur > 0 or not is_all_time:
        media_str = f"{media_cur:,}"
        if not is_all_time:
            media_str += f" ({_pct_change(media_cur, media_prev)})"
        lines.append(f"🖼 <b>Media sent:</b> {media_str}")

    # Reactions
    reactions_cur = data["reactions_current"]
    reactions_prev = data["reactions_prev"]
    if reactions_cur > 0 or not is_all_time:
        react_str = f"{reactions_cur:,}"
        if not is_all_time:
            react_str += f" ({_pct_change(reactions_cur, reactions_prev)})"
        lines.append(f"👍 <b>Reactions:</b> {react_str}")

    # Stickers sent
    stickers_cur = data["stickers_current"]
    stickers_prev = data["stickers_prev"]
    if stickers_cur > 0 or not is_all_time:
        stickers_str = f"{stickers_cur:,}"
        if not is_all_time:
            stickers_str += f" ({_pct_change(stickers_cur, stickers_prev)})"
        lines.append(f"🎭 <b>Stickers sent:</b> {stickers_str}")

    # GIFs sent
    gifs_cur = data["gifs_current"]
    gifs_prev = data["gifs_prev"]
    if gifs_cur > 0 or not is_all_time:
        gifs_str = f"{gifs_cur:,}"
        if not is_all_time:
            gifs_str += f" ({_pct_change(gifs_cur, gifs_prev)})"
        lines.append(f"🎞 <b>GIFs sent:</b> {gifs_str}")

    # Songs sent
    songs_cur = data["songs_current"]
    songs_prev_val = data["songs_prev"]
    if songs_cur > 0 or not is_all_time:
        songs_str = f"{songs_cur:,}"
        if not is_all_time:
            songs_str += f" ({_pct_change(songs_cur, songs_prev_val)})"
        lines.append(f"🎵 <b>Songs sent:</b> {songs_str}")

    # Active users
    user_extras = []
    if new_count > 0:
        user_extras.append(f"{new_count} new")
    if inactive_count > 0:
        user_extras.append(f"{inactive_count} went inactive")
    user_note = f" ({', '.join(user_extras)})" if user_extras else ""
    lines.append(f"🧍‍♂️ <b>Active users:</b> {active_count}{user_note}")

    # Chat leaderboard
    if data.get("top_users"):
        lines.append("")
        lines.append("🏆 <b>Leaderboard:</b>")
        for i, user in enumerate(data["top_users"], 1):
            if user.get("private"):
                name = privacy.ANON_LABEL
            else:
                name = f"@{user['username']}" if user["username"] else _html(user["first_name"])
            lines.append(f" {i}. {name} — {user['cnt']:,}")
        lines.append("")

    # Most used command
    if data["top_commands"]:
        cmd = data["top_commands"][0]
        cmd_name = cmd["command_name"].split("@")[0]
        lines.append(f"🔥 <b>Most used command:</b> /{_html(cmd_name)} ({cmd['cnt']}x)")

    # Peak activity time
    peak = _peak_time_range(data["hourly"])
    _peak_h = _peak_start_hour(data["hourly"])
    _peak_icon = clock_emoji(_peak_h) if _peak_h is not None else "⏱"
    lines.append(f"{_peak_icon} <b>Peak activity time:</b> {peak} (Kyiv)")

    # Response time
    avg_rt = data.get("avg_response_seconds")
    prev_rt = data.get("prev_avg_response_seconds")
    rt_str = _format_response_time(avg_rt)
    if not is_all_time and avg_rt is not None and prev_rt is not None and prev_rt > 0:
        rt_change = round((avg_rt - prev_rt) / prev_rt * 100)
        if rt_change < -5:
            rt_str += " (↓faster)"
        elif rt_change > 5:
            rt_str += " (↑slower)"
        else:
            rt_str += " (stable)"
    lines.append(f"🕒 <b>Avg response time:</b> {rt_str}")

    # Engagement trend
    lines.append(f"💡 <b>Engagement:</b> {_build_engagement_trend(data)}")

    # Weekday activity chart
    lines.append("")
    lines.append("📊 <b>Daily Activity Pattern:</b>")
    lines.append(f"<pre>{_build_weekday_chart(data['weekday'])}</pre>")

    # AI Analysis
    lines.append(f"🧠 <b>Key takeaway:</b> {_build_ai_analysis(data)}")

    report = "\n".join(lines)
    if len(report) > MAX_MESSAGE_LENGTH:
        report = report[: MAX_MESSAGE_LENGTH - 20] + "\n...(truncated)"
    return report


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /stats [days|all] command. Available to any user in any chat."""
    if not update.message or not update.effective_chat:
        return

    chat_id = update.effective_chat.id

    args = context.args if hasattr(context, "args") else []
    days: int | None = 7

    if args:
        arg = args[0].strip().lower()
        if arg == "all":
            days = None
        else:
            try:
                days = int(arg)
                if days < 1 or days > 3650:
                    await update.message.reply_text("❌ Number of days must be between 1 and 3650.")
                    return
            except ValueError:
                await update.message.reply_text("❌ Usage: /stats, /stats 30, or /stats all")
                return

    try:
        progress_msg = await update.message.reply_text("⏳ Generating chat statistics...")
        data = await fetch_stats_data(chat_id, days)
        text = format_stats(data)
        await progress_msg.edit_text(text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Error in /stats command: {e}", exc_info=True)
        try:
            await update.message.reply_text("❌ Error generating statistics. Try again later.")
        except Exception:
            pass


async def mystats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show message statistics for the calling user in the current chat."""
    chat_id = str(update.effective_chat.id) if update.effective_chat else "unknown"
    user_id = update.effective_user.id if update.effective_user else "unknown"
    username = (
        update.effective_user.username if update.effective_user and update.effective_user.username else f"ID:{user_id}"
    )

    try:
        general_logger.info(f"mystats_command: chat_id={chat_id}, user_id={user_id}, username={username}")

        stats = await get_user_chat_stats_with_fallback(
            int(chat_id) if str(chat_id).lstrip("-").isdigit() else 0,
            int(user_id) if str(user_id).isdigit() else 0,
            username,
        )

        general_logger.info(f"mystats_command: stats={stats}")

        if not stats["total_messages"]:
            await update.message.reply_text("📊 У вас ще немає повідомлень в цьому чаті.") if update.message else None
            return

        title_name = "вас" if privacy.is_private(user_id, chat_id) else username
        message_parts = [
            f"📊 Статистика повідомлень для {title_name}",
            "",
            f"💬 Загальна кількість повідомлень: {stats['total_messages']}",
            f"📅 Повідомлень за останній тиждень: {stats['messages_last_week']}",
        ]

        chat_behavior_config = await get_config(str(chat_id), ChatBehaviorConfig)
        allowed_commands = chat_behavior_config.allowed_commands

        if stats["command_stats"]:
            message_parts.extend(["", "Використані команди:"])
            for cmd, count in stats["command_stats"]:
                if cmd in allowed_commands:
                    message_parts.append(f"- /{cmd}: {count}")

        if stats["first_message"]:
            message_parts.extend(["", f"🗓 Перше повідомлення: {stats['first_message'].strftime('%Y-%m-%d')}"])

        try:
            _chat_id_int = int(chat_id) if str(chat_id).lstrip("-").isdigit() else 0
            _user_id_int = int(user_id) if str(user_id).isdigit() else 0
            if _chat_id_int and _user_id_int:
                pool = await Database.get_pool()
                async with pool.acquire() as conn:
                    event_counts = await conn.fetchrow(
                        """
                        SELECT
                            COUNT(*) FILTER (WHERE event_type = 'url_modification') AS url_mods_count,
                            COUNT(*) FILTER (WHERE event_type = 'video_download') AS vid_dl_count,
                            COUNT(*) FILTER (WHERE event_type = 'reaction') AS reaction_count,
                            COUNT(*) FILTER (WHERE event_type = 'song_sent') AS song_count
                        FROM bot_events
                        WHERE chat_id = $1 AND user_id = $2
                          AND event_type IN ('url_modification', 'video_download', 'reaction', 'song_sent')
                    """,
                        _chat_id_int,
                        _user_id_int,
                    )
                    msg_counts = await conn.fetchrow(
                        """
                        SELECT
                            COUNT(*) FILTER (
                                WHERE raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                                   OR raw_telegram_message ? 'video_note'
                            ) AS media_count,
                            COUNT(*) FILTER (WHERE raw_telegram_message ? 'sticker') AS sticker_count,
                            COUNT(*) FILTER (WHERE raw_telegram_message ? 'animation') AS gif_count,
                            COUNT(*) FILTER (
                                WHERE is_command = false
                                  AND is_gpt_reply = false
                                  AND NOT (raw_telegram_message ? 'photo' OR raw_telegram_message ? 'video'
                                           OR raw_telegram_message ? 'video_note' OR raw_telegram_message ? 'sticker'
                                           OR raw_telegram_message ? 'animation')
                            ) AS text_msg_count
                        FROM messages
                        WHERE chat_id = $1 AND user_id = $2
                    """,
                        _chat_id_int,
                        _user_id_int,
                    )
                text_msg_count = msg_counts["text_msg_count"] if msg_counts else 0
                url_mods_count = event_counts["url_mods_count"] if event_counts else 0
                vid_dl_count = event_counts["vid_dl_count"] if event_counts else 0
                media_count = msg_counts["media_count"] if msg_counts else 0
                reaction_count = event_counts["reaction_count"] if event_counts else 0
                sticker_count = msg_counts["sticker_count"] if msg_counts else 0
                gif_count = msg_counts["gif_count"] if msg_counts else 0
                song_count = event_counts["song_count"] if event_counts else 0
                if text_msg_count:
                    message_parts.append(f"📝 Текстових повідомлень: {text_msg_count}")
                if url_mods_count:
                    message_parts.append(f"🔗 Модифікацій посилань: {url_mods_count}")
                if vid_dl_count:
                    message_parts.append(f"📥 Завантажень відео: {vid_dl_count}")
                if media_count:
                    message_parts.append(f"🖼 Медіа надіслано: {media_count}")
                if reaction_count:
                    message_parts.append(f"👍 Реакцій поставлено: {reaction_count}")
                if sticker_count:
                    message_parts.append(f"🎭 Стікерів надіслано: {sticker_count}")
                if gif_count:
                    message_parts.append(f"🎞 GIF-ів надіслано: {gif_count}")
                if song_count:
                    message_parts.append(f"🎵 Пісень надіслано: {song_count}")
        except Exception:
            pass

        await update.message.reply_text("\n".join(message_parts), parse_mode=None) if update.message else None

    except Exception as e:
        error_logger.error(f"Error in mystats command: {e}", exc_info=True)
        if update.message:
            await update.message.reply_text("❌ Виникла помилка при отриманні статистики. Спробуйте пізніше.")
