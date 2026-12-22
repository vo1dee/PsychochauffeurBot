import json
from unittest.mock import Mock

from modules.song_cache import SongCache
from modules.video_cache import VideoCache, normalize_url


def test_normalize_url_removes_social_tracking_and_aliases():
    assert normalize_url("https://TikTok.com/a/?is_from_webapp=1#x") == "https://tiktok.com/a"
    assert normalize_url("https://fixupx.com/user/status/1") == normalize_url("https://x.com/user/status/1/")
    assert normalize_url("https://twitter.com/user/status/1") == normalize_url("https://x.com/user/status/1")
    assert normalize_url("https://vxtwitter.com/user/status/1") == normalize_url("https://x.com/user/status/1")
    assert normalize_url("https://fixvx.com/user/status/1") == normalize_url("https://x.com/user/status/1")
    assert normalize_url("https://toinstagram.com/p/a") == "https://instagram.com/p/a"


def test_normalize_url_preserves_youtube_identity():
    assert normalize_url("https://youtube.com/watch?v=A&t=5&si=x") == "https://youtube.com/watch?v=A"
    assert normalize_url("https://youtube.com/watch?v=A") != normalize_url("https://youtube.com/watch?v=B")
    assert normalize_url("https://youtube.com/shorts/A") == normalize_url("https://youtu.be/A")
    assert normalize_url("https://youtu.be/shorts/A") == normalize_url("https://youtube.com/watch?v=A")
    assert normalize_url("https://youtube.com/watch?feature=share") == ("https://youtube.com/watch?feature=share")
    assert normalize_url("garbage\\") == "garbage"


def test_cache_persists_and_evicts_equivalent_urls(tmp_path):
    path = tmp_path / "video-cache.json"
    cache = VideoCache(str(path))
    cache.set("https://fixupx.com/user/status/1", "file-1", "Title", "video")
    assert cache.get("https://x.com/user/status/1")["file_id"] == "file-1"
    assert VideoCache(str(path)).get("https://twitter.com/user/status/1")["title"] == "Title"
    cache.evict("https://x.com/user/status/1")
    assert cache.get("https://fixupx.com/user/status/1") is None


def test_cache_supports_animation_media_kind(tmp_path):
    path = tmp_path / "anim-cache.json"
    cache = VideoCache(str(path))
    cache.set("https://fixupx.com/user/status/42", "anim-id-42", None, "animation")
    reloaded = VideoCache(str(path)).get("https://x.com/user/status/42")
    assert reloaded is not None
    assert reloaded["file_id"] == "anim-id-42"
    assert reloaded["media_kind"] == "animation"
    assert reloaded["title"] is None


def test_cache_tolerates_invalid_data_and_writes(tmp_path, monkeypatch):
    corrupted = tmp_path / "bad.json"
    corrupted.write_text("not json")
    cache = VideoCache(str(corrupted))
    assert cache.get("https://example.com") is None
    cache.set("https://example.com", Mock(), "title", "video")
    cache.set("https://example.com", "", "title", "video")
    cache.set("https://example.com", "id", "title", "audio")
    assert cache.get("https://example.com") is None

    monkeypatch.setattr("modules.video_cache._CAP", 1)
    cache.set("https://example.com/one", "one", "one", "video")
    cache.set("https://example.com/two", "two", "two", "photo")
    assert cache.get("https://example.com/one") is None
    assert cache.get("https://example.com/two")["media_kind"] == "photo"


def test_cache_unwritable_path_never_raises(tmp_path):
    cache = VideoCache(str(tmp_path / "missing" / "video-cache.json"))
    cache.set("https://example.com", "id", "title", "video")
    cache.evict("https://example.com")


def test_video_cache_reads_legacy_stdlib_json_and_writes_indented_utf8(tmp_path):
    path = tmp_path / "legacy-video-cache.json"
    legacy = {
        "https://x.com/user/status/9": {
            "file_id": "legacy-id",
            "title": "Привіт 🎬",
            "media_kind": "video",
            "stored_at": "2026-01-01T00:00:00+00:00",
        }
    }
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    cache = VideoCache(str(path))
    assert cache.get("https://x.com/user/status/9")["title"] == "Привіт 🎬"

    cache.set("https://x.com/user/status/10", "new-id", "Нове відео", "video")
    raw = path.read_text(encoding="utf-8")
    assert "\n  " in raw
    assert "Нове відео" in raw
    assert VideoCache(str(path)).get("https://x.com/user/status/10")["file_id"] == "new-id"


def test_song_cache_persists_orjson_and_reads_legacy_json(tmp_path):
    path = tmp_path / "song-cache.json"
    legacy = {
        "abc123": {
            "file_id": "audio-legacy",
            "title": "Пісня",
            "performer": "Гурт",
            "webpage_url": "https://youtu.be/abc123",
            "duration": 180,
            "stored_at": "2026-01-01T00:00:00+00:00",
        }
    }
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    cache = SongCache(str(path))
    assert cache.get("abc123")["title"] == "Пісня"

    cache.set("xyz789", "audio-new", "Нова пісня", "Виконавець", "https://youtu.be/xyz789", duration=205)
    raw = path.read_text(encoding="utf-8")
    assert "\n  " in raw
    assert "Нова пісня" in raw
    reloaded = SongCache(str(path))
    assert reloaded.get("xyz789")["file_id"] == "audio-new"

    cache.evict("xyz789")
    assert SongCache(str(path)).get("xyz789") is None

    bad = tmp_path / "bad-song-cache.json"
    bad.write_text("not json", encoding="utf-8")
    assert SongCache(str(bad)).get("abc123") is None
