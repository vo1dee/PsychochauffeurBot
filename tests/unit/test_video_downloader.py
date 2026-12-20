import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Add the project root to the Python path so we can import modules
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from modules.video_downloader import Platform, VideoDownloader


class TestVideoDownloader(unittest.TestCase):
    """Test cases for the VideoDownloader class."""

    def setUp(self):
        """Set up test environment."""

        def mock_extract_urls(text):
            return ["https://www.tiktok.com/@user/video/123456789"]

        self.video_downloader = VideoDownloader(extract_urls_func=mock_extract_urls)

    def test_initialization(self):
        """Test VideoDownloader initialization."""
        self.assertIsNotNone(self.video_downloader)
        self.assertTrue(callable(self.video_downloader.extract_urls))

    def test_platform_detection(self):
        """Test platform detection from URLs."""
        tiktok_url = "https://www.tiktok.com/@user/video/123456789"
        platform = self.video_downloader._get_platform(tiktok_url)

        self.assertEqual(platform, Platform.TIKTOK)

    def test_parse_instagram_mirror_media(self):
        """Mirror metadata should expose its stable media proxy, not Instagram's CDN URL."""
        video_html = """
        <meta name="twitter:title" content="@creator">
        <meta property="og:video" content="/videos/ABC123/1">
        """
        image_html = """
        <meta name="twitter:title" content="@photographer">
        <meta property="og:image" content="/images/XYZ789/1">
        """

        self.assertEqual(
            self.video_downloader._parse_instagram_mirror_media(video_html),
            ("/videos/ABC123/1", "video", "@creator"),
        )
        self.assertEqual(
            self.video_downloader._parse_instagram_mirror_media(image_html),
            ("/images/XYZ789/1", "image", "@photographer"),
        )
        self.assertEqual(
            self.video_downloader._parse_instagram_mirror_media(
                '<meta property="og:video" content="https://evil.example/video.mp4">'
            ),
            (None, None, ""),
        )

    def test_download_instagram_from_mirror_streams_media_proxy(self):
        """Instagram URLs should download through toinstagram's working media proxy."""
        calls = []

        class PageResponse:
            status_code = 200
            text = """
                <meta name="twitter:title" content="@creator">
                <meta property="og:video" content="/videos/ABC123/1">
            """

        class MediaResponse:
            status_code = 200
            headers = {"content-type": "video/mp4"}

            async def aiter_bytes(self, _chunk_size):
                yield b"video-bytes"

        class MediaStream:
            async def __aenter__(self):
                return MediaResponse()

            async def __aexit__(self, *args):
                return False

        class MockClient:
            async def get(self, url, **kwargs):
                calls.append(("GET", url, kwargs))
                return PageResponse()

            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return MediaStream()

        with (
            tempfile.TemporaryDirectory() as download_dir,
            patch("modules.video_downloader.get_http_client", return_value=MockClient()),
        ):
            self.video_downloader.download_path = download_dir
            filename, title = asyncio.run(
                self.video_downloader._download_instagram_from_mirror("https://www.instagram.com/reel/ABC123/")
            )
            self.assertEqual(title, "@creator")
            with open(filename, "rb") as downloaded:
                self.assertEqual(downloaded.read(), b"video-bytes")

        self.assertEqual(calls[0][1], "https://toinstagram.com/reel/ABC123/?img_index=1")
        self.assertEqual(calls[1][1], "https://toinstagram.com/videos/ABC123/1")
        self.assertFalse(calls[0][2]["follow_redirects"])
        self.assertTrue(calls[1][2]["follow_redirects"])

    def test_download_video_prefers_instagram_mirror(self):
        """A working mirror result should bypass the blocked service/direct extractors."""
        self.video_downloader._download_instagram_from_mirror = AsyncMock(return_value=("mirror.mp4", "@creator"))
        self.video_downloader._check_service_health = AsyncMock()

        with tempfile.TemporaryDirectory() as download_dir:
            self.video_downloader.download_path = download_dir
            result = asyncio.run(self.video_downloader.download_video("https://toinstagram.com/share/valid-token"))

        self.assertEqual(result, ("mirror.mp4", "@creator"))
        self.video_downloader._check_service_health.assert_not_awaited()

    def test_download_video_uses_oginstagram_after_primary_mirror_failure(self):
        """A failed toinstagram request should fall back to OGInstagram's direct media host."""
        calls = []

        class PageResponse:
            status_code = 502
            text = ""

        class MediaResponse:
            status_code = 200
            headers = {"content-type": "video/mp4"}

            async def aiter_bytes(self, _chunk_size):
                yield b"og-video-bytes"

        class MediaStream:
            async def __aenter__(self):
                return MediaResponse()

            async def __aexit__(self, *args):
                return False

        class MockClient:
            async def get(self, url, **kwargs):
                calls.append(("GET", url, kwargs))
                return PageResponse()

            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return MediaStream()

        self.video_downloader._check_service_health = AsyncMock(return_value=False)
        self.video_downloader._download_instagram_with_strategies = AsyncMock(return_value=(None, None))

        with (
            tempfile.TemporaryDirectory() as download_dir,
            patch("modules.video_downloader.get_http_client", return_value=MockClient()),
        ):
            self.video_downloader.download_path = download_dir
            filename, title = asyncio.run(
                self.video_downloader.download_video("https://www.instagram.com/reel/ABC123/?igsh=tracking")
            )
            self.assertEqual(title, "Instagram Video")
            with open(filename, "rb") as downloaded:
                self.assertEqual(downloaded.read(), b"og-video-bytes")

        self.assertEqual(calls[0][1], "https://toinstagram.com/reel/ABC123/?igsh=tracking&img_index=1")
        self.assertEqual(calls[1][1], "https://d.oginstagram.com/reel/ABC123/")
        self.assertTrue(calls[1][2]["follow_redirects"])
        self.video_downloader._check_service_health.assert_not_awaited()
        self.video_downloader._download_instagram_with_strategies.assert_not_awaited()

    def test_extract_music_url_from_ffm_cd_payload(self):
        """Should decode ffm-style `cd` payload and extract Spotify URL."""
        spotify_url = "https://open.spotify.com/track/abc123"
        payload = json.dumps({"destUrl": spotify_url}).encode("utf-8")
        cd_value = base64.urlsafe_b64encode(payload).decode("utf-8").rstrip("=")

        extracted = self.video_downloader._extract_music_url_from_cd_param(cd_value)
        self.assertEqual(extracted, spotify_url)

    def test_normalize_music_platform_url_from_query_param(self):
        """Should extract encoded platform URL from generic wrapper query params."""
        wrapped_url = "https://example.com/redirect?url=https%3A%2F%2Fopen.spotify.com%2Ftrack%2Fabc123%3Fsi%3Dxyz"

        normalized = asyncio.run(self.video_downloader.normalize_music_platform_url(wrapped_url))
        self.assertEqual(normalized, "https://open.spotify.com/track/abc123?si=xyz")

    def test_extract_spotify_artist_from_description(self):
        """Should parse artist from Spotify-style description string."""
        description = "Listen to Test Song on Spotify. Song · Test Artist · 2026"
        artist = self.video_downloader._extract_spotify_artist_from_description(description)
        self.assertEqual(artist, "Test Artist")

    def test_extract_spotify_title_artist_from_description(self):
        """Should parse both title and artist from Spotify description."""
        description = "Listen to Test Song on Spotify. Song · Test Artist · 2026"
        title, artist = self.video_downloader._extract_spotify_title_artist_from_description(description)
        self.assertEqual(title, "Test Song")
        self.assertEqual(artist, "Test Artist")

    def test_extract_spotify_track_id(self):
        """Should parse track id from Spotify track URL."""
        track_id = self.video_downloader._extract_spotify_track_id(
            "https://open.spotify.com/track/6P598fMrBAbflbqavz3wki?si=bb3b1880be2a442f"
        )
        self.assertEqual(track_id, "6P598fMrBAbflbqavz3wki")

    def test_normalize_spotify_title(self):
        """Should trim Spotify-specific suffixes from title."""
        normalized = self.video_downloader._normalize_spotify_title("Very Noise - song and lyrics by IGORRR | Spotify")
        self.assertEqual(normalized, "Very Noise")

    def test_is_generic_spotify_title(self):
        """Should detect generic Spotify page titles."""
        self.assertTrue(self.video_downloader._is_generic_spotify_title("Spotify - Web Player: Music for everyone"))
        self.assertFalse(self.video_downloader._is_generic_spotify_title("ADHD"))

    def test_resolve_spotify_prefers_scraped_metadata_on_mismatch(self):
        """Should prefer scraped metadata when oEmbed returns conflicting title."""

        class MockResponse:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        class MockSession:
            def __init__(self, payload):
                self.payload = payload

            async def get(self, *args, **kwargs):
                return MockResponse(self.payload)

        session = MockSession({"title": "2025 - ADHD", "author_name": "2025"})
        self.video_downloader._resolve_spotify_track_via_open_api = AsyncMock(return_value=(None, None, None))
        self.video_downloader._resolve_spotify_via_embed = AsyncMock(return_value=(None, None, None))
        self.video_downloader._scrape_spotify_metadata = AsyncMock(return_value=("ADHD", "IGORRR"))

        title, artist, duration = asyncio.run(
            self.video_downloader._resolve_spotify(
                session,
                "https://open.spotify.com/track/6P598fMrBAbflbqavz3wki",
            )
        )
        self.assertEqual(title, "ADHD")
        self.assertEqual(artist, "IGORRR")
        self.assertIsNone(duration)

    def test_resolve_apple_artist_selects_a_recent_track(self):
        """Artist pages should resolve to a real recent song, not the artist page title."""

        class MockResponse:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [
                        {"wrapperType": "artist", "artistName": "moon"},
                        {
                            "wrapperType": "track",
                            "kind": "song",
                            "trackName": "Lithium",
                            "artistName": "moon",
                            "trackTimeMillis": 123530,
                        },
                    ]
                }

        session = SimpleNamespace(get=AsyncMock(return_value=MockResponse()))
        result = asyncio.run(
            self.video_downloader._resolve_apple_music(
                session,
                "https://music.apple.com/us/artist/moon/1821186859",
            )
        )

        self.assertEqual(result, ("Lithium", "moon", 123))
        session.get.assert_awaited_once_with(
            "https://itunes.apple.com/lookup",
            params={
                "id": "1821186859",
                "entity": "song",
                "limit": 10,
                "sort": "recent",
                "country": "US",
            },
            timeout=10.0,
        )

    def test_resolve_apple_album_selects_a_random_track(self):
        """Album pages should pick one of the album's songs."""
        selected = {
            "wrapperType": "track",
            "kind": "song",
            "trackName": "Second Song",
            "artistName": "Test Artist",
            "trackTimeMillis": 201000,
        }

        class MockResponse:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [
                        {"wrapperType": "collection", "collectionName": "Test Album"},
                        {
                            "wrapperType": "track",
                            "kind": "song",
                            "trackName": "First Song",
                            "artistName": "Test Artist",
                            "trackTimeMillis": 199000,
                        },
                        selected,
                    ]
                }

        session = SimpleNamespace(get=AsyncMock(return_value=MockResponse()))
        with patch("random.choice", return_value=selected):
            result = asyncio.run(
                self.video_downloader._resolve_apple_music(
                    session,
                    "https://music.apple.com/gb/album/test-album/123456789",
                )
            )

        self.assertEqual(result, ("Second Song", "Test Artist", 201))
        session.get.assert_awaited_once_with(
            "https://itunes.apple.com/lookup",
            params={"id": "123456789", "entity": "song", "limit": 200, "country": "GB"},
            timeout=10.0,
        )

    def test_resolve_apple_album_track_parameter_keeps_exact_track(self):
        """An album share URL with ?i=<track> should resolve that exact song."""

        class MockResponse:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [
                        {
                            "wrapperType": "track",
                            "kind": "song",
                            "trackName": "Shared Song",
                            "artistName": "Test Artist",
                            "trackTimeMillis": 180500,
                        }
                    ]
                }

        session = SimpleNamespace(get=AsyncMock(return_value=MockResponse()))
        result = asyncio.run(
            self.video_downloader._resolve_apple_music(
                session,
                "https://music.apple.com/us/album/test-album/123456789?i=987654321",
            )
        )

        self.assertEqual(result, ("Shared Song", "Test Artist", 180))
        session.get.assert_awaited_once_with(
            "https://itunes.apple.com/lookup",
            params={"id": "987654321", "entity": "song", "country": "US"},
            timeout=10.0,
        )

    def test_music_handler_relies_on_bounded_inner_operations(self):
        """The handler must not cancel a service transfer before its own timeout."""
        url = "https://music.apple.com/us/artist/moon/1821186859"
        downloader = VideoDownloader(extract_urls_func=lambda _text: [url])
        downloader.download_music_platform_url = AsyncMock(
            return_value=(
                "/tmp/song.mp3",
                "Song",
                "Artist",
                "https://youtube.test/watch?v=x",
                "x",
                None,
            )
        )
        downloader._send_audio = AsyncMock()
        processing = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(text=url, reply_text=AsyncMock(return_value=processing))
        update = SimpleNamespace(message=message, effective_chat=None, effective_user=None)
        wait_for_calls = []

        class MockChatAction(AbstractAsyncContextManager):
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        async def capture_wait_for(awaitable, timeout):
            wait_for_calls.append(timeout)
            return await awaitable

        with (
            patch("modules.video_downloader.asyncio.wait_for", capture_wait_for),
            patch("modules.video_downloader._chat_action", return_value=MockChatAction()),
            patch(
                "modules.video_downloader._path_exists",
                AsyncMock(side_effect=[True, False]),
            ),
            patch("modules.video_downloader._path_getsize", AsyncMock(return_value=1)),
        ):
            asyncio.run(downloader.handle_music_platform_link(update, SimpleNamespace()))

        self.assertEqual(wait_for_calls, [])

    @staticmethod
    def _shazam_session(responses):
        """Mock httpx client answering by URL substring: {needle: (status, payload)}."""

        class MockResponse:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload

            def json(self):
                return self._payload

        class MockSession:
            def __init__(self):
                self.requested = []

            async def get(self, url, *args, **kwargs):
                self.requested.append(url)
                for needle, (status, payload) in responses.items():
                    if needle in url:
                        return MockResponse(status, payload)
                return MockResponse(404, None)

        return MockSession()

    def test_shazam_is_auto_download_platform(self):
        """Shazam track links are recognised and auto-downloaded in chat."""
        from modules.const import MusicPlatforms

        url = "https://www.shazam.com/track/40001020/poppin-them-thangs?referrer=share"
        self.assertTrue(self.video_downloader._is_music_platform_url(url))
        self.assertTrue(self.video_downloader._is_shazam_url(url))
        self.assertFalse(self.video_downloader._is_shazam_url("https://notshazam.com/track/1"))
        self.assertIn("shazam.com", MusicPlatforms.AUTO_DOWNLOAD_DOMAINS)
        self.assertTrue(self.video_downloader._is_shazam_track_url(url))
        self.assertTrue(self.video_downloader._is_shazam_track_url("https://www.shazam.com/song/1787023936/dtmf"))
        self.assertFalse(self.video_downloader._is_shazam_track_url("https://www.shazam.com/charts/top-200/world"))

    def test_resolve_shazam_track_uses_api_and_itunes_duration(self):
        """/track/<id> links resolve via the Shazam API, duration via iTunes."""
        session = self._shazam_session(
            {
                "amp.shazam.com": (
                    200,
                    {
                        "title": "Poppin' Them Thangs",
                        "subtitle": "G-Unit",
                        "hub": {
                            "actions": [
                                {"type": "applemusicplay", "id": "1444177186"},
                                {"type": "uri", "uri": "https://example.com/a.m4a"},
                            ]
                        },
                    },
                ),
                "itunes.apple.com": (
                    200,
                    {
                        "results": [
                            {
                                "wrapperType": "track",
                                "trackName": "Poppin' Them Thangs",
                                "artistName": "G-Unit",
                                "trackTimeMillis": 240800,
                            }
                        ]
                    },
                ),
            }
        )

        result = asyncio.run(
            self.video_downloader._resolve_shazam(
                session,
                "https://www.shazam.com/track/40001020/poppin-them-thangs?referrer=share",
            )
        )
        self.assertEqual(result, ("Poppin' Them Thangs", "G-Unit", 240))
        self.assertTrue(session.requested[0].endswith("/track/40001020"))

    def test_resolve_shazam_track_without_duration(self):
        """A failed iTunes lookup must not lose the Shazam title/artist."""
        session = self._shazam_session({"amp.shazam.com": (200, {"title": "DtMF", "subtitle": "Bad Bunny"})})
        result = asyncio.run(
            self.video_downloader._resolve_shazam(session, "https://www.shazam.com/uk-ua/track/808381470/dtmf")
        )
        self.assertEqual(result, ("DtMF", "Bad Bunny", None))

    def test_resolve_shazam_song_link_uses_itunes(self):
        """/song/<apple music id> links resolve via the iTunes lookup API."""
        session = self._shazam_session(
            {
                "itunes.apple.com": (
                    200,
                    {
                        "results": [
                            {
                                "wrapperType": "track",
                                "trackName": "DtMF",
                                "artistName": "Bad Bunny",
                                "trackTimeMillis": 237117,
                            }
                        ]
                    },
                )
            }
        )
        result = asyncio.run(
            self.video_downloader._resolve_shazam(session, "https://www.shazam.com/song/1787023936/dtmf")
        )
        self.assertEqual(result, ("DtMF", "Bad Bunny", 237))
        self.assertEqual(len(session.requested), 1)

    def test_resolve_shazam_unknown_track(self):
        """Unknown ids (204) and non-track URLs resolve to nothing."""
        session = self._shazam_session({"amp.shazam.com": (204, None)})
        for url in (
            "https://www.shazam.com/track/99999999999/nothing",
            "https://www.shazam.com/charts/top-200/world",
        ):
            result = asyncio.run(self.video_downloader._resolve_shazam(session, url))
            self.assertEqual(result, (None, None, None))

    @staticmethod
    def _service_client_factory(health, download=None, file_bytes=b"mp3-bytes"):
        """Build a fake httpx.AsyncClient factory for the download service.

        Returns (factory, calls); calls collects (method, url, json) tuples.
        `download` may be a list to answer successive POSTs differently.
        """
        calls = []
        downloads = list(download) if isinstance(download, list) else None

        class MockResponse:
            def __init__(self, status, payload=None):
                self.status_code = status
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def json(self):
                return self._payload

            async def aiter_bytes(self, chunk_size=65536):
                yield file_bytes

        class MockClient:
            async def get(self, url, **kwargs):
                calls.append(("GET", url, None))
                if url.endswith("/health"):
                    return MockResponse(200, health)
                return MockResponse(200)

            async def post(self, url, json=None, **kwargs):
                calls.append(("POST", url, json))
                if downloads is not None:
                    return MockResponse(200, downloads.pop(0))
                return MockResponse(200, download)

            def stream(self, method, url, **kwargs):
                calls.append((method, url, None))
                return MockResponse(200)

        client = MockClient()
        return (lambda: client), calls

    def _configure_service(self):
        self.video_downloader.service_url = "https://ytdl.example.com"
        self.video_downloader.api_key = "key"

    def test_service_audio_download_success(self):
        """Audio goes through the service when it advertises audio_only."""
        self._configure_service()
        factory, calls = self._service_client_factory(
            health={"capabilities": {"audio_only": True}},
            download={
                "success": True,
                "audio_only": True,
                "file_path": "abc12345.mp3",
                "title": "G-Unit - Poppin' Them Thangs (Explicit Version)",
                "uploader": "GUnitVEVO",
                "duration": 248,
                "video_id": "lc0zKB88XPM",
                "webpage_url": "https://www.youtube.com/watch?v=lc0zKB88XPM",
            },
        )
        with (
            tempfile.TemporaryDirectory() as music_dir,
            patch("modules.video_downloader.MUSIC_DIR", music_dir),
            patch("modules.video_downloader.get_http_client", factory),
        ):
            filename, title, performer, webpage_url, video_id = asyncio.run(
                self.video_downloader._download_youtube_by_url("https://www.youtube.com/watch?v=lc0zKB88XPM")
            )
            self.assertEqual(filename, os.path.join(music_dir, "abc12345.mp3"))
            with open(filename, "rb") as f:
                self.assertEqual(f.read(), b"mp3-bytes")

        self.assertIn("Poppin' Them Thangs", title)
        self.assertEqual(webpage_url, "https://www.youtube.com/watch?v=lc0zKB88XPM")
        self.assertEqual(video_id, "lc0zKB88XPM")
        post = next(c for c in calls if c[0] == "POST")
        self.assertEqual(post[1], "https://ytdl.example.com/download")
        self.assertTrue(post[2]["audio_only"])
        self.assertIn(("GET", "https://ytdl.example.com/files/abc12345.mp3", None), calls)

    def test_service_audio_skipped_when_capability_missing(self):
        """An older service (no capability flag) must not be sent audio requests."""
        self._configure_service()
        factory, calls = self._service_client_factory(health={"status": "healthy"})
        with patch("modules.video_downloader.get_http_client", factory):
            result = asyncio.run(self.video_downloader._download_audio_from_service("ytsearch1:x"))
            # Second call uses the cached answer instead of asking /health again.
            asyncio.run(self.video_downloader._download_audio_from_service("ytsearch1:x"))
        self.assertEqual(result, (None, None, None, None, None))
        self.assertEqual([c[0] for c in calls], ["GET"])

    def test_service_audio_rejects_video_response(self):
        """A response without the audio_only marker is treated as a failure."""
        self._configure_service()
        factory, calls = self._service_client_factory(
            health={"capabilities": {"audio_only": True}},
            download={"success": True, "file_path": "abc12345.mp4", "title": "x"},
        )
        with patch("modules.video_downloader.get_http_client", factory):
            result = asyncio.run(self.video_downloader._download_audio_from_service("ytsearch1:x"))
        self.assertEqual(result, (None, None, None, None, None))
        self.assertFalse(any("/files/" in c[1] for c in calls))

    def test_service_audio_retries_when_no_formats(self):
        """A transient "format not available" answer gets one more attempt."""
        self._configure_service()
        self.video_downloader.retry_delay = 0
        factory, calls = self._service_client_factory(
            health={"capabilities": {"audio_only": True}},
            download=[
                {
                    "success": False,
                    "audio_only": True,
                    "error": "Audio download failed: ERROR: [youtube] x: "
                    "Requested format is not available. Use --list-formats",
                },
                {
                    "success": True,
                    "audio_only": True,
                    "file_path": "abc12345.mp3",
                    "title": "Song",
                    "video_id": "x",
                },
            ],
        )
        with (
            tempfile.TemporaryDirectory() as music_dir,
            patch("modules.video_downloader.MUSIC_DIR", music_dir),
            patch("modules.video_downloader.get_http_client", factory),
        ):
            filename, *_ = asyncio.run(
                self.video_downloader._download_audio_from_service("https://music.youtube.com/watch?v=x")
            )
            self.assertEqual(filename, os.path.join(music_dir, "abc12345.mp3"))
        self.assertEqual(sum(1 for c in calls if c[0] == "POST"), 2)

    def test_service_audio_does_not_retry_other_errors(self):
        """Errors other than missing formats fail without another attempt."""
        self._configure_service()
        self.video_downloader.retry_delay = 0
        factory, calls = self._service_client_factory(
            health={"capabilities": {"audio_only": True}},
            download={
                "success": False,
                "audio_only": True,
                "error": "Audio download failed: ERROR: Video unavailable",
            },
        )
        with patch("modules.video_downloader.get_http_client", factory):
            result = asyncio.run(self.video_downloader._download_audio_from_service("ytsearch1:x"))
        self.assertEqual(result, (None, None, None, None, None))
        self.assertEqual(sum(1 for c in calls if c[0] == "POST"), 1)

    def test_youtube_music_failure_reports_last_error(self):
        """The final error names yt-dlp's last ERROR line; default client goes first."""
        self.video_downloader._download_audio_from_service = AsyncMock(return_value=(None, None, None, None, None))
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock(
            return_value=(
                1,
                b"",
                b"WARNING: [youtube] x: some warning\nERROR: [youtube] x: Requested format is not available.\n",
            )
        )
        with (
            tempfile.TemporaryDirectory() as music_dir,
            patch("modules.video_downloader.MUSIC_DIR", music_dir),
            patch("modules.video_downloader.error_logger") as log,
        ):
            result = asyncio.run(self.video_downloader.download_youtube_music("https://music.youtube.com/watch?v=x"))
        self.assertEqual(result, (None, None, None, None, None))
        first_cmd = self.video_downloader._run_yt_dlp_subprocess.await_args_list[0][0][0]
        self.assertNotIn("--extractor-args", first_cmd)
        final = log.error.call_args_list[-1][0][0]
        self.assertIn("All YouTube Music strategies failed", final)
        self.assertIn("ERROR: [youtube] x: Requested format is not available.", final)

    def test_youtube_music_playlist_resolves_to_first_track(self):
        """A playlist link downloads only its first track, never the whole list."""
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock(
            return_value=(0, b'{"id": "abc123", "title": "Song"}\n', b"")
        )
        self.video_downloader._download_audio_from_service = AsyncMock(
            return_value=("/m/a.mp3", "T", "P", None, "abc123")
        )
        result = asyncio.run(
            self.video_downloader.download_youtube_music("https://music.youtube.com/playlist?list=PLxyz")
        )
        resolve_cmd = self.video_downloader._run_yt_dlp_subprocess.await_args[0][0]
        self.assertIn("--flat-playlist", resolve_cmd)
        self.assertIn("--playlist-items", resolve_cmd)
        self.video_downloader._download_audio_from_service.assert_awaited_once_with(
            "https://music.youtube.com/watch?v=abc123"
        )
        self.assertEqual(result[0], "/m/a.mp3")

    def test_playlist_link_offers_track_picker(self):
        """A playlist with several tracks gets one song_select button per track."""
        tracks = [{"id": f"id{i}", "title": f"Song {i}", "uploader": "Artist", "duration": 185} for i in range(3)]
        self.video_downloader.list_youtube_music_playlist = AsyncMock(return_value=tracks)
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        update.message.delete = AsyncMock()
        offered = asyncio.run(
            self.video_downloader._offer_playlist_tracks(update, "https://music.youtube.com/playlist?list=PLxyz")
        )
        self.assertTrue(offered)
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        data = [row[0].callback_data for row in markup.inline_keyboard]
        self.assertEqual(data, ["song_select:id0", "song_select:id1", "song_select:id2"])
        self.assertIn("Artist — Song 0 (3:05)", markup.inline_keyboard[0][0].text)
        update.message.delete.assert_not_awaited()

    def test_single_track_playlist_skips_picker(self):
        """One track (or a failed listing) falls through to a direct download."""
        self.video_downloader.list_youtube_music_playlist = AsyncMock(return_value=[{"id": "only"}])
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        offered = asyncio.run(
            self.video_downloader._offer_playlist_tracks(update, "https://music.youtube.com/playlist?list=PLxyz")
        )
        self.assertFalse(offered)
        update.message.reply_text.assert_not_awaited()

    def test_is_youtube_music_playlist(self):
        vd = self.video_downloader
        self.assertTrue(vd._is_youtube_music_playlist("https://music.youtube.com/playlist?list=PLx"))
        self.assertTrue(vd._is_youtube_music_playlist("https://music.youtube.com/browse/MPREb_abc"))
        self.assertFalse(vd._is_youtube_music_playlist("https://music.youtube.com/watch?v=a&list=PLx"))
        self.assertFalse(vd._is_youtube_music_playlist("https://www.youtube.com/playlist?list=PLx"))

    def test_youtube_music_watch_link_drops_list(self):
        """A watch link inside a playlist keeps only the track id, with no lookup."""
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock()
        result = asyncio.run(
            self.video_downloader._resolve_youtube_music_track_url("https://music.youtube.com/watch?v=abc&list=PLxyz")
        )
        self.assertEqual(result, "https://music.youtube.com/watch?v=abc")
        self.video_downloader._run_yt_dlp_subprocess.assert_not_awaited()

    def test_youtube_music_empty_playlist_fails_fast(self):
        """An unresolvable playlist returns the failure tuple without downloading."""
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock(return_value=(1, b"", b"ERROR: gone"))
        self.video_downloader._download_audio_from_service = AsyncMock()
        result = asyncio.run(
            self.video_downloader.download_youtube_music("https://music.youtube.com/playlist?list=PLxyz")
        )
        self.assertEqual(result, (None, None, None, None, None))
        self.video_downloader._download_audio_from_service.assert_not_awaited()

    def test_download_by_url_falls_back_to_local_ytdlp(self):
        """When the service cannot do audio, local yt-dlp is still used."""
        self.video_downloader._download_audio_from_service = AsyncMock(return_value=(None, None, None, None, None))
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock(return_value=(1, b"", b"ERROR: nope"))
        result = asyncio.run(self.video_downloader._download_youtube_by_url("ytsearch1:x"))
        self.assertEqual(result, (None, None, None, None, None))
        self.video_downloader._run_yt_dlp_subprocess.assert_awaited_once()

    def test_fast_youtube_search_is_flat(self):
        """Search must not extract each result (blocked on datacenter IPs)."""
        line = json.dumps({"id": "abc", "title": "T", "uploader": "U", "duration": 10})
        self.video_downloader._run_yt_dlp_subprocess = AsyncMock(return_value=(0, line.encode(), b""))
        results = asyncio.run(self.video_downloader.fast_youtube_search("q", limit=3))
        cmd = self.video_downloader._run_yt_dlp_subprocess.await_args.args[0]
        self.assertIn("--flat-playlist", cmd)
        self.assertNotIn("--skip-download", cmd)
        self.assertEqual(results[0]["id"], "abc")

    def test_resolve_spotify_falls_back_to_oembed_when_scrape_empty(self):
        """Should still return oEmbed metadata if scraping cannot resolve title."""

        class MockResponse:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        class MockSession:
            def __init__(self, payload):
                self.payload = payload

            async def get(self, *args, **kwargs):
                return MockResponse(self.payload)

        session = MockSession({"title": "Track Name", "author_name": "Artist Name"})
        self.video_downloader._resolve_spotify_track_via_open_api = AsyncMock(return_value=(None, None, None))
        self.video_downloader._resolve_spotify_via_embed = AsyncMock(return_value=(None, None, None))
        self.video_downloader._scrape_spotify_metadata = AsyncMock(return_value=(None, None))

        title, artist, duration = asyncio.run(
            self.video_downloader._resolve_spotify(session, "https://open.spotify.com/track/example")
        )
        self.assertEqual(title, "Track Name")
        self.assertEqual(artist, "Artist Name")
        self.assertIsNone(duration)

    def test_resolve_spotify_returns_duration_from_web_api(self):
        """Should propagate duration_s from the Web API path."""

        class MockSession:
            async def get(self, *args, **kwargs):
                raise AssertionError("session.get should not be called when Web API succeeds")

        session = MockSession()
        self.video_downloader._resolve_spotify_track_via_open_api = AsyncMock(return_value=("ADHD", "Igorrr", 197))

        title, artist, duration = asyncio.run(
            self.video_downloader._resolve_spotify(
                session,
                "https://open.spotify.com/track/6P598fMrBAbflbqavz3wki",
            )
        )
        self.assertEqual(title, "ADHD")
        self.assertEqual(artist, "Igorrr")
        self.assertEqual(duration, 197)

    def test_resolve_spotify_via_embed_parses_next_data(self):
        """Should extract title, artist, and duration from __NEXT_DATA__ JSON blob."""
        next_data = {
            "props": {
                "pageProps": {
                    "state": {
                        "data": {
                            "entity": {
                                "name": "ADHD",
                                "artists": [{"name": "Igorrr", "uri": "spotify:artist:abc"}],
                                "duration": 197000,
                            }
                        }
                    }
                }
            }
        }
        html = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(next_data) + "</script>"

        class MockResponse:
            status_code = 200
            text = html

        class MockSession:
            async def get(self, *args, **kwargs):
                return MockResponse()

        title, artist, duration = asyncio.run(
            self.video_downloader._resolve_spotify_via_embed(MockSession(), "6P598fMrBAbflbqavz3wki")
        )
        self.assertEqual(title, "ADHD")
        self.assertEqual(artist, "Igorrr")
        self.assertEqual(duration, 197)

    def test_resolve_spotify_via_embed_multi_artist(self):
        """Should join multiple artist names with ', '."""
        next_data = {
            "props": {
                "pageProps": {
                    "state": {
                        "data": {
                            "entity": {
                                "name": "Collab Track",
                                "artists": [
                                    {"name": "Artist A"},
                                    {"name": "Artist B"},
                                ],
                                "duration": 180000,
                            }
                        }
                    }
                }
            }
        }
        html = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(next_data) + "</script>"

        class MockResponse:
            status_code = 200
            text = html

        class MockSession:
            async def get(self, *args, **kwargs):
                return MockResponse()

        title, artist, duration = asyncio.run(
            self.video_downloader._resolve_spotify_via_embed(MockSession(), "collab123")
        )
        self.assertEqual(title, "Collab Track")
        self.assertEqual(artist, "Artist A, Artist B")
        self.assertEqual(duration, 180)

    # ── _pick_best_youtube_candidate tests ────────────────────────────────────

    def test_pick_best_candidate_selects_correct_over_popular_wrong(self):
        """Should select the Igorrr upload over the more-popular PinkPantheress hit when
        expected_artist and expected_duration are known."""
        # Igorrr - ADHD (2025): ~197s
        igorrr_candidate = {
            "id": "igorrr_id",
            "title": "Igorrr - ADHD",
            "artist": "Igorrr",
            "uploader": "Igorrr - Topic",
            "duration": 197,
            "webpage_url": "https://youtube.com/watch?v=igorrr_id",
        }
        # PinkPantheress - ADHD: ~120s, totally different artist
        pink_candidate = {
            "id": "pink_id",
            "title": "PinkPantheress - ADHD",
            "artist": "PinkPantheress",
            "uploader": "PinkPantheress",
            "duration": 120,
            "webpage_url": "https://youtube.com/watch?v=pink_id",
        }
        result = VideoDownloader._pick_best_youtube_candidate(
            [pink_candidate, igorrr_candidate],
            expected_title="ADHD",
            expected_artist="Igorrr",
            expected_duration_s=197,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "igorrr_id")

    def test_pick_best_candidate_rejects_low_confidence(self):
        """Should return None when all candidates have wrong duration AND no artist overlap."""
        wrong_candidate = {
            "id": "wrong_id",
            "title": "ADHD",
            "artist": "PinkPantheress",
            "uploader": "PinkPantheress",
            "duration": 120,  # expected ~197s → >15s miss
            "webpage_url": "https://youtube.com/watch?v=wrong_id",
        }
        result = VideoDownloader._pick_best_youtube_candidate(
            [wrong_candidate],
            expected_title="ADHD",
            expected_artist="Igorrr",
            expected_duration_s=197,
        )
        self.assertIsNone(result)

    def test_pick_best_candidate_no_rejection_when_duration_unknown(self):
        """Should return best candidate even when duration is unknown (no gate fires)."""
        candidate = {
            "id": "cand_id",
            "title": "ADHD",
            "artist": "PinkPantheress",
            "uploader": "PinkPantheress",
            "duration": 120,
            "webpage_url": "https://youtube.com/watch?v=cand_id",
        }
        result = VideoDownloader._pick_best_youtube_candidate(
            [candidate],
            expected_title="ADHD",
            expected_artist="Igorrr",
            expected_duration_s=None,  # duration unknown
        )
        # Gate doesn't fire without expected_duration_s → returns the only candidate
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "cand_id")

    def test_pick_best_candidate_topic_channel_tiebreaker(self):
        """Should prefer '- Topic' uploader channel when scores are otherwise close."""
        base_candidate = {
            "id": "base_id",
            "title": "Test Song",
            "artist": "Test Artist",
            "uploader": "Test Artist",
            "duration": 200,
            "webpage_url": "https://youtube.com/watch?v=base_id",
        }
        topic_candidate = {
            "id": "topic_id",
            "title": "Test Song",
            "artist": "Test Artist",
            "uploader": "Test Artist - Topic",
            "duration": 200,
            "webpage_url": "https://youtube.com/watch?v=topic_id",
        }
        result = VideoDownloader._pick_best_youtube_candidate(
            [base_candidate, topic_candidate],
            expected_title="Test Song",
            expected_artist="Test Artist",
            expected_duration_s=200,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "topic_id")

    def test_pick_best_candidate_multi_artist_split(self):
        """Should match when expected_artist has multiple artists separated by comma."""
        candidate = {
            "id": "collab_id",
            "title": "Collab",
            "artist": "Artist A",
            "uploader": "Artist A - Topic",
            "duration": 180,
            "webpage_url": "https://youtube.com/watch?v=collab_id",
        }
        # expected_artist includes both; candidate only lists one — should still match
        result = VideoDownloader._pick_best_youtube_candidate(
            [candidate],
            expected_title="Collab",
            expected_artist="Artist A, Artist B",
            expected_duration_s=180,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "collab_id")

    # ── Existing display-title / metadata tests ───────────────────────────────

    def test_compose_display_title_deduplicates_artist_prefix(self):
        """Should not duplicate artist when track already includes artist prefix."""
        meta = {
            "artist": "Test Artist",
            "track": "Test Artist - Test Song",
            "title": "Test Artist - Test Song",
            "uploader": "Test Artist - Topic",
            "webpage_url": "https://youtube.com/watch?v=abc",
        }
        display_title, performer, _ = self.video_downloader._compose_display_title(meta)
        self.assertEqual(display_title, "Test Artist - Test Song")
        self.assertEqual(performer, "Test Artist")

    def test_compose_display_title_deduplicates_title_prefix_chain(self):
        """Should collapse title-only duplicate artist prefix chain."""
        meta = {
            "artist": None,
            "track": None,
            "title": "Test Artist - Test Artist - Test Song",
            "uploader": "",
            "webpage_url": "https://youtube.com/watch?v=abc",
        }
        display_title, performer, _ = self.video_downloader._compose_display_title(meta)
        self.assertEqual(display_title, "Test Artist - Test Song")
        self.assertEqual(performer, "Test Artist")

    def test_compose_display_title_deduplicates_uploader_fallback(self):
        """Should avoid Artist - Artist - Song in uploader fallback path."""
        meta = {
            "artist": None,
            "track": None,
            "title": "Test Artist - Test Song",
            "uploader": "Test Artist - Topic",
            "webpage_url": "https://youtube.com/watch?v=abc",
        }
        display_title, performer, _ = self.video_downloader._compose_display_title(meta)
        self.assertEqual(display_title, "Test Artist - Test Song")
        self.assertEqual(performer, "Test Artist")

    def test_normalize_telegram_audio_metadata_strips_performer_prefix(self):
        """Telegram audio title should be track-only when performer is set."""
        title, performer = self.video_downloader._normalize_telegram_audio_metadata(
            "Test Artist - Test Song", "Test Artist"
        )
        self.assertEqual(title, "Test Song")
        self.assertEqual(performer, "Test Artist")


# Run the tests
if __name__ == "__main__":
    unittest.main()
