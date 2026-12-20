"""/song with a YouTube or YouTube Music playlist link."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from modules.handlers import song_command
from modules.handlers.song_command import _download_direct_youtube_url, youtube_playlist_url


def _update() -> MagicMock:
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    update.message.delete = AsyncMock()
    return update


class TestYoutubePlaylistUrl(unittest.TestCase):
    def test_detects_playlists(self):
        for url in (
            "https://music.youtube.com/playlist?list=PLx",
            "https://www.youtube.com/playlist?list=PLx",
            "https://music.youtube.com/browse/MPREb_abc",
        ):
            self.assertEqual(youtube_playlist_url(url), url)

    def test_ignores_tracks_and_other_hosts(self):
        for url in (
            "https://music.youtube.com/watch?v=a&list=PLx",
            "https://youtu.be/abc",
            "https://example.com/playlist?list=PLx",
        ):
            self.assertIsNone(youtube_playlist_url(url))


class TestSongPlaylist(unittest.TestCase):
    def test_playlist_shows_picker(self):
        vd = MagicMock()
        vd.list_youtube_music_playlist = AsyncMock(return_value=[{"id": "a", "title": "A"}, {"id": "b", "title": "B"}])
        vd.download_youtube_music = AsyncMock()
        update = _update()
        result = asyncio.run(_download_direct_youtube_url(update, vd, "https://music.youtube.com/playlist?list=PLx"))
        self.assertEqual(result, (None, None))
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual([r[0].callback_data for r in markup.inline_keyboard], ["song_select:a", "song_select:b"])
        vd.download_youtube_music.assert_not_awaited()

    def test_single_track_playlist_downloads_it(self):
        vd = MagicMock()
        vd.list_youtube_music_playlist = AsyncMock(return_value=[{"id": "only"}])
        vd.download_youtube_music = AsyncMock(return_value=(None, None, None, None, None))
        processing = MagicMock(edit_text=AsyncMock(), delete=AsyncMock())
        update = _update()
        update.message.reply_text = AsyncMock(return_value=processing)
        asyncio.run(_download_direct_youtube_url(update, vd, "https://www.youtube.com/playlist?list=PLx"))
        vd.download_youtube_music.assert_awaited_once_with("https://music.youtube.com/watch?v=only")

    def test_unreadable_playlist_reports_error(self):
        vd = MagicMock()
        vd.list_youtube_music_playlist = AsyncMock(return_value=[])
        update = _update()
        result = asyncio.run(_download_direct_youtube_url(update, vd, "https://music.youtube.com/playlist?list=PLx"))
        self.assertEqual(result, (None, None))
        update.message.reply_text.assert_awaited_once_with("❌ Could not read the playlist.")

    def test_header_notes_truncation(self):
        tracks = [{"id": f"id{i}", "title": "T"} for i in range(song_command.PLAYLIST_PICKER_LIMIT)]
        update = _update()
        asyncio.run(song_command.show_playlist_picker(update, tracks, delete_source=False))
        self.assertIn("first 10 tracks", update.message.reply_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
