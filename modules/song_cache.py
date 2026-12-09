"""Persistent YouTube video_id to Telegram audio file_id cache."""

import asyncio
import logging
import os
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import orjson

logger = logging.getLogger(__name__)

_CAP = 1000


class SongCache:
    """Persistent mapping of YouTube video_id → Telegram audio file_id."""

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._data: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dirty = False
        self._flush_task: asyncio.Task[None] | None = None
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            logger.info(f"SongCache: no existing cache at {self._path}")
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
            logger.info(f"SongCache: loaded {len(self._data)} entries")
        except Exception as e:
            logger.warning(f"SongCache: load failed ({e}), starting empty")
            self._data = OrderedDict()

    def get(self, video_id: str) -> dict[str, Any] | None:
        entry = self._data.get(video_id)
        if entry is not None:
            self._data.move_to_end(video_id)
        return entry

    def set(
        self,
        video_id: str,
        file_id: str,
        title: str,
        performer: str | None,
        webpage_url: str,
        duration: int | None = None,
    ) -> None:
        self._data[video_id] = {
            "file_id": file_id,
            "title": title,
            "performer": performer,
            "webpage_url": webpage_url,
            "duration": duration,
            "stored_at": datetime.now(UTC).isoformat(),
        }
        self._data.move_to_end(video_id)
        while len(self._data) > _CAP and self._data:
            self._data.popitem(last=False)
        self._schedule_save()

    def evict(self, video_id: str) -> None:
        if video_id in self._data:
            del self._data[video_id]
            self._schedule_save()
            logger.info(f"SongCache: evicted stale entry {video_id}")

    def _serialize(self) -> bytes | None:
        try:
            return orjson.dumps(self._data, option=orjson.OPT_INDENT_2)
        except Exception as e:
            logger.error(f"SongCache: save failed: {e}")
            return None

    def _write_bytes_sync(self, payload: bytes) -> None:
        tmp = f"{self._path}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(payload)
            os.replace(tmp, self._path)
        except Exception as e:
            logger.error(f"SongCache: save failed: {e}")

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
