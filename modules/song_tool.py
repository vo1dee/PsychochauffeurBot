"""send_song tool exposed to the GPT chat flow: find a track on YouTube and send it as audio."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from modules.chat_action import chat_action
from modules.logger import error_logger, general_logger
from modules.telegram_files import max_upload_bytes

SEND_SONG_TOOL_NAME = "send_song"
# Skip long mixes/compilations; a single track is rarely longer than this.
MAX_SONG_DURATION_S = 15 * 60
SEND_SONG_TIMEOUT_S = 90
SEND_SONG_MAX_PER_REQUEST = 1

SEND_SONG_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SEND_SONG_TOOL_NAME,
        "description": (
            "Find a song on YouTube and send it to the chat as an audio file. Call this when "
            "the user asks you to send, play, share or recommend a song or some music to listen "
            "to. Pick a concrete, real, well-known track that fits the request and pass it as "
            "'Artist - Title'. Returns whether the audio was sent and what was sent."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The track to send, as 'Artist - Title', e.g. 'Queen - Don't Stop Me Now'.",
                },
            },
            "required": ["query"],
        },
    },
}

SEND_SONG_TOOL_RULES = (
    "Song rules: when the user asks you to send, play or suggest a song or music, choose one "
    "real, existing track that fits the mood/request and call the send_song tool with "
    "'Artist - Title' — don't just name songs in text. Send one track per request. After it "
    "is sent, reply with a short comment (one or two sentences) in the user's language; "
    "don't paste links. If the tool returns an error, say you couldn't send it and name the "
    "song instead."
)


def _pick_candidate(downloader: Any, candidates: list, query: str) -> dict | None:
    usable = [
        c
        for c in candidates
        if c.get("webpage_url") and not (c.get("duration") and c["duration"] > MAX_SONG_DURATION_S)
    ]
    if not usable:
        return None
    best = downloader._pick_best_youtube_candidate(usable, query, None, None)
    return best or usable[0]


async def send_song(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> dict[str, Any]:
    """Search ``query`` on YouTube, send the track as audio replying to the user, and report back."""
    query = (query or "").strip()
    if not query:
        return {"error": "No song provided."}
    message = update.message
    downloader = (context.bot_data or {}).get("video_downloader") if context else None
    if not message or not downloader:
        return {"error": "Sending audio is unavailable right now."}

    general_logger.info(f"send_song tool: {query!r}")
    async with chat_action(update, context, ChatAction.UPLOAD_VOICE):
        candidates = await downloader.fast_youtube_search(query, limit=5)
        best = _pick_candidate(downloader, candidates, query)

        # Already sent before: reuse Telegram's file_id instead of downloading again.
        video_id = (best or {}).get("id")
        cached = downloader.song_cache.get(video_id) if video_id else None
        if cached:
            try:
                await message.reply_audio(
                    audio=cached["file_id"], title=cached.get("title"), performer=cached.get("performer")
                )
                return {"sent": True, "title": cached.get("title"), "performer": cached.get("performer")}
            except Exception as e:
                error_logger.warning(f"send_song: cached file_id failed for {video_id}: {e}")
                downloader.song_cache.evict(video_id)

        target = best["webpage_url"] if best else f"ytsearch1:{query}"
        filename = None
        try:
            filename, title, performer, webpage_url, video_id = await downloader._download_youtube_by_url(target)
            if not filename or not await asyncio.to_thread(os.path.exists, filename):
                return {"error": "Couldn't download that song."}
            if await asyncio.to_thread(os.path.getsize, filename) > max_upload_bytes():
                return {"error": "That track is too large to send."}

            tg_title, tg_performer = downloader._normalize_telegram_audio_metadata(title, performer)
            sent = await message.reply_audio(audio=Path(filename), title=tg_title, performer=tg_performer)
            audio = getattr(sent, "audio", None)
            if video_id and audio and getattr(audio, "file_id", None):
                downloader.song_cache.set(
                    video_id,
                    audio.file_id,
                    tg_title,
                    tg_performer,
                    webpage_url or "",
                    getattr(audio, "duration", None),
                )
            return {"sent": True, "title": tg_title, "performer": tg_performer}
        finally:
            if filename and await asyncio.to_thread(os.path.exists, filename):
                try:
                    await asyncio.to_thread(os.remove, filename)
                except OSError:
                    pass


def make_send_song_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    max_songs: int = SEND_SONG_MAX_PER_REQUEST,
) -> Callable[[dict[str, Any]], Awaitable[str]]:
    """Return a send_song tool handler for one user request, limited to ``max_songs`` sends."""
    remaining = max_songs

    async def handle(tool_call: dict[str, Any]) -> str:
        nonlocal remaining
        try:
            args = json.loads(tool_call.get("function", {}).get("arguments") or "{}")
        except (TypeError, ValueError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        if remaining <= 0:
            result: dict[str, Any] = {"error": "A song was already sent for this request."}
        else:
            remaining -= 1
            try:
                result = await asyncio.wait_for(
                    send_song(update, context, str(args.get("query", ""))), timeout=SEND_SONG_TIMEOUT_S
                )
            except TimeoutError:
                result = {"error": "Finding the song took too long."}
            except Exception as e:
                error_logger.error(f"send_song tool failed: {e}", exc_info=True)
                result = {"error": "Couldn't send that song."}
        return json.dumps(result, ensure_ascii=False)

    return handle
