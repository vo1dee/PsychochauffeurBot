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


_EMBED_ENTITY = {
    "subtitle": "Playlist Owner",
    "trackList": [
        {"uri": "spotify:track:AAA111", "title": "One", "subtitle": "Artist A", "duration": 185000},
        {"uri": "spotify:track:BBB222", "title": "Two", "subtitle": "Artist B", "isPlayable": False},
        {"uri": "spotify:episode:CCC333", "title": "Podcast"},
        {"uri": "spotify:track:DDD444", "title": "Three", "subtitle": "Artist C", "duration": 60000},
    ],
}


class TestSpotifyPlaylist(unittest.TestCase):
    def setUp(self):
        from modules.video_downloader import VideoDownloader

        self.vd = VideoDownloader(extract_urls_func=lambda text: [])

    def test_lists_playable_tracks_with_ids(self):
        self.vd._fetch_spotify_embed_entity = AsyncMock(return_value=_EMBED_ENTITY)
        tracks = asyncio.run(self.vd.list_spotify_playlist("https://open.spotify.com/playlist/PL1?si=x"))
        self.assertEqual([t["id"] for t in tracks], ["AAA111", "DDD444"])
        self.assertEqual(tracks[0]["artist"], "Artist A")
        self.assertEqual(tracks[0]["duration"], 185)
        self.assertEqual(self.vd._fetch_spotify_embed_entity.await_args.args[1:], ("playlist", "PL1"))

    def test_non_playlist_url_is_not_listed(self):
        self.vd._fetch_spotify_embed_entity = AsyncMock()
        self.assertEqual(asyncio.run(self.vd.list_spotify_playlist("https://open.spotify.com/album/AL1")), [])
        self.vd._fetch_spotify_embed_entity.assert_not_awaited()

    def test_pasted_playlist_offers_sp_select_buttons(self):
        self.vd._fetch_spotify_embed_entity = AsyncMock(return_value=_EMBED_ENTITY)
        update = _update()
        offered = asyncio.run(self.vd._offer_spotify_playlist_tracks(update, "https://open.spotify.com/playlist/PL1"))
        self.assertTrue(offered)
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual([r[0].callback_data for r in markup.inline_keyboard], ["sp_select:AAA111", "sp_select:DDD444"])
        update.message.delete.assert_not_awaited()

    def test_song_command_platform_playlist_shows_picker(self):
        vd = MagicMock()
        vd.list_spotify_playlist = AsyncMock(
            return_value=[{"id": "AAA111", "title": "One"}, {"id": "B2", "title": "Two"}]
        )
        vd.download_music_platform_url = AsyncMock()
        update = _update()
        result = asyncio.run(song_command._download_platform_url(update, vd, "https://open.spotify.com/playlist/PL1"))
        self.assertEqual(result, (None, None))
        vd.download_music_platform_url.assert_not_awaited()

    def test_sp_select_callback_downloads_spotify_track(self):
        vd = MagicMock()
        vd.download_music_platform_url = AsyncMock(return_value=(None, None, None, None, None, "nope"))
        query = MagicMock(data="sp_select:AAA111", edit_message_text=AsyncMock())
        update = MagicMock(callback_query=query)
        context = MagicMock(bot_data={"video_downloader": vd})
        asyncio.run(song_command.handle_song_selection_callback(update, context))
        vd.download_music_platform_url.assert_awaited_once_with("https://open.spotify.com/track/AAA111")
        query.edit_message_text.assert_awaited_with("❌ Failed to download track.")


if __name__ == "__main__":
    unittest.main()
