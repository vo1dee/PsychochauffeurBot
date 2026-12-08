"""Unit tests for O(1) LRU caches, coalesced async persistence, and CSV header caching."""

import asyncio
import builtins
import json
import threading
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

import pytest

from modules import file_manager
from modules.song_cache import SongCache
from modules.video_cache import VideoCache


def test_video_cache_lru_eviction_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("modules.video_cache._CAP", 3)
    path = tmp_path / "video.json"
    cache = VideoCache(str(path))
    assert isinstance(cache._data, OrderedDict)

    cache.set("https://example.com/1", "f1", "t1", "video")
    cache.set("https://example.com/2", "f2", "t2", "video")
    cache.set("https://example.com/3", "f3", "t3", "video")

    # Touch /1 via get() -> order becomes /2, /3, /1
    assert cache.get("https://example.com/1") is not None

    # Insert /4 -> evicts LRU (/2)
    cache.set("https://example.com/4", "f4", "t4", "photo")
    assert cache.get("https://example.com/2") is None
    assert cache.get("https://example.com/1") is not None
    assert cache.get("https://example.com/3") is not None
    assert cache.get("https://example.com/4") is not None

    # Current LRU order after gets above: /1, /3, /4.
    # Refresh /1 via set() -> order becomes /3, /4, /1
    cache.set("https://example.com/1", "f1-updated", "t1-new", "video")
    cache.set("https://example.com/5", "f5", "t5", "video")
    assert cache.get("https://example.com/3") is None
    entry = cache.get("https://example.com/1")
    assert entry is not None
    assert entry["file_id"] == "f1-updated"
    assert len(cache._data) == 3


