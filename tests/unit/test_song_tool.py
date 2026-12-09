import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules import song_tool
from modules.song_tool import make_send_song_handler, send_song


def _call(query):
    return {"function": {"name": "send_song", "arguments": json.dumps({"query": query})}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(song_tool, "max_upload_bytes", lambda: 50 * 1024 * 1024)
    audio_path = tmp_path / "song.mp3"
    audio_path.write_bytes(b"x" * 10)

    downloader = MagicMock()
    downloader.fast_youtube_search = AsyncMock(
        return_value=[
            {"id": "long", "webpage_url": "https://youtu.be/long", "duration": 3600, "title": "1 hour mix"},
            {"id": "abc", "webpage_url": "https://youtu.be/abc", "duration": 200, "title": "Queen - Song"},
        ]
    )
    downloader._pick_best_youtube_candidate = MagicMock(side_effect=lambda c, *a: c[0])
    downloader._download_youtube_by_url = AsyncMock(
        return_value=(str(audio_path), "Queen - Song", "Queen", "https://youtu.be/abc", "abc")
    )
    downloader._normalize_telegram_audio_metadata = MagicMock(return_value=("Song", "Queen"))
    downloader.song_cache.get = MagicMock(return_value=None)

    sent = MagicMock()
    sent.audio.file_id = "FILE1"
    sent.audio.duration = 200
    update = MagicMock()
    update.effective_chat = None  # skip chat action
    update.message.reply_audio = AsyncMock(return_value=sent)
    context = MagicMock()
    context.bot_data = {"video_downloader": downloader}
    return update, context, downloader, audio_path


@pytest.mark.asyncio
async def test_downloads_sends_caches_and_cleans_up(setup):
    update, context, downloader, audio_path = setup
    result = await send_song(update, context, "Queen - Song")

    assert result == {"sent": True, "title": "Song", "performer": "Queen"}
    # The hour-long mix is filtered out before picking.
    downloader._download_youtube_by_url.assert_awaited_once_with("https://youtu.be/abc")
    assert update.message.reply_audio.await_args.kwargs["title"] == "Song"
    downloader.song_cache.set.assert_called_once()
    assert downloader.song_cache.set.call_args.args[:2] == ("abc", "FILE1")
    assert not audio_path.exists()


@pytest.mark.asyncio
async def test_cached_file_id_skips_download(setup):
    update, context, downloader, _ = setup
    downloader.song_cache.get = MagicMock(return_value={"file_id": "CACHED", "title": "Song", "performer": "Queen"})
    result = await send_song(update, context, "Queen - Song")

    assert result["sent"] is True
    assert update.message.reply_audio.await_args.kwargs["audio"] == "CACHED"
    downloader._download_youtube_by_url.assert_not_awaited()


@pytest.mark.asyncio
async def test_handler_limits_to_one_song_and_reports_errors(setup):
    update, context, downloader, _ = setup
    downloader._download_youtube_by_url = AsyncMock(return_value=(None,) * 5)
    handle = make_send_song_handler(update, context)

    first = json.loads(await handle(_call("Queen - Song")))
    second = json.loads(await handle(_call("Queen - Other")))
    assert "error" in first
    assert "already sent" in second["error"]
    update.message.reply_audio.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_without_downloader(setup):
    update, context, _, _ = setup
    context.bot_data = {}
    assert "error" in await send_song(update, context, "Queen - Song")
