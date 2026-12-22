"""Persistent URL to Telegram media file_id cache."""

import asyncio
import logging
import os
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict
from urllib.parse import parse_qs, urlparse

import orjson

logger = logging.getLogger(__name__)

_CAP = 1000
MediaKind = Literal["video", "photo", "animation"]
_VALID_MEDIA_KINDS = ("video", "photo", "animation")
_HOST_ALIASES = {
    "twitter.com": "x.com",
    "fxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "d.fixupx.com": "x.com",
    "vxtwitter.com": "x.com",
    "fixvx.com": "x.com",
    "toinstagram.com": "instagram.com",
}


class VideoCacheEntry(TypedDict):
    file_id: str
    title: str | None
    media_kind: MediaKind
    stored_at: str


def normalize_url(url: str) -> str:
    """Return the stable cache key for a downloaded media URL."""
    raw = url.strip().strip("\\")
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        host = _HOST_ALIASES.get(host, host)
        path = parsed.path.rstrip("/")

        if host in {"youtube.com", "m.youtube.com"} and path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]
            if video_id:
                return f"https://youtube.com/watch?v={video_id}"
            return f"https://youtube.com/watch?{parsed.query}"
        if host == "youtube.com" and path.startswith("/shorts/"):
            video_id = path.split("/", 3)[2]
            if video_id:
                return f"https://youtube.com/watch?v={video_id}"
        if host == "youtu.be":
            parts = [part for part in path.split("/") if part]
            video_id = parts[1] if len(parts) > 1 and parts[0] == "shorts" else (parts[0] if parts else "")
            if video_id:
                return f"https://youtube.com/watch?v={video_id}"
        return f"https://{host}{path}" if host else raw
    except Exception:
        return raw


class VideoCache:
    """Fail-safe persistent mapping of normalized URL to Telegram media."""

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._data: OrderedDict[str, VideoCacheEntry] = OrderedDict()
        self._dirty = False
        self._flush_task: asyncio.Task[None] | None = None
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = orjson.loads(self._path.read_bytes())
            if isinstance(data, dict):
                ordered = sorted(
                    data.items(),
                    key=lambda item: (
                        item[1].get("stored_at", "")
                        if isinstance(item[1], dict) and isinstance(item[1].get("stored_at"), str)
                        else ""
                    ),
                )
                self._data = OrderedDict(ordered)
                while len(self._data) > _CAP and self._data:
                    self._data.popitem(last=False)
            else:
                self._data = OrderedDict()
        except Exception as error:
            logger.warning("VideoCache: load failed (%s), starting empty", error)
            self._data = OrderedDict()

    def _serialize(self) -> bytes | None:
        try:
            return orjson.dumps(self._data, option=orjson.OPT_INDENT_2)
        except Exception as error:
            logger.warning("VideoCache: save failed: %s", error)
            return None

    def _write_bytes_sync(self, payload: bytes) -> None:
        tmp = f"{self._path}.tmp"
        try:
            with open(tmp, "wb") as file:
                file.write(payload)
            os.replace(tmp, self._path)
        except Exception as error:
            logger.warning("VideoCache: save failed: %s", error)

    def _save_sync(self) -> None:
        payload = self._serialize()
        if payload is not None:
            self._write_bytes_sync(payload)

    def _schedule_save(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._dirty = False
            self._save_sync()
            return

        self._dirty = True
        if self._flush_task is None or self._flush_task.done() or self._flush_task.get_loop() is not loop:
            self._flush_task = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        current = asyncio.current_task()
        try:
            while self._dirty:
                self._dirty = False
                payload = self._serialize()
                if payload is not None:
                    await asyncio.to_thread(self._write_bytes_sync, payload)
        finally:
            if self._flush_task is current:
                self._flush_task = None

    async def flush(self) -> None:
        """Wait for any pending background persistence to finish."""
        loop = asyncio.get_running_loop()
        while True:
            task = self._flush_task
            if task is not None and not task.done() and task.get_loop() is loop:
                await task
            if not self._dirty:
                break
            self._schedule_save()

    def get(self, url: str) -> VideoCacheEntry | None:
        try:
            key = normalize_url(url)
            entry = self._data.get(key)
            if not isinstance(entry, dict):
                return None
            if (
                not isinstance(entry.get("file_id"), str)
                or not entry["file_id"]
                or entry.get("media_kind") not in _VALID_MEDIA_KINDS
                or not isinstance(entry.get("stored_at"), str)
                or (entry.get("title") is not None and not isinstance(entry["title"], str))
            ):
                return None
            self._data.move_to_end(key)
            return entry
        except Exception as error:
            logger.warning("VideoCache: get failed: %s", error)
            return None

    def set(self, url: str, file_id: str, title: str | None, media_kind: MediaKind) -> None:
        if not isinstance(file_id, str) or not file_id or media_kind not in _VALID_MEDIA_KINDS:
            return
        try:
            key = normalize_url(url)
            self._data[key] = {
                "file_id": file_id,
                "title": title,
                "media_kind": media_kind,
                "stored_at": datetime.now(UTC).isoformat(),
            }
            self._data.move_to_end(key)
            while len(self._data) > _CAP and self._data:
                self._data.popitem(last=False)
            self._schedule_save()
        except Exception as error:
            logger.warning("VideoCache: set failed: %s", error)

    def evict(self, url: str) -> None:
        try:
            key = normalize_url(url)
            if key in self._data:
                del self._data[key]
                self._schedule_save()
        except Exception as error:
            logger.warning("VideoCache: evict failed: %s", error)
