"""
Song command handler.

Supports three modes:
  1. /song artist - song           → search YouTube, download, send
  2. /song (reply to platform URL) → resolve metadata, search YouTube, download, send
     (also /song <platform URL>; platforms: Spotify, Deezer, Apple Music,
     SoundCloud, Shazam)
  3. /song (reply to YouTube URL)  → download directly (legacy behaviour)
"""

import asyncio
import logging
import os
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from modules import privacy
from modules.chat_action import chat_action as _chat_action
from modules.const import MusicPlatforms
from modules.telegram_files import max_upload_bytes, max_upload_label, upload_timeouts
from modules.utils import extract_urls

logger = logging.getLogger(__name__)

# Hard wall-clock ceilings on top of video_downloader's own internal
# per-strategy timeouts, so a stuck download always surfaces as an error
# message instead of leaving the user staring at "Downloading..." forever.
_SINGLE_STRATEGY_TIMEOUT = 210.0
_MULTI_STRATEGY_TIMEOUT = 930.0
_PLATFORM_TIMEOUT = 240.0


async def _path_exists(path: str) -> bool:
    return await asyncio.to_thread(os.path.exists, path)


async def _path_getsize(path: str) -> int:
    return await asyncio.to_thread(os.path.getsize, path)


async def _remove_file(path: str | None) -> None:
    if path and await _path_exists(path):
        try:
            await asyncio.to_thread(os.remove, path)
        except Exception:
            pass


_SPECIAL_CHARS = [
    "_",
    "*",
    "[",
    "]",
    "(",
    ")",
    "~",
    "`",
    ">",
    "#",
    "+",
    "-",
    "=",
    "|",
    "{",
    "}",
    ".",
    "!",
]


def _escape_md(text: str) -> str:
    for ch in _SPECIAL_CHARS:
        text = text.replace(ch, f"\\{ch}")
    return text


def build_shorts_caption(title: str | None, username: str | None, watch_url: str) -> str:
    """MarkdownV2 caption for a Shorts video; no "Від" line when username is None (private mode)."""
    from_line = f"👤 Від: @{_escape_md(username)}\n\n" if username else ""
    return f"🎬 {_escape_md(title or 'Shorts')}\n\n{from_line}🔗 [Посилання]({_escape_md(watch_url)})"