def test_video_cache_legacy_load_sorts_oldest_first_and_trims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("modules.video_cache._CAP", 2)
    path = tmp_path / "legacy-video.json"
    legacy = {
        "https://example.com/newest": {
            "file_id": "f-new",
            "title": "new",
            "media_kind": "video",
            "stored_at": "2026-03-01T00:00:00+00:00",
        },
        "https://example.com/oldest": {
            "file_id": "f-old",
            "title": "old",
            "media_kind": "video",
            "stored_at": "2026-01-01T00:00:00+00:00",
        },
        "https://example.com/middle": {
            "file_id": "f-mid",
            "title": "mid",
            "media_kind": "video",
            "stored_at": "2026-02-01T00:00:00+00:00",
        },
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    cache = VideoCache(str(path))
    assert list(cache._data.keys()) == [
        "https://example.com/middle",
        "https://example.com/newest",
    ]
    assert cache.get("https://example.com/oldest") is None


def test_song_cache_lru_eviction_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("modules.song_cache._CAP", 3)
    path = tmp_path / "song.json"
    cache = SongCache(str(path))
    assert isinstance(cache._data, OrderedDict)

    cache.set("v1", "a1", "Song 1", "Artist", "https://youtu.be/v1", 100)
    cache.set("v2", "a2", "Song 2", "Artist", "https://youtu.be/v2", 100)
    cache.set("v3", "a3", "Song 3", "Artist", "https://youtu.be/v3", 100)

    # Touch v1 -> LRU order becomes v2, v3, v1
    assert cache.get("v1") is not None

    # Insert v4 -> evicts v2
    cache.set("v4", "a4", "Song 4", "Artist", "https://youtu.be/v4", 100)
    assert cache.get("v2") is None
    assert cache.get("v1") is not None

    # Current LRU order: v3, v4, v1. Refresh v3 via set() -> v4 becomes LRU
    cache.set("v3", "a3-new", "Song 3 Updated", "Artist", "https://youtu.be/v3", 120)
    cache.set("v5", "a5", "Song 5", "Artist", "https://youtu.be/v5", 100)
    assert cache.get("v4") is None
    entry = cache.get("v3")
    assert entry is not None
    assert entry["file_id"] == "a3-new"
    assert len(cache._data) == 3


def test_song_cache_legacy_load_sorts_oldest_first_and_trims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("modules.song_cache._CAP", 2)
    path = tmp_path / "legacy-song.json"
    legacy = {
        "new": {"file_id": "fn", "title": "N", "stored_at": "2026-03-01T00:00:00+00:00"},
        "old": {"file_id": "fo", "title": "O", "stored_at": "2026-01-01T00:00:00+00:00"},
        "mid": {"file_id": "fm", "title": "M", "stored_at": "2026-02-01T00:00:00+00:00"},
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    cache = SongCache(str(path))
    assert list(cache._data.keys()) == ["mid", "new"]
    assert cache.get("old") is None


@pytest.mark.asyncio
async def test_video_cache_async_coalesced_burst_writes(tmp_path: Path) -> None:
    path = tmp_path / "burst-video.json"
    cache = VideoCache(str(path))

    write_count = 0
    original_write = cache._write_bytes_sync

    def counting_write(payload: bytes) -> None:
        nonlocal write_count
        write_count += 1
        original_write(payload)

    with patch.object(cache, "_write_bytes_sync", side_effect=counting_write):
        for i in range(50):
            cache.set(f"https://example.com/video/{i}", f"file-{i}", f"Title {i}", "video")
        await cache.flush()

    assert write_count == 1
    reloaded = VideoCache(str(path))
    assert len(reloaded._data) == 50
    for i in range(50):
        entry = reloaded.get(f"https://example.com/video/{i}")
        assert entry is not None
        assert entry["file_id"] == f"file-{i}"

    # No-op flush when clean
    await cache.flush()
    assert write_count == 1


@pytest.mark.asyncio
async def test_song_cache_async_coalesced_burst_writes(tmp_path: Path) -> None:
    path = tmp_path / "burst-song.json"
    cache = SongCache(str(path))

    write_count = 0
    original_write = cache._write_bytes_sync

    def counting_write(payload: bytes) -> None:
        nonlocal write_count
        write_count += 1
        original_write(payload)

    with patch.object(cache, "_write_bytes_sync", side_effect=counting_write):
        for i in range(50):
            cache.set(f"vid-{i}", f"audio-{i}", f"Song {i}", "Artist", f"https://youtu.be/vid-{i}", 180)
        await cache.flush()

    assert write_count == 1
    reloaded = SongCache(str(path))
    assert len(reloaded._data) == 50
    for i in range(50):
        entry = reloaded.get(f"vid-{i}")
        assert entry is not None
        assert entry["file_id"] == f"audio-{i}"


@pytest.mark.asyncio
async def test_video_cache_async_write_is_non_blocking_and_re_flushes_dirty(tmp_path: Path) -> None:
    path = tmp_path / "inflight-video.json"
    cache = VideoCache(str(path))

    write_started = threading.Event()
    allow_finish = threading.Event()
    write_calls = 0
    original_write = cache._write_bytes_sync

    def gated_write(payload: bytes) -> None:
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            write_started.set()
            allow_finish.wait(timeout=5.0)
        original_write(payload)

    with patch.object(cache, "_write_bytes_sync", side_effect=gated_write):
        # Batch 1 triggers background write #1
        for i in range(25):
            cache.set(f"https://example.com/item/{i}", f"f-{i}", f"T-{i}", "video")

        # Yield until worker thread enters gated_write (proves non-blocking offload)
        for _ in range(100):
            if write_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert write_started.is_set(), "background write did not start in worker thread"

        # Event loop stays responsive while disk write #1 is blocked in worker thread
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0)
            ticks += 1
        assert ticks == 5

        # Batch 2 arrives while write #1 is still in flight -> marks _dirty again
        for i in range(25, 50):
            cache.set(f"https://example.com/item/{i}", f"f-{i}", f"T-{i}", "video")

        # Release write #1 and await flush()
        allow_finish.set()
        await cache.flush()

    assert write_calls == 2
    reloaded = VideoCache(str(path))
    assert len(reloaded._data) == 50
    for i in range(50):
        assert reloaded.get(f"https://example.com/item/{i}") is not None


@pytest.mark.asyncio
async def test_caches_async_evict_and_unwritable_path_fail_safe(tmp_path: Path) -> None:
    video_path = tmp_path / "evict-video.json"
    vcache = VideoCache(str(video_path))
    vcache.set("https://example.com/a", "fa", "A", "video")
    vcache.set("https://example.com/b", "fb", "B", "video")
    vcache.evict("https://example.com/a")
    await vcache.flush()

    reloaded_v = VideoCache(str(video_path))
    assert reloaded_v.get("https://example.com/a") is None
    assert reloaded_v.get("https://example.com/b") is not None

    # Unwritable path never raises during async flush
    bad_v = VideoCache(str(tmp_path / "no-such-dir" / "v.json"))
    bad_v.set("https://example.com/x", "fx", "X", "video")
    await bad_v.flush()

    bad_s = SongCache(str(tmp_path / "no-such-dir" / "s.json"))
    bad_s.set("s1", "a1", "T", None, "https://youtu.be/s1")
    await bad_s.flush()


def test_file_manager_caches_verified_csv_headers(tmp_path: Path) -> None:
    csv_path = str(tmp_path / "locations.csv")
    headers = ["user_id", "city", "timestamp", "chat_id"]
    file_manager._headers_verified.discard(csv_path)

    # Pre-create valid CSV file with headers
    Path(csv_path).write_text("user_id,city,timestamp,chat_id\n", encoding="utf-8")

    open_calls = 0
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        nonlocal open_calls
        if str(file) == csv_path:
            open_calls += 1
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=counting_open):
        for _ in range(10):
            file_manager.ensure_csv_headers(csv_path, headers)

    assert open_calls == 1
    assert csv_path in file_manager._headers_verified

    # Deleting the file externally invalidates the cache and recreates headers
    Path(csv_path).unlink()
    with patch("builtins.open", side_effect=counting_open):
        file_manager.ensure_csv_headers(csv_path, headers)
        file_manager.ensure_csv_headers(csv_path, headers)

    assert open_calls == 2
    assert Path(csv_path).read_text(encoding="utf-8").strip() == "user_id,city,timestamp,chat_id"
    assert csv_path in file_manager._headers_verified