def is_music_platform_url(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").lower()
    if not hostname:
        return False
    return any(hostname == domain or hostname.endswith(f".{domain}") for domain in MusicPlatforms.PLATFORM_DOMAINS)


def platform_label_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "spotify" in host:
        return "Spotify"
    if "deezer" in host:
        return "Deezer"
    if "apple" in host:
        return "Apple Music"
    if "soundcloud" in host:
        return "SoundCloud"
    if "shazam" in host:
        return "Shazam"
    return "Original"


def convert_to_youtube_music_url(url: str) -> str | None:
    """Convert a YouTube URL to a YouTube Music URL."""
    youtube_pattern = r"https?://(?:www\.)?youtube\.com/watch\?v=([a-zA-Z0-9_-]+)"
    match = re.search(youtube_pattern, url)
    if match:
        return f"https://music.youtube.com/watch?v={match.group(1)}"

    short_pattern = r"https?://youtu\.be/([a-zA-Z0-9_-]+)"
    match = re.search(short_pattern, url)
    if match:
        return f"https://music.youtube.com/watch?v={match.group(1)}"

    shorts_pattern = r"https?://(?:www\.)?youtube\.com/shorts/([a-zA-Z0-9_-]+)"
    match = re.search(shorts_pattern, url)
    if match:
        return f"https://music.youtube.com/watch?v={match.group(1)}"

    music_pattern = r"https?://music\.youtube\.com/watch\?v=([a-zA-Z0-9_-]+)"
    if re.search(music_pattern, url):
        return url

    return None


def find_youtube_url(text: str) -> str | None:
    urls = extract_urls(text)
    for url in urls:
        if any(domain in url.lower() for domain in ["youtube.com", "youtu.be", "music.youtube.com"]):
            return url
    return None


def normalize_telegram_audio_metadata(title: str | None, performer: str | None) -> tuple[str, str | None]:
    """Ensure Telegram audio card doesn't duplicate performer in title."""
    normalized_title = (title or "Audio").strip() or "Audio"
    normalized_performer = performer.strip() if isinstance(performer, str) else performer
    if normalized_performer:
        pattern = rf"^\s*{re.escape(normalized_performer)}\s*[-–—:]\s*(.+)$"
        match = re.match(pattern, normalized_title, flags=re.IGNORECASE)
        if match:
            normalized_title = match.group(1).strip() or normalized_title
    return normalized_title, normalized_performer


async def _send_audio_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    filename: str,
    title: str | None,
    performer: str | None = None,
    youtube_url: str | None = None,
    platform_url: str | None = None,
    video_id: str | None = None,
) -> None:
    """Send audio as a reply, then delete the command message."""
    file_size = await _path_getsize(filename)
    if file_size > max_upload_bytes():
        if update.message:
            await update.message.reply_text(f"❌ Audio file is too large to send (>{max_upload_label()}).")
        return

    tg_title, tg_performer = normalize_telegram_audio_metadata(title, performer)
    display_title = f"{tg_performer} - {tg_title}" if tg_performer else tg_title  # for caption text
    escaped_title = _escape_md(display_title or "Audio")
    username = privacy.sender_name(
        update.effective_user,
        update.effective_chat.id if update.effective_chat else None,
    )

    caption = f"🎵 {escaped_title}"
    if username:
        caption += f"\n\n👤 Від: @{_escape_md(username)}"
    if platform_url:
        source_label = platform_label_from_url(platform_url)
        caption += f"\n\n🔗 [{_escape_md(source_label)}]({_escape_md(platform_url)})"
    if youtube_url:
        caption += f"\n\n🔗 [YouTube]({_escape_md(youtube_url)})"

    reply_markup = None
    buttons = []
    if youtube_url:
        buttons.append(InlineKeyboardButton("🔗 YouTube", url=youtube_url))
    if platform_url and platform_url != youtube_url:
        source_label = platform_label_from_url(platform_url)
        buttons.append(InlineKeyboardButton(f"🎵 {source_label}", url=platform_url))
    if buttons:
        reply_markup = InlineKeyboardMarkup([buttons])

    reply_target = update.message.reply_to_message if update.message and update.message.reply_to_message else None

    sent_msg = None
    audio_file = Path(filename)
    if reply_target:
        sent_msg = await reply_target.reply_audio(
            audio=audio_file,
            title=tg_title,
            performer=tg_performer,
            caption=caption,
            parse_mode="MarkdownV2",
            reply_markup=reply_markup,
        )
    elif update.effective_chat:
        sent_msg = await context.bot.send_audio(
            chat_id=update.effective_chat.id,
            audio=audio_file,
            title=tg_title,
            performer=tg_performer,
            caption=caption,
            parse_mode="MarkdownV2",
            reply_markup=reply_markup,
        )

    # Populate song cache if we have a file_id and video_id
    if sent_msg and sent_msg.audio and video_id:
        video_downloader = context.bot_data.get("video_downloader")
        if video_downloader and hasattr(video_downloader, "song_cache"):
            video_downloader.song_cache.set(
                video_id=video_id,
                file_id=sent_msg.audio.file_id,
                title=display_title or "Audio",
                performer=tg_performer,
                webpage_url=youtube_url or "",
            )

    if update.effective_chat:
        from modules.event_tracker import record_bot_event

        user_id = update.effective_user.id if update.effective_user else None
        await record_bot_event("song_sent", update.effective_chat.id, user_id)

    try:
        if update.message:
            await update.message.delete()
    except Exception as e:
        logger.debug(f"Could not delete command message: {e}")


def _fuzzy_match(query: str, candidate: dict) -> float:
    """Return 0–1 similarity between user query and a YouTube candidate.

    Uses both SequenceMatcher (order-sensitive) and token-set overlap
    (order-insensitive) and returns the higher of the two scores.
    """
    _NOISE = re.compile(
        r"\b(official\s*(music\s*)?video|official\s*audio|lyrics|lyric\s*video|"
        r"audio|hd|hq|4k|feat\.?|ft\.?|extended\s*mix|radio\s*edit|remaster(?:ed)?)\b",
        flags=re.IGNORECASE,
    )

    def _norm(s: str) -> str:
        s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
        s = _NOISE.sub("", s)
        return re.sub(r"[^a-z0-9 ]", " ", s.lower()).strip()

    artist = candidate.get("artist") or candidate.get("uploader") or ""
    title = candidate.get("title") or candidate.get("track") or ""
    cand_norm = _norm(f"{artist} {title}")
    q_norm = _norm(query)

    seq_ratio = SequenceMatcher(None, q_norm, cand_norm).ratio()

    q_tokens = set(q_norm.split())
    c_tokens = set(cand_norm.split())
    denom = len(q_tokens) + len(c_tokens)
    token_overlap = 2 * len(q_tokens & c_tokens) / denom if denom else 0.0

    return max(seq_ratio, token_overlap)


def _format_duration(seconds) -> str:
    try:
        mins, secs = divmod(int(seconds), 60)
        return f"{mins}:{secs:02d}"
    except (TypeError, ValueError):
        return ""


SONG_SELECT_PREFIX = "song_select"  # YouTube video id
SPOTIFY_SELECT_PREFIX = "sp_select"  # Spotify track id


async def _show_song_selection(
    update: Update,
    candidates: list,
    query_str: str = "",
    *,
    header: str | None = None,
    delete_source: bool = True,
    callback_prefix: str = SONG_SELECT_PREFIX,
) -> None:
    """Reply with one song_select button per candidate.

    ``header`` replaces the "Results for" line (plain text). ``delete_source``
    deletes the user's message after replying.
    """
    message = update.message
    if not message:
        return

    buttons = []
    for cand in candidates:
        video_id = cand.get("id") or ""
        if not video_id:
            continue
        title = cand.get("title") or cand.get("track") or "Unknown"
        artist = cand.get("artist") or cand.get("uploader") or ""
        label = f"{artist} — {title}" if artist else title
        dur = _format_duration(cand.get("duration"))
        if dur:
            label += f" ({dur})"
        if len(label) > 60:
            label = label[:57] + "…"
        buttons.append([InlineKeyboardButton(label, callback_data=f"{callback_prefix}:{video_id}")])

    if not buttons:
        await message.reply_text("❌ No results found.")
        return

    if header is not None:
        text = f"{_escape_md(header)}\nSelect a track:"
    else:
        text = f"🔎 Results for: *{_escape_md(query_str)}*\nSelect a track:"
    await message.reply_text(text, parse_mode="MarkdownV2", reply_markup=InlineKeyboardMarkup(buttons))
    if not delete_source:
        return
    try:
        await message.delete()
    except Exception:
        pass


# Tracks offered as buttons for a playlist link.
PLAYLIST_PICKER_LIMIT = 10
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def youtube_playlist_url(url: str) -> str | None:
    """The URL itself if it is a YouTube/YouTube Music playlist or album with no track picked."""
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() not in _YOUTUBE_HOSTS:
        return None
    query = parse_qs(parsed.query)
    if query.get("v"):
        return None
    if query.get("list") or parsed.path.startswith("/browse/"):
        return url
    return None


async def show_playlist_picker(
    update: Update, tracks: list, *, delete_source: bool, callback_prefix: str = SONG_SELECT_PREFIX
) -> None:
    """Reply with one button per playlist track."""
    header = f"🎶 Playlist: first {len(tracks)} tracks" if len(tracks) >= PLAYLIST_PICKER_LIMIT else "🎶 Playlist"
    await _show_song_selection(
        update, tracks, header=header, delete_source=delete_source, callback_prefix=callback_prefix
    )