@pytest.mark.asyncio
async def test_file_manager_async_wrappers_offload_to_thread(tmp_path: Path) -> None:
    csv_path = str(tmp_path / "async_locations.csv")
    file_manager._headers_verified.discard(csv_path)

    to_thread_calls = 0
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await real_to_thread(func, *args, **kwargs)

    with (
        patch.object(file_manager, "CSV_FILE", csv_path),
        patch("modules.file_manager.asyncio.to_thread", side_effect=spy_to_thread),
    ):
        await file_manager.save_user_location_async(101, "kiev")
        await file_manager.save_user_location_async(101, "Lviv", chat_id=-100999)
        home_city = await file_manager.get_last_used_city_async(101)
        group_city = await file_manager.get_last_used_city_async(101, chat_id=-100999)

    assert to_thread_calls == 4
    assert home_city == "Kyiv"
    assert group_city == "Lviv"


def test_file_manager_ensure_csv_headers_repairs_and_preserves_data(tmp_path: Path) -> None:
    headers = ["col1", "col2", "col3"]

    # Empty file gets headers
    empty_file = str(tmp_path / "empty.csv")
    Path(empty_file).write_text("", encoding="utf-8")
    file_manager._headers_verified.discard(empty_file)
    file_manager.ensure_csv_headers(empty_file, headers)
    assert Path(empty_file).read_text(encoding="utf-8").strip() == "col1,col2,col3"

    # Data without headers gets headers prepended without losing rows
    no_headers_file = str(tmp_path / "no_headers.csv")
    Path(no_headers_file).write_text("v1,v2,v3\nv4,v5,v6\n", encoding="utf-8")
    file_manager._headers_verified.discard(no_headers_file)
    file_manager.ensure_csv_headers(no_headers_file, headers)
    lines = Path(no_headers_file).read_text(encoding="utf-8").splitlines()
    assert lines == ["col1,col2,col3", "v1,v2,v3", "v4,v5,v6"]

    # Different column order with same header set is left untouched
    reordered_file = str(tmp_path / "reordered.csv")
    Path(reordered_file).write_text("col3,col1,col2\n3,1,2\n", encoding="utf-8")
    file_manager._headers_verified.discard(reordered_file)
    file_manager.ensure_csv_headers(reordered_file, headers)
    assert Path(reordered_file).read_text(encoding="utf-8").splitlines()[0] == "col3,col1,col2"