async def _send_audio_from_callback(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    filename: str,
    title: str | None,
    performer: str | None,
    youtube_url: str | None,
    video_id: str | None,
) -> None:
    """Send downloaded audio in response to a song-selection inline button press."""
    file_size = await _path_getsize(filename)
    if file_size > max_upload_bytes():
        await query.edit_message_text(f"❌ Audio file is too large to send (>{max_upload_label()}).")
        return

    tg_title, tg_performer = normalize_telegram_audio_metadata(title, performer)
    display_title = f"{tg_performer} - {tg_title}" if tg_performer else tg_title
    escaped_title = _escape_md(display_title or "Audio")

    query_chat = query.message.chat if query.message else None
    username = privacy.sender_name(query.from_user, query_chat.id if query_chat else None)

    caption = f"🎵 {escaped_title}"
    if username:
        caption += f"\n\n👤 Від: @{_escape_md(username)}"
    if youtube_url:
        caption += f"\n\n🔗 [YouTube]({_escape_md(youtube_url)})"

    buttons = []
    if youtube_url:
        buttons.append(InlineKeyboardButton("🔗 YouTube", url=youtube_url))
    reply_markup = InlineKeyboardMarkup([buttons]) if buttons else None

    chat_id = query_chat.id if query_chat else None
    if not chat_id:
        return

    try:
        await query.delete_message()
    except Exception:
        pass

    sent_msg = None
    audio_file = Path(filename)
    sent_msg = await context.bot.send_audio(
        chat_id=chat_id,
        audio=audio_file,
        title=tg_title,
        performer=tg_performer,
        caption=caption,
        parse_mode="MarkdownV2",
        reply_markup=reply_markup,
    )

    if sent_msg and sent_msg.audio and video_id:
        vd = context.bot_data.get("video_downloader")
        if vd and hasattr(vd, "song_cache"):
            vd.song_cache.set(
                video_id=video_id,
                file_id=sent_msg.audio.file_id,
                title=display_title or "Audio",
                performer=tg_performer,
                webpage_url=youtube_url or "",
            )

    if chat_id:
        from modules.event_tracker import record_bot_event

        user_id = query.from_user.id if query.from_user else None
        await record_bot_event("song_sent", chat_id, user_id)


async def _download_selected_track(query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, source: str) -> None:
    """Download the track behind a picker button and send it in place of the picker."""
    video_downloader = context.bot_data.get("video_downloader")
    if not video_downloader:
        await query.edit_message_text("❌ Audio download service unavailable.")
        return

    await query.edit_message_text("⏳ Downloading…")

    filename = None
    try:
        if "spotify.com" in source:
            filename, title, performer, youtube_url, vid_id, _ = await asyncio.wait_for(
                video_downloader.download_music_platform_url(source),
                timeout=_PLATFORM_TIMEOUT,
            )
        else:
            filename, title, performer, youtube_url, vid_id = await asyncio.wait_for(
                video_downloader.download_youtube_music(source),
                timeout=_MULTI_STRATEGY_TIMEOUT,
            )
        if not filename or not await _path_exists(filename):
            await query.edit_message_text("❌ Failed to download track.")
            return
        await _send_audio_from_callback(query, context, filename, title, performer, youtube_url, vid_id)
    except TimeoutError:
        logger.error(f"song selection callback timed out for: {source}")
        try:
            await query.edit_message_text("❌ Download timed out. Please try again.")
        except Exception:
            pass
    except Exception as e:
        logger.error(f"song selection callback error: {e}", exc_info=True)
        try:
            await query.edit_message_text(f"❌ Error: {str(e)[:100]}")
        except Exception:
            pass
    finally:
        await _remove_file(filename)


async def handle_song_selection_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle a song_select:<video_id> or sp_select:<spotify_track_id> button press."""
    query = update.callback_query
    if not query or not query.data:
        return
    prefix, _, track_id = query.data.partition(":")
    if prefix == SPOTIFY_SELECT_PREFIX:
        source = f"https://open.spotify.com/track/{track_id}"
    else:
        source = f"https://music.youtube.com/watch?v={track_id}"
    await _download_selected_track(query, context, source)


async def _resolve_and_download(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    video_downloader,
) -> tuple[dict | None, str | None]:
    """Search and download only — no audio upload.

    Returns (send_kwargs, filename) when ready to send, or (None, None) when
    the user-facing outcome has already been handled (error message, selection
    menu, usage hint).  Callers own file cleanup for the success path.
    """
    if not update.message:
        return None, None

    # ── Mode A: /song artist - song ──────────────────────────────────────────
    if context.args:
        query_str = " ".join(context.args)

        # A bare YouTube link passed as args (not a reply) — download directly
        # instead of treating the URL text as a search query.
        direct_youtube_url = find_youtube_url(query_str)
        if direct_youtube_url:
            return await _download_direct_youtube_url(update, video_downloader, direct_youtube_url)

        # Same for a streaming platform link (Spotify, Shazam, …) passed as args.
        direct_platform_url = next((u for u in extract_urls(query_str) if is_music_platform_url(u)), None)
        if direct_platform_url:
            return await _download_platform_url(update, video_downloader, direct_platform_url)

        candidates = await video_downloader.fast_youtube_search(query_str, limit=5)

        if not candidates:
            await update.message.reply_text("❌ No results found.")
            return None, None

        best_cand = max(candidates, key=lambda c: _fuzzy_match(query_str, c))
        if _fuzzy_match(query_str, best_cand) < 0.95:
            await _show_song_selection(update, candidates, query_str)
            return None, None

        # High-confidence match — download immediately
        processing_msg = await update.message.reply_text(f"🔎 Searching for: {query_str}…")
        filename = None
        try:
            filename, title, performer, youtube_url, video_id = await asyncio.wait_for(
                video_downloader._download_youtube_by_url(best_cand.get("webpage_url") or ""),
                timeout=_SINGLE_STRATEGY_TIMEOUT,
            )
            if not filename or not await _path_exists(filename):
                await processing_msg.edit_text("❌ Track not found.")
                return None, None
            try:
                await processing_msg.delete()
            except Exception:
                pass
            return (
                dict(
                    filename=filename,
                    title=title,
                    performer=performer,
                    youtube_url=youtube_url,
                    video_id=video_id,
                ),
                filename,
            )
        except TimeoutError:
            logger.error(f"song_command search download timed out for: {query_str}")
            try:
                await processing_msg.edit_text("❌ Download timed out. Please try again.")
            except Exception:
                pass
            return None, None
        except Exception as e:
            logger.error(f"song_command search error: {e}", exc_info=True)
            try:
                await processing_msg.edit_text(f"❌ Error: {str(e)[:100]}")
            except Exception:
                pass
            await _remove_file(filename)
            return None, None

    # ── Modes B & C: reply to a message ──────────────────────────────────────
    reply_message = update.message.reply_to_message
    if not reply_message:
        await update.message.reply_text(
            "Usage:\n"
            "• `/song Artist \\- Song Name` — search for a track\n"
            "• Reply to a Spotify/Deezer/Apple Music/SoundCloud/Shazam link with `/song`\n"
            "• Reply to a YouTube link with `/song`",
            parse_mode="MarkdownV2",
        )
        return None, None

    reply_text = reply_message.text or reply_message.caption or ""
    urls = extract_urls(reply_text)

    # Mode B: streaming platform URL
    platform_url = next((u for u in urls if is_music_platform_url(u)), None)
    if not platform_url:
        for candidate_url in urls:
            try:
                normalized_url = await video_downloader.normalize_music_platform_url(candidate_url)
            except Exception as e:
                logger.debug(f"Could not normalize music URL '{candidate_url}': {e}")
                continue
            if is_music_platform_url(normalized_url):
                platform_url = normalized_url
                break

    if platform_url:
        return await _download_platform_url(update, video_downloader, platform_url)

    # Mode C: YouTube URL (existing behaviour)
    youtube_url = find_youtube_url(reply_text)
    if not youtube_url:
        await update.message.reply_text("❌ No supported link found in the replied message.")
        return None, None

    return await _download_direct_youtube_url(update, video_downloader, youtube_url)


async def _download_platform_url(
    update: Update,
    video_downloader,
    platform_url: str,
) -> tuple[dict | None, str | None]:
    """Resolve a streaming platform URL to a track and download it (Mode B)."""
    message = update.message
    if not message:
        return None, None
    tracks = await video_downloader.list_spotify_playlist(platform_url, limit=PLAYLIST_PICKER_LIMIT)
    if len(tracks) >= 2:
        await show_playlist_picker(update, tracks, delete_source=True, callback_prefix=SPOTIFY_SELECT_PREFIX)
        return None, None
    processing_msg = await message.reply_text("⏳ Resolving track…")
    filename = None
    try:
        filename, title, performer, youtube_url, video_id, error_reason = await asyncio.wait_for(
            video_downloader.download_music_platform_url(platform_url),
            timeout=_PLATFORM_TIMEOUT,
        )
        if not filename or not await _path_exists(filename):
            msg = f"❌ {error_reason}" if error_reason else "❌ Failed to download track."
            await processing_msg.edit_text(msg)
            return None, None
        try:
            await processing_msg.delete()
        except Exception:
            pass
        return (
            dict(
                filename=filename,
                title=title,
                performer=performer,
                youtube_url=youtube_url,
                platform_url=platform_url,
                video_id=video_id,
            ),
            filename,
        )
    except TimeoutError:
        logger.error(f"song_command platform download timed out for: {platform_url}")
        try:
            await processing_msg.edit_text("❌ Download timed out. Please try again.")
        except Exception:
            pass
        return None, None
    except Exception as e:
        logger.error(f"song_command platform error: {e}", exc_info=True)
        try:
            await processing_msg.edit_text(f"❌ Error: {str(e)[:100]}")
        except Exception:
            pass
        await _remove_file(filename)
        return None, None


async def _download_direct_youtube_url(
    update: Update,
    video_downloader,
    youtube_url: str,
) -> tuple[dict | None, str | None]:
    """Download audio directly from a known YouTube URL (Modes A-direct & C)."""
    message = update.message
    if not message:
        return None, None
    music_url = None
    playlist_url = youtube_playlist_url(youtube_url)
    if playlist_url:
        tracks = await video_downloader.list_youtube_music_playlist(playlist_url, limit=PLAYLIST_PICKER_LIMIT)
        if len(tracks) >= 2:
            await show_playlist_picker(update, tracks, delete_source=True)
            return None, None
        if not tracks:
            await message.reply_text("❌ Could not read the playlist.")
            return None, None
        music_url = f"https://music.youtube.com/watch?v={tracks[0]['id']}"
    music_url = music_url or convert_to_youtube_music_url(youtube_url)
    if not music_url:
        await message.reply_text("❌ Could not convert the link to a YouTube Music URL.")
        return None, None

    processing_msg = await message.reply_text("⏳ Downloading audio…")
    filename = None
    try:
        filename, title, performer, resolved_youtube_url, video_id = await asyncio.wait_for(
            video_downloader.download_youtube_music(music_url),
            timeout=_MULTI_STRATEGY_TIMEOUT,
        )
        if not filename or not await _path_exists(filename):
            await processing_msg.edit_text("❌ Failed to download audio.")
            return None, None
        try:
            await processing_msg.delete()
        except Exception:
            pass
        return (
            dict(
                filename=filename,
                title=title,
                performer=performer,
                youtube_url=resolved_youtube_url or music_url,
                video_id=video_id,
            ),
            filename,
        )
    except TimeoutError:
        logger.error(f"song_command youtube download timed out for: {music_url}")
        try:
            await processing_msg.edit_text("❌ Download timed out. Please try again.")
        except Exception:
            pass
        return None, None
    except Exception as e:
        logger.error(f"song_command youtube error: {e}", exc_info=True)
        try:
            await processing_msg.edit_text(f"❌ Error: {str(e)[:100]}")
        except Exception:
            pass
        await _remove_file(filename)
        return None, None


async def song_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /song command (3 modes)."""
    if not update.message:
        return

    video_downloader = context.bot_data.get("video_downloader")
    if not video_downloader:
        logger.error("Video downloader not available in bot_data")
        await update.message.reply_text("❌ Audio download service is not available.")
        return

    cleanup_path = None
    try:
        async with _chat_action(update, context, ChatAction.UPLOAD_VOICE):
            send_kwargs, cleanup_path = await _resolve_and_download(update, context, video_downloader)
            if send_kwargs is not None:
                await _send_audio_reply(update, context, **send_kwargs)
    finally:
        await _remove_file(cleanup_path)


def find_youtube_shorts_url(text: str) -> str | None:
    urls = extract_urls(text)
    for url in urls:
        if "youtube.com/shorts" in url.lower() or "youtu.be/shorts" in url.lower():
            return url
    return None


def convert_shorts_to_regular(url: str) -> str | None:
    shorts_pattern = r"https?://(?:www\.)?youtube\.com/shorts/([a-zA-Z0-9_-]+)"
    match = re.search(shorts_pattern, url)
    if match:
        return f"https://www.youtube.com/watch?v={match.group(1)}"

    short_be_pattern = r"https?://youtu\.be/shorts/([a-zA-Z0-9_-]+)"
    match = re.search(short_be_pattern, url)
    if match:
        return f"https://www.youtube.com/watch?v={match.group(1)}"

    return None


async def short_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /short command — download YouTube Shorts as video."""
    if not update.message:
        return

    reply_message = update.message.reply_to_message
    if not reply_message:
        await update.message.reply_text("Please use /short as a reply to a message containing a YouTube Shorts link.")
        return

    reply_text = reply_message.text or reply_message.caption or ""

    shorts_url = find_youtube_shorts_url(reply_text)
    if not shorts_url:
        await update.message.reply_text("No YouTube Shorts link found in the replied message.")
        return

    watch_url = convert_shorts_to_regular(shorts_url)
    if not watch_url:
        await update.message.reply_text("Could not convert the Shorts link to a watchable format.")
        return

    video_downloader = context.bot_data.get("video_downloader")
    if not video_downloader:
        logger.error("Video downloader not available in bot_data")
        await update.message.reply_text("Video download service is not available.")
        return

    username = privacy.sender_name(
        update.effective_user,
        update.effective_chat.id if update.effective_chat else None,
    )
    cached = video_downloader.video_cache.get(watch_url)
    if cached and cached.get("media_kind") == "video":
        try:
            caption = build_shorts_caption(cached.get("title"), username, watch_url)
            await reply_message.reply_video(video=cached["file_id"], caption=caption, parse_mode="MarkdownV2")
            try:
                await update.message.delete()
            except Exception as error:
                logger.debug("Could not delete command message: %s", error)
            return
        except BadRequest:
            video_downloader.video_cache.evict(watch_url)

    processing_msg = await update.message.reply_text("Downloading Shorts...")

    filename = None
    try:
        filename, title = await video_downloader.download_video(watch_url)

        if not filename or not await _path_exists(filename):
            await processing_msg.edit_text("Failed to download Shorts.")
            return

        file_size = await _path_getsize(filename)
        if file_size > max_upload_bytes():
            await processing_msg.edit_text(f"Video file is too large to send (>{max_upload_label()}).")
            try:
                await asyncio.to_thread(os.remove, filename)
            except Exception:
                pass
            return

        try:
            await processing_msg.delete()
        except Exception:
            pass

        caption = build_shorts_caption(title, username, watch_url)

        timeouts = upload_timeouts(file_size)
        video_file = Path(filename)
        sent = await reply_message.reply_video(
            video=video_file,
            caption=caption,
            parse_mode="MarkdownV2",
            write_timeout=timeouts["write_timeout"],
            read_timeout=timeouts["read_timeout"],
            connect_timeout=timeouts["connect_timeout"],
        )
        if sent.video:
            video_downloader.video_cache.set(watch_url, sent.video.file_id, title, "video")

        try:
            await update.message.delete()
        except Exception as e:
            logger.debug(f"Could not delete command message: {e}")

        logger.info(f"Successfully sent Shorts: {title}")

    except Exception as e:
        logger.error(f"Error in short command: {e}", exc_info=True)
        try:
            await processing_msg.edit_text(f"Error downloading Shorts: {str(e)[:100]}")
        except Exception:
            pass

    finally:
        if filename and await _path_exists(filename):
            try:
                await asyncio.to_thread(os.remove, filename)
            except Exception as e:
                logger.warning(f"Could not remove temporary file {filename}: {e}")
