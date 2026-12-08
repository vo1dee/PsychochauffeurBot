import asyncio
import random
import os
import logging
import aiohttp
import re
import json
import base64
import html as html_lib
import uuid
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, unquote
from typing import Optional, Tuple, List, Dict, Any, Callable, TypedDict, cast
from asyncio import Semaphore
from dataclasses import dataclass
from enum import Enum
from telegram import (
    Update,
    InlineQueryResultArticle,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import ContextTypes, MessageHandler, filters, InlineQueryHandler
from modules.chat_action import chat_action as _chat_action
from modules.const import (
    VideoPlatforms,
    InstagramConfig,
    MUSIC_DIR,
    SONG_CACHE_PATH,
    VIDEO_CACHE_PATH,
)
from modules.song_cache import SongCache
from modules import social_images
from modules.social_images import ImagePost
from modules.video_cache import VideoCache
from modules.telegram_files import (
    close_media_input,
    max_upload_bytes,
    max_upload_label,
    media_input,
    upload_timeouts,
)
from modules.utils import extract_urls
from modules import privacy
from modules.logger import (
    TelegramErrorHandler,
    general_logger,
    chat_logger,
    error_logger,
    init_telegram_error_handler,
    shutdown_logging,  # Import new functions
)
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()
YTDL_SERVICE_API_KEY = os.getenv("YTDL_SERVICE_API_KEY")
# How long a /health answer about audio-only support is trusted (seconds).
_SERVICE_AUDIO_CHECK_TTL = 300.0
# Service audio requests are retried once when YouTube returns no formats.
_SERVICE_AUDIO_ATTEMPTS = 2
_FORMAT_UNAVAILABLE = "Requested format is not available"
# Used when the service rejects the preferred (mp4-only) video format, e.g. a
# Shorts video whose session exposes only webm or muxed formats.
_SERVICE_FALLBACK_VIDEO_FORMAT = "bestvideo+bestaudio/best"
# /health normally answers in ~3s; a slower answer means a busy service, not a dead one.
_SERVICE_HEALTH_TIMEOUT = 10
# Total time the download service gets before falling back to direct yt-dlp
# strategies. Must stay well below _VIDEO_DOWNLOAD_TIMEOUT so the fallback runs.
_SERVICE_DOWNLOAD_BUDGET = float(os.getenv("SERVICE_DOWNLOAD_BUDGET", "45"))
# Overall wall-clock limit for one video request (service + direct fallbacks).
_VIDEO_DOWNLOAD_TIMEOUT = float(os.getenv("VIDEO_DOWNLOAD_TIMEOUT", "240"))


class DownloadStrategy(TypedDict):
    name: str
    format: str
    args: List[str]


class Platform(Enum):
    TIKTOK = "tiktok.com"
    OTHER = "other"


@dataclass
class DownloadConfig:
    format: str
    headers: Optional[Dict[str, str]] = None
    cookies: Optional[Dict[str, str]] = None
    max_height: Optional[int] = None
    max_retries: int = 3
    extra_args: Optional[List[str]] = None


class LowConfidenceMatchError(Exception):
    """Raised when no YouTube candidate passes the metadata confidence gate."""


class VideoDownloader:
    ERROR_STICKERS = [
        "CAACAgQAAxkBAAExX39nn7xI2ENP9ev7Ib1-0GCV0TcFvwACNxUAAn_QmFB67ToFiTpdgTYE",
        "CAACAgQAAxkBAAExX31nn7xByvIhPZHPreVkPONIn82IKgACgxcAAuYrIFHS_QFCSfHYGTYE",
    ]

    @staticmethod
    def _compose_display_title(meta: dict) -> tuple:
        """Return (display_title, performer, webpage_url) from yt-dlp JSON metadata."""
        import re as _re

        def clean(s):
            return s.strip() if isinstance(s, str) else None

        def drop_artist_prefix(
            artist_name: Optional[str], track_name: Optional[str]
        ) -> Optional[str]:
            """Remove duplicated artist prefix from track title."""
            if not artist_name or not track_name:
                return track_name
            pattern = rf"^\s*{_re.escape(artist_name)}\s*[-–—:]\s*(.+)$"
            match = _re.match(pattern, track_name, flags=_re.IGNORECASE)
            if match:
                return match.group(1).strip()
            return track_name

        def collapse_duplicate_title_artist_prefix(title_name: str) -> str:
            """Collapse titles like 'Artist - Artist - Song' to 'Artist - Song'."""
            parts = [p.strip() for p in title_name.split(" - ")]
            while (
                len(parts) >= 3
                and parts[0]
                and parts[1]
                and parts[0].casefold() == parts[1].casefold()
            ):
                parts = [parts[0]] + parts[2:]
            return " - ".join(parts)

        artist = clean(meta.get("artist"))
        track = clean(meta.get("track"))
        title = clean(meta.get("title")) or ""
        uploader = clean(meta.get("uploader")) or ""
        webpage_url = clean(meta.get("webpage_url")) or ""

        # Normalize unicode dashes in title
        title = _re.sub(r"[–—]", " - ", title)

        # Strip common trailing noise from title
        _noise = [
            r"\s*\(Official\s+(?:Music\s+)?Video\)",
            r"\s*\[Official\s+(?:Music\s+)?Video\]",
            r"\s*\(Official\s+Audio\)",
            r"\s*\[Official\s+Audio\]",
            r"\s*\(Lyric\s+Video\)",
            r"\s*\[Lyric\s+Video\]",
            r"\s*\(HD\)",
            r"\s*\[HD\]",
            r"\s*\(4K\)",
            r"\s*\[4K\]",
            r"\s*\(Remastered(?:\s+\d+)?\)",
            r"\s*\[Remastered(?:\s+\d+)?\]",
            r"\s*\(Explicit\)",
            r"\s*\[Explicit\]",
        ]
        for pattern in _noise:
            title = _re.sub(pattern, "", title, flags=_re.IGNORECASE).strip()
        title = collapse_duplicate_title_artist_prefix(title)

        # Strip ' - Topic' / 'VEVO' from uploader
        uploader_clean = _re.sub(
            r"\s*-\s*Topic\s*$", "", uploader, flags=_re.IGNORECASE
        ).strip()
        uploader_clean = (
            _re.sub(r"VEVO\s*$", "", uploader_clean, flags=_re.IGNORECASE).strip()
            or uploader_clean
        )

        # Priority 1: structured artist + track fields
        if artist and track:
            track = drop_artist_prefix(artist, track)
            display = f"{artist} - {track}"
            return display, artist, webpage_url

        # Priority 2: split on ' - ' in the cleaned title
        if " - " in title:
            left, right = title.rsplit(" - ", 1)
            left, right = left.strip(), right.strip()
            if left and right:
                display = f"{left} - {right}"
                return display, left, webpage_url

        # Priority 3: uploader + title
        if uploader_clean and title:
            title = drop_artist_prefix(uploader_clean, title) or title
            display = f"{uploader_clean} - {title}"
            return display, uploader_clean, webpage_url

        display = title or uploader_clean or "Audio"
        return display, None, webpage_url

    @staticmethod
    def _normalize_telegram_audio_metadata(
        title: Optional[str], performer: Optional[str]
    ) -> Tuple[str, Optional[str]]:
        """Ensure Telegram audio card doesn't duplicate performer in title."""
        normalized_title = (title or "Audio").strip() or "Audio"
        normalized_performer = (
            performer.strip() if isinstance(performer, str) else performer
        )
        if normalized_performer:
            pattern = rf"^\s*{re.escape(normalized_performer)}\s*[-–—:]\s*(.+)$"
            match = re.match(pattern, normalized_title, flags=re.IGNORECASE)
            if match:
                normalized_title = match.group(1).strip() or normalized_title
        return normalized_title, normalized_performer

    def __init__(
        self,
        download_path: str = "downloads",
        extract_urls_func: Optional[Callable[..., Any]] = None,
        config_manager: Optional[Any] = None,
    ) -> None:
        self.supported_platforms = VideoPlatforms.SUPPORTED_PLATFORMS
        self.download_path = os.path.abspath(download_path)
        self.extract_urls = extract_urls_func
        self.config_manager = config_manager

        # Check if extract_urls_func is callable
        if self.extract_urls is None or not callable(self.extract_urls):
            error_logger.error("extract_urls_func is not provided or not callable.")
            raise ValueError("extract_urls_func must be a callable function.")

        self._video_work_semaphore = asyncio.Semaphore(3)

        self.yt_dlp_path = self._get_yt_dlp_path()
        # Lazily probed: whether yt-dlp can impersonate browsers (needs curl_cffi)
        self._impersonation_available: Optional[bool] = None

        # Service configuration - use environment variables with fallback
        self.service_url = os.getenv("YTDL_SERVICE_URL", "https://ytdl.vo1dee.com")
        self.api_key = os.getenv("YTDL_SERVICE_API_KEY")
        self.max_retries = int(os.getenv("YTDL_MAX_RETRIES", "3"))
        self.retry_delay = int(os.getenv("YTDL_RETRY_DELAY", "1"))
        self._service_audio_checked_at = float("-inf")
        self._service_audio_supported = False

        # Log service configuration
        error_logger.info(f"Service URL: {self.service_url}")
        error_logger.info(f"API Key present: {bool(self.api_key)}")

        self._init_download_path()
        self._verify_yt_dlp()
        self._download_semaphore = Semaphore(3)  # Allow up to 3 concurrent downloads
        self.last_download: Dict[str, Any] = {}

        # Song file_id cache (persists across restarts)
        self.song_cache = SongCache(SONG_CACHE_PATH)
        self.video_cache = VideoCache(VIDEO_CACHE_PATH)

        # tikwm allows ~1 request/second; one TikTok link can need its data
        # several times (photo check, title, fallback), so share one response.
        self._tikwm_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        # Pending "send the sound" buttons for TikTok photo posts, by hash.
        self._post_audio_requests: Dict[str, Dict[str, Any]] = {}

        # Platform-specific download configurations
        self.platform_configs = {
            Platform.TIKTOK: DownloadConfig(
                # TikTok's HEVC/bytevc1 MP4 variants can be served without an audio
                # track even when yt-dlp metadata reports AAC. Prefer H.264 MP4s,
                # which TikTok serves as complete audio/video files. TikTok videos
                # are portrait, so 1080p is 1080x1920 (height 1920, not 1080) -
                # cap on the portrait height, with an uncapped h264 fallback.
                format="best[ext=mp4][vcodec^=h264][acodec!=none][height<=1920]/best[ext=mp4][vcodec^=h264][acodec!=none]",
                max_retries=3,
                # No custom User-Agent/Sec-Fetch headers: --impersonate sends a matching
                # browser TLS fingerprint and headers, and overriding them (an old Chrome
                # UA plus page-navigation headers on the video request) made TikTok's
                # CDN reject the media download with HTTP 403.
                extra_args=[
                    "--merge-output-format",
                    "mp4",  # Ensure MP4 output
                    "--impersonate",
                    "chrome",  # Use browser impersonation to bypass bot detection
                ],
            ),
            Platform.OTHER: DownloadConfig(
                format="best[ext=mp4][vcodec~='^avc1'][height<=1080]/best[ext=mp4][vcodec*=avc1][height<=1080]/22[height<=720]/18[height<=360]/best[ext=mp4][height<=1080]/best[ext=mp4]/best",  # H.264 + YouTube specific formats
                extra_args=[
                    "--merge-output-format",
                    "mp4",  # Ensure MP4 output
                ],
            ),
        }

        # Special configuration for YouTube Shorts - with bot detection avoidance
        self.youtube_shorts_config = DownloadConfig(
            format="18/best[ext=mp4]/best",  # Start with format 18 (360p MP4) which is almost always available
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate, br",
                "DNT": "1",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            },
            extra_args=[
                "--ignore-errors",  # Continue on errors
                "--ignore-config",  # Ignore system-wide config
                "--no-playlist",  # Don't download playlists
                "--geo-bypass",  # Try to bypass geo-restrictions
                "--socket-timeout",
                "30",  # Increased timeout for better reliability
                "--retries",
                "3",  # Reduced retries for faster response
                "--fragment-retries",
                "3",  # Reduced fragment retries
                "--merge-output-format",
                "mp4",  # Ensure MP4 output
                "--user-agent",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "--referer",
                "https://www.youtube.com/",
                "--add-header",
                "Accept:text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "--add-header",
                "Accept-Language:en-US,en;q=0.9",
                "--extractor-args",
                "youtube:player_client=web",  # Use web client
            ],
        )

        # Configuration for YouTube clips - simplified for iOS compatibility
        self.youtube_clips_config = DownloadConfig(
            format="best[ext=mp4][vcodec~='^avc1'][height<=1080]/best[ext=mp4][vcodec*=avc1][height<=1080]/22/18/best[ext=mp4][height<=1080]/best[ext=mp4]/best",  # H.264 first
            extra_args=[
                "--ignore-errors",
                "--ignore-config",
                "--no-playlist",
                "--geo-bypass",
                "--socket-timeout",
                "10",
                "--merge-output-format",
                "mp4",  # Ensure MP4 output
            ],
        )

    def _load_api_key(self) -> Optional[str]:
        """Load API key from environment variable or file."""
        # First try environment variable
        api_key = os.getenv("YTDL_SERVICE_API_KEY")
        if api_key:
            return api_key

        # If not in env, try local file
        try:
            api_key_path = "/opt/ytdl_service/api_key.txt"
            if os.path.exists(api_key_path):
                with open(api_key_path, "r") as f:
                    return f.read().strip()
        except Exception as e:
            error_logger.error(f"Failed to read API key file: {str(e)}")

        error_logger.warning("No API key found in environment or file")
        return None

    async def _check_service_health(self) -> bool:
        """Check if the download service is available."""
        if not self.service_url or not self.api_key:
            error_logger.error(
                "Service health check failed: URL or API key not configured."
            )
            error_logger.error(f"   YTDL_SERVICE_URL: {self.service_url}")
            error_logger.error(
                f"   YTDL_SERVICE_API_KEY: {'***' + self.api_key[-4:] if self.api_key and len(self.api_key) > 4 else 'Not set'}"
            )
            return False

        health_url = urljoin(self.service_url, "health")
        headers = {"X-API-Key": self.api_key}

        error_logger.info(f"Checking service health at: {health_url}")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    health_url,
                    headers=headers,
                    timeout=_SERVICE_HEALTH_TIMEOUT,
                    ssl=False,
                ) as response:
                    if response.status == 200:
                        try:
                            data = await response.json()
                            error_logger.info("✅ Service health check successful.")
                            error_logger.info(
                                f"   Service status: {data.get('status', 'unknown')}"
                            )
                            error_logger.info(
                                f"   yt-dlp version: {data.get('yt_dlp_version', 'unknown')}"
                            )
                            error_logger.info(
                                f"   FFmpeg available: {data.get('ffmpeg_available', 'unknown')}"
                            )
                            return True
                        except Exception as json_error:
                            error_logger.warning(
                                f"Service responded 200 but JSON parsing failed: {json_error}"
                            )
                            return True  # Still consider it healthy if it responds
                    else:
                        response_text = await response.text()
                        error_logger.warning(
                            f"❌ Service health check failed with status {response.status}"
                        )
                        error_logger.warning(f"   Response: {response_text[:200]}...")
                        return False
        except aiohttp.ClientConnectorError as e:
            error_logger.error(f"❌ Service health check - connection failed: {e}")
            error_logger.error(
                f"   This usually means the service is not running or not accessible"
            )
            return False
        except asyncio.TimeoutError:
            # Direct yt-dlp is bot-blocked by YouTube from the server, so the service is the
            # only path that works: try it anyway instead of giving up on a slow /health.
            error_logger.warning(
                f"⚠️ Service health check - timeout after {_SERVICE_HEALTH_TIMEOUT} seconds, trying the service anyway"
            )
            return True
        except Exception as e:
            error_logger.error(f"❌ Service health check - unexpected error: {e}")
            return False

    async def _download_from_service(
        self,
        url: str,
        format: str = "bestvideo[height<=1080][ext=mp4]+bestaudio/best[height<=1080][ext=mp4]/best[ext=mp4]",
    ) -> Tuple[Optional[str], Optional[str]]:
        """Download video using the local service with enhanced retry logic."""
        if not self.service_url or not self.api_key:
            error_logger.warning(
                "Skipping service download: no service URL or API key configured."
            )
            return None, None

        headers = {"X-API-Key": self.api_key}
        download_url = urljoin(self.service_url, "download")

        error_logger.info(f"🔄 Attempting service download for: {url}")
        error_logger.info(f"   Service URL: {download_url}")
        error_logger.info(f"   Format: {format}")

        # Detect Instagram URLs for enhanced retry logic
        is_instagram = "instagram.com" in url.lower()
        max_attempts = InstagramConfig.MAX_RETRIES if is_instagram else self.max_retries

        try:
            async with aiohttp.ClientSession() as session:
                for attempt in range(max_attempts):
                    error_logger.info(f"   Attempt {attempt + 1}/{max_attempts}")

                    # Use different payload for Instagram on retries
                    if is_instagram and attempt > 0:
                        # Try different format strings for Instagram retries
                        retry_formats = [
                            format,  # Original format
                            "best[ext=mp4]/best",  # Simpler format
                            "bestvideo+bestaudio/best",  # More explicit
                            "best[ext=mp4][height<=720]/best[ext=mp4]/best",  # Lower quality fallback
                        ]
                        current_format = retry_formats[
                            min(attempt - 1, len(retry_formats) - 1)
                        ]
                        payload = {"url": url, "format": current_format}
                        error_logger.info(f"   Using retry format: {current_format}")
                    else:
                        payload = {"url": url, "format": format}

                    try:
                        async with session.post(
                            download_url,
                            json=payload,
                            headers=headers,
                            timeout=120,
                            ssl=False,
                        ) as response:
                            error_logger.info(f"   Response status: {response.status}")

                            if response.status == 200:
                                data = await response.json()
                                error_logger.info(
                                    f"   Service response: success={data.get('success')}, status={data.get('status')}"
                                )

                                if data.get("success"):
                                    if data.get("status") == "processing":
                                        error_logger.info(
                                            f"   Background processing started, download_id: {data.get('download_id')}"
                                        )
                                        return await self._poll_service_for_completion(
                                            session, data["download_id"], headers
                                        )
                                    else:
                                        error_logger.info(
                                            f"   Direct download completed: {data.get('title', 'Unknown title')}"
                                        )
                                        return await self._fetch_service_file(
                                            session, data, headers
                                        )
                                else:
                                    error_message = data.get("error", "Unknown error")
                                    error_logger.error(
                                        f"   Service reported failure: {error_message}"
                                    )

                                    # YouTube may expose no mp4 formats (or only muxed
                                    # ones) for a session: retry with any format.
                                    if (
                                        _FORMAT_UNAVAILABLE in error_message
                                        and format != _SERVICE_FALLBACK_VIDEO_FORMAT
                                        and attempt < max_attempts - 1
                                    ):
                                        error_logger.info(
                                            f"   Format unavailable, retrying with: {_SERVICE_FALLBACK_VIDEO_FORMAT}"
                                        )
                                        format = _SERVICE_FALLBACK_VIDEO_FORMAT
                                        continue

                                    # For Instagram, continue retrying on certain errors
                                    if is_instagram and any(
                                        keyword in error_message.lower()
                                        for keyword in InstagramConfig.RETRY_ERROR_PATTERNS
                                    ):
                                        error_logger.info(
                                            f"   Instagram-specific error detected, will retry: {error_message}"
                                        )
                                        if attempt < max_attempts - 1:
                                            await asyncio.sleep(
                                                self._calculate_retry_delay(
                                                    attempt, is_instagram
                                                )
                                            )
                                            continue
                                    return None, None
                            elif response.status in [502, 503, 504]:
                                error_logger.warning(
                                    f"   Service unavailable (HTTP {response.status}). Retrying in {self._calculate_retry_delay(attempt, is_instagram)}s..."
                                )
                                await asyncio.sleep(
                                    self._calculate_retry_delay(attempt, is_instagram)
                                )
                            elif response.status == 403:
                                error_logger.error(
                                    f"   Authentication failed (HTTP 403) - check API key"
                                )
                                return None, None
                            elif response.status == 429:  # Rate limiting
                                retry_delay = (
                                    self._calculate_retry_delay(attempt, is_instagram)
                                    * 2
                                )
                                error_logger.warning(
                                    f"   Rate limited (HTTP 429). Retrying in {retry_delay}s..."
                                )
                                await asyncio.sleep(retry_delay)
                            else:
                                response_text = await response.text()
                                error_logger.warning(
                                    f"   Service download failed with status {response.status}: {response_text[:100]}"
                                )

                                # 404 is deterministic — retrying won't help
                                if response.status == 404:
                                    return None, None

                                # For Instagram, retry on transient HTTP errors
                                if is_instagram and response.status in [400, 500]:
                                    if attempt < max_attempts - 1:
                                        await asyncio.sleep(
                                            self._calculate_retry_delay(
                                                attempt, is_instagram
                                            )
                                        )
                                        continue
                                return None, None
                    except aiohttp.ClientConnectorError as e:
                        error_logger.error(
                            f"   Connection error on attempt {attempt + 1}: {e}"
                        )
                        if attempt < max_attempts - 1:
                            retry_delay = self._calculate_retry_delay(
                                attempt, is_instagram
                            )
                            error_logger.info(f"   Retrying in {retry_delay}s...")
                            await asyncio.sleep(retry_delay)
                    except asyncio.TimeoutError:
                        error_logger.error(
                            f"   Timeout on attempt {attempt + 1} (120s limit)"
                        )
                        if attempt < max_attempts - 1:
                            retry_delay = self._calculate_retry_delay(
                                attempt, is_instagram
                            )
                            error_logger.info(f"   Retrying in {retry_delay}s...")
                            await asyncio.sleep(retry_delay)
                    except Exception as e:
                        error_logger.error(
                            f"   Unexpected error on attempt {attempt + 1}: {e}"
                        )
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(
                                self._calculate_retry_delay(attempt, is_instagram)
                            )
        except Exception as e:
            error_logger.error(f"❌ Service session creation failed: {e}")
            return None, None

        error_logger.error(f"❌ All service download attempts failed for: {url}")
        return None, None

    def _calculate_retry_delay(self, attempt: int, is_instagram: bool = False) -> float:
        """Calculate retry delay with exponential backoff, longer for Instagram."""
        if is_instagram:
            base_delay = InstagramConfig.RETRY_DELAY_BASE
            multiplier = InstagramConfig.RETRY_BACKOFF_MULTIPLIER
            max_delay = InstagramConfig.MAX_RETRY_DELAY
        else:
            base_delay = self.retry_delay
            multiplier = 2.0  # Default backoff multiplier
            max_delay = 30  # Default max delay

        # Exponential backoff: base_delay * (multiplier ^ attempt)
        delay = base_delay * (multiplier**attempt)

        # Cap maximum delay
        return min(delay, max_delay)

    async def _poll_service_for_completion(
        self, session: aiohttp.ClientSession, download_id: str, headers: Dict[str, str]
    ) -> Tuple[Optional[str], Optional[str]]:
        """Poll the service for download completion."""
        if not self.service_url:
            return None, None
        status_url = urljoin(self.service_url, f"status/{download_id}")
        for _ in range(60):  # Poll for up to 5 minutes
            await asyncio.sleep(5)
            try:
                async with session.get(status_url, headers=headers) as status_response:
                    if status_response.status == 200:
                        status_data = await status_response.json()
                        if status_data.get("status") == "completed":
                            return await self._fetch_service_file(
                                session, status_data, headers
                            )
                        elif status_data.get("status") == "failed":
                            error_logger.error(
                                f"Background download failed: {status_data.get('error')}"
                            )
                            return None, None
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                error_logger.error(f"Polling failed: {e}")
                return None, None
        error_logger.error("Background download timed out.")
        return None, None

    async def _fetch_service_file(
        self,
        session: aiohttp.ClientSession,
        data: Dict[str, Any],
        headers: Dict[str, str],
    ) -> Tuple[Optional[str], Optional[str]]:
        """Fetch the downloaded file from the service."""
        service_file_path = data.get("file_path")
        if not service_file_path or not self.service_url:
            return None, None

        file_url = urljoin(
            self.service_url, f"files/{os.path.basename(service_file_path)}"
        )
        local_file = os.path.join(
            self.download_path, os.path.basename(service_file_path)
        )

        try:
            async with session.get(file_url, headers=headers) as file_response:
                if file_response.status == 200:
                    with open(local_file, "wb") as f:
                        async for chunk in file_response.content.iter_chunked(8192):
                            f.write(chunk)
                    video_title = data.get("title", "Video")
                    return local_file, video_title
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            error_logger.error(f"File fetch failed: {e}")
        return None, None

    async def download_video(
        self, url: str, chat_id: Optional[str] = None, chat_type: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        async with self._download_semaphore:
            try:
                url = url.strip().strip("\\")
                if self._is_story_url(url):
                    error_logger.info(f"Story URL detected and skipped: {url}")
                    return None, None

                current_download_path = os.path.abspath(self.download_path)

                # Ensure the download directory exists
                os.makedirs(current_download_path, exist_ok=True)

                platform = self._get_platform(url)
                is_youtube_shorts = "youtube.com/shorts" in url.lower()
                is_youtube_clips = "youtube.com/clip" in url.lower()
                is_youtube = "youtube.com" in url.lower() or "youtu.be" in url.lower()
                parsed_url = urlparse(url)
                host = parsed_url.hostname or ""
                is_instagram = (
                    host == "instagram.com"
                    or host.endswith(".instagram.com")
                    or host == "toinstagram.com"
                    or host.endswith(".toinstagram.com")
                )

                # Prioritize service for YouTube, Instagram, and other problematic platforms
                if is_youtube or is_instagram:
                    error_logger.info(
                        f"🎬 Processing {'YouTube' if is_youtube else 'Instagram'} URL: {url}"
                    )
                    error_logger.info(
                        f"   URL type: {'Shorts' if is_youtube_shorts else 'Clips' if is_youtube_clips else 'Regular'}"
                    )

                    # Try service first
                    error_logger.info(f"🔧 Checking service availability...")
                    if await self._check_service_health():
                        try:
                            result = await asyncio.wait_for(
                                self._download_from_service(url),
                                timeout=_SERVICE_DOWNLOAD_BUDGET,
                            )
                        except asyncio.TimeoutError:
                            error_logger.warning(
                                f"⏱️ Service download exceeded {_SERVICE_DOWNLOAD_BUDGET:.0f}s for: {url}"
                            )
                            result = None
                        if result and result[0]:
                            error_logger.info(
                                f"✅ Service download successful for: {url}"
                            )
                            return result
                        else:
                            error_logger.warning(
                                f"⚠️ Service download failed for: {url}, falling back to direct strategies"
                            )
                    else:
                        error_logger.warning(
                            f"⚠️ Service unavailable for: {url}, using direct strategies"
                        )

                # For TikTok, use direct download
                if platform == Platform.TIKTOK:
                    return await self._download_tiktok_ytdlp(url)

                # For YouTube, try multiple strategies
                if is_youtube:
                    return await self._download_youtube_with_strategies(
                        url, is_youtube_shorts, is_youtube_clips
                    )

                # For Instagram, try multiple strategies
                if is_instagram:
                    return await self._download_instagram_with_strategies(url)

                # For other platforms, use direct download
                config = self.platform_configs.get(platform)
                return await self._download_generic(
                    url, platform, config, current_download_path
                )

            except Exception as e:
                error_logger.error(f"Download error for {url}: {e}")
                return None, None

    async def _download_youtube_with_strategies(
        self, url: str, is_shorts: bool = False, is_clips: bool = False
    ) -> Tuple[Optional[str], Optional[str]]:
        """Download YouTube video using multiple fallback strategies."""
        error_logger.info(
            f"🎯 Starting YouTube download with multiple strategies for: {url}"
        )
        error_logger.info(
            f"   Type: {'Shorts' if is_shorts else 'Clips' if is_clips else 'Regular'}"
        )

        # Define strategies in order of preference. yt-dlp's own client selection
        # (with a JS runtime available to solve challenges) is the most reliable;
        # the forced-client strategies are kept as fallbacks.
        strategies = [
            {
                "name": "yt-dlp default clients",
                "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "args": [],
            },
            {
                "name": "Android client with simple formats",
                "format": "18/22/best[ext=mp4]/best",
                "args": [
                    "--user-agent",
                    "com.google.android.youtube/17.36.4 (Linux; U; Android 12; GB) gzip",
                    "--extractor-args",
                    "youtube:player_client=android",
                    "--sleep-interval",
                    "1",
                    "--max-sleep-interval",
                    "3",
                ],
            },
            {
                "name": "iOS client with H.264",
                "format": "bestvideo[vcodec^=avc1]+bestaudio/best[vcodec^=avc1]/18/22/best",
                "args": [
                    "--user-agent",
                    "com.google.ios.youtube/17.36.4 (iPhone14,3; U; CPU iOS 15_6 like Mac OS X)",
                    "--extractor-args",
                    "youtube:player_client=ios",
                ],
            },
            {
                "name": "Web client with headers",
                "format": "18/22/best[ext=mp4]/best",
                "args": [
                    "--user-agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "--referer",
                    "https://www.youtube.com/",
                    "--extractor-args",
                    "youtube:player_client=web",
                    "--sleep-interval",
                    "1",
                    "--max-sleep-interval",
                    "3",
                ],
            },
            {
                "name": "TV client fallback",
                "format": "best[ext=mp4]/best",
                "args": [
                    "--extractor-args",
                    "youtube:player_client=tv_embedded",
                ],
            },
            {
                "name": "Any format fallback",
                "format": "best",
                "args": [
                    "--user-agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                ],
            },
            {
                "name": "HLS stream (m3u8) fallback",
                "format": "best[protocol=m3u8_native]/best[protocol=m3u8]",
                "args": [],
            },
        ]

        # Try each strategy
        for i, strategy in enumerate(strategies, 1):
            error_logger.info(f"📋 Strategy {i}/{len(strategies)}: {strategy['name']}")

            try:
                result = await self._try_youtube_strategy(url, strategy)
                if result and result[0]:
                    error_logger.info(f"✅ Strategy '{strategy['name']}' succeeded!")
                    return result
                else:
                    error_logger.warning(f"❌ Strategy '{strategy['name']}' failed")
            except Exception as e:
                error_logger.error(f"❌ Strategy '{strategy['name']}' error: {e}")

        error_logger.error(f"❌ All YouTube strategies failed for {url}")
        return None, None

    async def _download_instagram_with_strategies(
        self, url: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Download Instagram video using multiple fallback strategies."""
        error_logger.info(
            f"📸 Starting Instagram download with multiple strategies for: {url}"
        )

        # Check for cookies file
        cookies_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cookies.txt"
        )
        has_cookies = os.path.exists(cookies_path)
        if has_cookies:
            error_logger.info(f"🍪 Using Instagram cookies from {cookies_path}")
        else:
            error_logger.warning(
                "⚠️ No cookies.txt found for Instagram. Some videos may require login."
            )

        # Define Instagram-specific strategies
        strategies = [
            {
                "name": "Instagram Mobile API with Cookies",
                "user_agent": InstagramConfig.USER_AGENTS[2],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[2],
                    "--add-header",
                    f"X-IG-App-ID:936619743392459",
                    "--add-header",
                    "X-IG-WWW-Claim:0",
                    "--add-header",
                    "X-Requested-With:XMLHttpRequest",
                    "--extractor-args",
                    "instagram:api_hostname=i.instagram.com;api_version=v1",
                ]
                + (["--cookies", cookies_path] if has_cookies else []),
            },
            {
                "name": "Instagram Web (embed) with Cookies",
                "user_agent": InstagramConfig.USER_AGENTS[0],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[0],
                    "--add-header",
                    "X-Requested-With:XMLHttpRequest",
                    "--extractor-args",
                    "instagram:api_hostname=www.instagram.com;api_version=v1",
                ]
                + (["--cookies", cookies_path] if has_cookies else []),
            },
            {
                "name": "Instagram Desktop with Cookies",
                "user_agent": InstagramConfig.USER_AGENTS[1],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[1],
                    "--add-header",
                    "Referer:https://www.instagram.com/",
                    "--extractor-args",
                    "instagram:api_hostname=www.instagram.com;api_version=v1",
                ]
                + (["--cookies", cookies_path] if has_cookies else []),
            },
            {
                "name": "Instagram Android with Cookies",
                "user_agent": InstagramConfig.USER_AGENTS[3],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[3],
                    "--extractor-args",
                    "instagram:api_hostname=i.instagram.com;api_version=v1",
                ]
                + (["--cookies", cookies_path] if has_cookies else []),
            },
            # Fallback strategies without cookies
            {
                "name": "Instagram Mobile API (no cookies)",
                "user_agent": InstagramConfig.USER_AGENTS[2],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[2],
                    "--add-header",
                    f"X-IG-App-ID:936619743392459",
                    "--add-header",
                    "X-IG-WWW-Claim:0",
                    "--add-header",
                    "X-Requested-With:XMLHttpRequest",
                    "--extractor-args",
                    "instagram:api_hostname=i.instagram.com;api_version=v1",
                ],
            },
            {
                "name": "Instagram Web (embed, no cookies)",
                "user_agent": InstagramConfig.USER_AGENTS[0],
                "format": "bestvideo+bestaudio/best",
                "args": [
                    "--user-agent",
                    InstagramConfig.USER_AGENTS[0],
                    "--add-header",
                    "X-Requested-With:XMLHttpRequest",
                    "--extractor-args",
                    "instagram:api_hostname=www.instagram.com;api_version=v1",
                ],
            },
        ]

        # Try each strategy
        for i, strategy in enumerate(strategies, 1):
            error_logger.info(
                f"📋 Trying Instagram strategy {i}/{len(strategies)}: {strategy['name']}"
            )

            try:
                result = await self._try_instagram_strategy(url, strategy)
                if result and result[0] == "__no_video__":
                    error_logger.info(
                        "📷 No video in post — falling back to image extraction"
                    )
                    return await self._fetch_instagram_image(url)
                elif result and result[0]:
                    error_logger.info(
                        f"✅ Instagram strategy '{strategy['name']}' succeeded!"
                    )
                    return result
                else:
                    error_logger.warning(
                        f"❌ Instagram strategy '{strategy['name']}' failed"
                    )
            except Exception as e:
                error_logger.error(
                    f"❌ Instagram strategy '{strategy['name']}' error: {e}"
                )

        error_logger.error(f"❌ All Instagram strategies failed for {url}")
        return await self._fetch_instagram_image(url)

    async def _try_instagram_strategy(
        self, url: str, strategy: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str]]:
        """Try a single Instagram download strategy."""
        unique_filename = f"instagram_{uuid.uuid4().hex[:8]}.mp4"
        output_path = os.path.join(self.download_path, unique_filename)

        # Build command
        cmd = [
            self.yt_dlp_path,
            url,
            "-o",
            output_path,
            "--merge-output-format",
            "mp4",
            "--no-check-certificate",
            "--geo-bypass",
            "--ignore-errors",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--retries",
            "2",
            "--fragment-retries",
            "2",
            "-f",
            strategy["format"],
        ] + strategy["args"]

        error_logger.info(f"   Executing Instagram strategy: {strategy['name']}")

        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60.0)

            if process.returncode == 0 and os.path.exists(output_path):
                file_size = os.path.getsize(output_path)
                error_logger.info(f"   ✅ Downloaded {file_size} bytes")

                # Get title
                title = await self._get_video_title(url)
                return output_path, title
            else:
                stderr_text = stderr.decode(errors="replace")
                error_logger.warning(
                    f"   ❌ Process failed (code {process.returncode})"
                )
                # The actionable "ERROR:" lines come last; the head is warnings.
                error_lines = [
                    line for line in stderr_text.splitlines() if "ERROR" in line
                ]
                error_logger.warning(
                    f"   Error: {' | '.join(error_lines[-3:]) or stderr_text[-500:]}"
                )
                if "there is no video in this post" in stderr_text.lower():
                    return "__no_video__", None
                return None, None

        except asyncio.TimeoutError:
            error_logger.warning(f"   ⏰ Strategy timed out after 60 seconds")
            return None, None
        except Exception as e:
            error_logger.error(f"   ❌ Strategy execution error: {e}")
            return None, None
        finally:
            # Clean up any partial files
            if os.path.exists(output_path):
                try:
                    # Only remove if download failed
                    success = (
                        process is not None
                        and hasattr(process, "returncode")
                        and process.returncode == 0
                        and os.path.getsize(output_path) > 0
                    )
                    if not success:
                        os.remove(output_path)
                except Exception:
                    pass  # cleanup

    async def _fetch_instagram_image(
        self, url: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Extract and download the full-quality image from an Instagram photo-only post.

        Uses the /embed/ page which returns CDN URLs up to 1080px without JS execution.
        Falls back to og:image if the embed page yields nothing.
        """
        error_logger.info(f"📷 Fetching Instagram image for: {url}")

        # Normalise toinstagram.com → instagram.com
        ig_url = re.sub(r"toinstagram\.com", "instagram.com", url, flags=re.IGNORECASE)

        # Extract post path (/p/<shortcode>/ or /reel/<shortcode>/)
        path_match = re.search(r"/(p|reel|tv)/([A-Za-z0-9_-]+)", ig_url)
        if not path_match:
            error_logger.warning(f"Cannot parse Instagram post path from: {ig_url}")
            return None, None

        shortcode = path_match.group(2)
        embed_url = f"https://www.instagram.com/p/{shortcode}/embed/"

        # No modern browser UA — Instagram's embed endpoint returns the lightweight
        # server-rendered HTML (with CDN image URLs) only for non-browser clients.
        # A Chrome/Firefox UA triggers the JS-heavy shell that has no image data.
        embed_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        image_url: Optional[str] = None

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    embed_url,
                    headers=embed_headers,
                    allow_redirects=True,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    html_text = await response.text() if response.status == 200 else ""

            if html_text:
                # Prefer the highest-res CDN URL — look for p1080x1080, then p750x750, p640x640
                all_cdn = re.findall(
                    r"https://scontent[^\s\"'<>\\]+\.jpg[^\s\"'<>\\]*", html_text
                )
                decoded = [html_lib.unescape(u) for u in all_cdn]

                def _quality_score(u: str) -> int:
                    if "p1080x1080" in u:
                        return 4
                    if "p750x750" in u:
                        return 3
                    if "p640x640" in u:
                        return 2
                    if (
                        "s640x640" not in u
                        and "s150x150" not in u
                        and "s320x320" not in u
                    ):
                        return 1
                    return 0

                if decoded:
                    best = max(decoded, key=_quality_score)
                    image_url = best
                    error_logger.info(
                        f"📷 Embed page CDN URL (score {_quality_score(best)}): {best[:100]}..."
                    )

            # Fallback: og:image from the main page
            if not image_url:
                error_logger.info("📷 Embed gave no URL, trying og:image fallback")
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        ig_url,
                        headers=embed_headers,
                        allow_redirects=True,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as response:
                        fallback_html = (
                            await response.text() if response.status == 200 else ""
                        )
                image_url = self._extract_meta_tag_content(
                    fallback_html, "property", "og:image"
                ) or self._extract_meta_tag_content(
                    fallback_html, "name", "twitter:image"
                )

            if not image_url:
                error_logger.warning("No image URL found for Instagram post")
                return None, None

            unique_filename = f"instagram_photo_{uuid.uuid4().hex[:8]}.jpg"
            output_path = os.path.join(self.download_path, unique_filename)

            async with aiohttp.ClientSession() as session:
                async with session.get(
                    image_url, timeout=aiohttp.ClientTimeout(total=30)
                ) as img_response:
                    if img_response.status != 200:
                        error_logger.warning(
                            f"Image download returned {img_response.status}"
                        )
                        return None, None
                    with open(output_path, "wb") as f:
                        async for chunk in img_response.content.iter_chunked(8192):
                            f.write(chunk)

            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                error_logger.info(f"✅ Instagram image saved: {output_path}")
                return output_path, "Instagram Photo"

        except Exception as e:
            error_logger.error(f"Instagram image extraction failed: {e}")

        return None, None

    @staticmethod
    async def _run_yt_dlp_subprocess(
        cmd: list, env: dict, timeout: float
    ) -> Tuple[Optional[int], bytes, bytes]:
        """Run a yt-dlp subprocess with a hard wall-clock timeout.

        Unlike wrapping only `process.communicate()` in `asyncio.wait_for`,
        this also bounds subprocess *creation* and kills the process on
        timeout so a stall never leaves the caller waiting forever or the
        child running as an orphan.
        """
        process = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            ),
            timeout=15.0,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
            return process.returncode, stdout, stderr
        except asyncio.TimeoutError:
            try:
                process.kill()
                await process.wait()
            except ProcessLookupError:
                pass
            raise

    async def _service_supports_audio(self) -> bool:
        """Whether the download service advertises audio-only downloads.

        Older service versions ignore `audio_only` and return a video, so the
        capability is read from /health first. Cached for a few minutes.
        """
        if not self.service_url or not self.api_key:
            return False

        now = time.monotonic()
        if now - self._service_audio_checked_at < _SERVICE_AUDIO_CHECK_TTL:
            return self._service_audio_supported

        supported = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    urljoin(self.service_url, "health"),
                    headers={"X-API-Key": self.api_key},
                    timeout=aiohttp.ClientTimeout(total=8),
                    ssl=False,
                ) as response:
                    if response.status == 200:
                        data = await response.json(content_type=None)
                        supported = bool(
                            (data.get("capabilities") or {}).get("audio_only")
                        )
        except Exception as e:
            general_logger.warning(f"Service audio capability check failed: {e}")

        self._service_audio_checked_at = now
        self._service_audio_supported = supported
        return supported

    async def _download_audio_from_service(
        self, url_or_query: str
    ) -> Tuple[
        Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]
    ]:
        """Download a track as MP3 through the download service.

        YouTube blocks datacenter IPs ("Sign in to confirm you're not a bot"),
        so audio goes through the service, which runs elsewhere, before local
        yt-dlp is tried.

        Returns:
            (filename, display_title, performer, webpage_url, video_id) or 5-tuple of None
        """
        failed = (None, None, None, None, None)
        if not await self._service_supports_audio():
            return failed

        headers = {"X-API-Key": self.api_key}
        local_file = None
        try:
            async with aiohttp.ClientSession() as session:
                for attempt in range(1, _SERVICE_AUDIO_ATTEMPTS + 1):
                    async with session.post(
                        urljoin(self.service_url, "download"),
                        json={"url": url_or_query, "audio_only": True},
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=150),
                        ssl=False,
                    ) as response:
                        if response.status != 200:
                            general_logger.warning(
                                f"Service audio download returned {response.status} for: {url_or_query}"
                            )
                            return failed
                        data = await response.json(content_type=None)

                    # YouTube sometimes answers a session with thumbnails only;
                    # a fresh request a moment later usually gets real formats.
                    if (
                        not data.get("success")
                        and _FORMAT_UNAVAILABLE in (data.get("error") or "")
                        and attempt < _SERVICE_AUDIO_ATTEMPTS
                    ):
                        general_logger.info(
                            f"Service reported no formats for {url_or_query}, retrying"
                        )
                        await asyncio.sleep(self.retry_delay)
                        continue
                    break

                service_file = os.path.basename(data.get("file_path") or "")
                if (
                    not data.get("success")
                    or not data.get("audio_only")
                    or not service_file
                ):
                    general_logger.warning(
                        f"Service audio download failed for {url_or_query}: "
                        f"{data.get('error', 'unexpected response')}"
                    )
                    return failed

                os.makedirs(MUSIC_DIR, exist_ok=True)
                local_file = os.path.join(MUSIC_DIR, service_file)
                async with session.get(
                    urljoin(self.service_url, f"files/{service_file}"),
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                    ssl=False,
                ) as file_response:
                    if file_response.status != 200:
                        general_logger.warning(
                            f"Service audio file fetch returned {file_response.status}"
                        )
                        return failed
                    with open(local_file, "wb") as f:
                        async for chunk in file_response.content.iter_chunked(65536):
                            f.write(chunk)

            meta = {
                "id": data.get("video_id"),
                "artist": data.get("artist"),
                "track": data.get("track"),
                "title": data.get("title"),
                "uploader": data.get("uploader"),
                "duration": data.get("duration"),
                "webpage_url": data.get("webpage_url"),
            }
            display_title, performer, webpage_url = self._compose_display_title(meta)
            general_logger.info(f"Track downloaded via service: {display_title}")
            return local_file, display_title, performer, webpage_url, meta["id"] or ""
        except Exception as e:
            general_logger.warning(
                f"Service audio download error for {url_or_query}: {e!r}"
            )
            if local_file and os.path.exists(local_file):
                try:
                    os.remove(local_file)
                except OSError:
                    pass
            return failed

    @staticmethod
    def _last_yt_dlp_error(stderr_text: str) -> str:
        """Return yt-dlp's final ERROR line (warnings come before it), or ''."""
        lines = [l.strip() for l in stderr_text.splitlines() if l.strip()]
        for line in reversed(lines):
            if line.startswith("ERROR:"):
                return line[:300]
        return lines[-1][:300] if lines else ""

    async def download_youtube_music(
        self, url: str
    ) -> Tuple[
        Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]
    ]:
        """Download audio from YouTube Music as MP3.

        Returns:
            (filename, display_title, performer, webpage_url, video_id) or (None, None, None, None, None)
        """
        error_logger.info(f"🎵 Starting YouTube Music download for: {url}")

        filename, display_title, performer, webpage_url, video_id = (
            await self._download_audio_from_service(url)
        )
        if filename:
            return filename, display_title, performer, webpage_url or url, video_id

        os.makedirs(MUSIC_DIR, exist_ok=True)

        output_template = os.path.join(MUSIC_DIR, "%(title)s.%(ext)s")

        # Environment with deno in PATH for JS challenge solving
        env = os.environ.copy()
        deno_path = os.path.expanduser("~/.deno/bin")
        if os.path.exists(deno_path):
            env["PATH"] = f"{deno_path}:{env.get('PATH', '')}"

        yt_cookies_path = self._youtube_cookies_path()
        if yt_cookies_path:
            error_logger.info(f"🍪 Using YouTube cookies from {yt_cookies_path}")
        else:
            error_logger.info(
                "⚠️ No YouTube cookies file found. Age-restricted videos will fail."
            )

        cookies_args = ["--cookies", yt_cookies_path] if yt_cookies_path else []

        # Strategies ordered by reliability:
        # yt-dlp's default client selection tracks YouTube changes and gets
        # proper audio-only formats. iOS/web_safari now need a GVS PO token and
        # only return thumbnails without one, so they are not tried.
        # Android still yields a muxed low-quality format when SABR hides the rest.
        # HLS is a fallback when HTTPS formats get 403.
        strategies = [
            {
                "name": "Default (bestaudio)",
                "format": "bestaudio/best",
                "args": [],
            },
            {
                "name": "Android client (bestaudio)",
                "format": "bestaudio/best",
                "args": ["--extractor-args", "youtube:player_client=android"],
            },
            {
                "name": "HLS stream (extract audio)",
                "format": "best[protocol=m3u8_native]/best[protocol=m3u8]",
                "args": [],
            },
        ]

        last_error = ""
        for i, strategy in enumerate(strategies, 1):
            error_logger.info(f"📋 Strategy {i}/{len(strategies)}: {strategy['name']}")

            # Build yt-dlp command for audio extraction with metadata
            cmd = [
                self.yt_dlp_path,
                url,
                "-f",
                strategy["format"],
                "-x",  # Extract audio
                "--audio-format",
                "mp3",
                "--audio-quality",
                "0",  # Best quality
                "-o",
                output_template,
                "--embed-metadata",  # Preserve/embed metadata tags
                "--embed-thumbnail",  # Embed album art
                "--add-metadata",  # Add metadata to file
                "--no-check-certificate",
                "--geo-bypass",
                "--no-playlist",
                "--socket-timeout",
                "30",
                "--retries",
                "3",
                "--print",
                "after_move:%(.{id,artist,track,title,uploader,duration,webpage_url})j",
                "--print",
                "after_move:filepath",
            ]

            # Add cookies if available
            if cookies_args:
                cmd.extend(cookies_args)

            # Add strategy-specific args
            if strategy["args"]:
                cmd.extend(strategy["args"])

            try:
                returncode, stdout, stderr = await self._run_yt_dlp_subprocess(
                    cmd, env, timeout=180.0
                )

                lines = (
                    [l for l in stdout.decode().strip().split("\n") if l.strip()]
                    if stdout
                    else []
                )
                output_path = lines[-1] if lines else None
                meta = {}
                for line in lines[:-1]:
                    try:
                        meta = json.loads(line)
                        break
                    except Exception:
                        pass

                if returncode == 0 and output_path and os.path.exists(output_path):
                    file_size = os.path.getsize(output_path)
                    error_logger.info(
                        f"   ✅ Strategy '{strategy['name']}' succeeded! Downloaded {file_size} bytes"
                    )

                    display_title, performer, webpage_url = self._compose_display_title(
                        meta
                    )
                    video_id = meta.get("id") or ""
                    webpage_url = webpage_url or url
                    return output_path, display_title, performer, webpage_url, video_id
                else:
                    stderr_text = stderr.decode()
                    error_logger.warning(
                        f"   ❌ Strategy '{strategy['name']}' failed (code {returncode})"
                    )
                    if stderr_text:
                        error_logger.warning(f"   Error: {stderr_text[:200]}...")
                    last_error = self._last_yt_dlp_error(stderr_text) or (
                        f"exit code {returncode}"
                    )

            except asyncio.TimeoutError:
                error_logger.warning(f"   ⏰ Strategy '{strategy['name']}' timed out")
                last_error = "timed out"
            except Exception as e:
                error_logger.error(f"   ❌ Strategy '{strategy['name']}' error: {e}")
                last_error = str(e)

        hint = ""
        if last_error and "confirm your age" in last_error and not yt_cookies_path:
            hint = " [age-restricted: add data/youtube_cookies.txt or YOUTUBE_COOKIES_FILE]"
        error_logger.error(
            f"❌ All YouTube Music strategies failed for {url}"
            f" (last error: {last_error or 'unknown'}){hint}"
        )
        return None, None, None, None, None

    async def resolve_streaming_url(
        self, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Extract track title, artist, and duration from a streaming platform URL.

        Uses platform-specific HTTP APIs (not yt-dlp, which refuses DRM-protected sites).

        Returns:
            (title, artist, duration_s) tuple, or (None, None, None) on failure.
        """
        general_logger.info(f"Resolving streaming URL metadata: {url}")

        try:
            async with aiohttp.ClientSession() as session:
                resolved_url = await self.normalize_music_platform_url(
                    url, session=session
                )
                url_lower = resolved_url.lower()
                if "deezer.com" in url_lower:
                    return await self._resolve_deezer(session, resolved_url)
                elif "spotify.com" in url_lower:
                    return await self._resolve_spotify(session, resolved_url)
                elif "music.apple.com" in url_lower:
                    return await self._resolve_apple_music(session, resolved_url)
                elif self._is_shazam_url(resolved_url):
                    return await self._resolve_shazam(session, resolved_url)
        except Exception as e:
            error_logger.error(f"resolve_streaming_url error for {url}: {e}")

        return None, None, None

    def _is_music_platform_url(self, url: str) -> bool:
        """Check whether URL points to a supported music platform."""
        from modules.const import MusicPlatforms

        hostname = (urlparse(url).hostname or "").lower()
        if not hostname:
            return False

        return any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in MusicPlatforms.PLATFORM_DOMAINS
        )

    @staticmethod
    def _file_is_image(path: str) -> bool:
        """Detect image files by magic bytes, regardless of extension."""
        try:
            with open(path, "rb") as f:
                header = f.read(12)
            return (
                header[:3] == b"\xff\xd8\xff"  # JPEG
                or header[:8] == b"\x89PNG\r\n\x1a\n"  # PNG
                or (header[:4] == b"RIFF" and header[8:12] == b"WEBP")  # WebP
                or header[:3] == b"GIF"  # GIF
            )
        except Exception:
            return path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif"))

    @staticmethod
    def _extract_meta_tag_content(
        html_text: str, attr: str, value: str
    ) -> Optional[str]:
        """Extract meta tag content by attribute/value pair."""
        patterns = [
            rf'<meta[^>]+{attr}=["\']{re.escape(value)}["\'][^>]+content=["\']([^"\']+)["\']',
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+{attr}=["\']{re.escape(value)}["\']',
        ]
        for pattern in patterns:
            match = re.search(pattern, html_text, flags=re.IGNORECASE)
            if match:
                return html_lib.unescape(match.group(1)).strip()
        return None

    @staticmethod
    def _extract_spotify_artist_from_description(description: str) -> Optional[str]:
        """Extract artist from Spotify description style metadata."""
        _, artist = VideoDownloader._extract_spotify_title_artist_from_description(
            description
        )
        return artist

    @staticmethod
    def _extract_spotify_title_artist_from_description(
        description: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Extract track title and artist from Spotify description style metadata."""
        normalized = html_lib.unescape(description).strip()
        if not normalized:
            return None, None

        # Example: "Listen to <track> on Spotify. Song · Artist · 2025"
        listen_match = re.search(
            r"Listen to\s+(.+?)\s+on Spotify\.\s*Song\s*[·•]\s*([^·•]+)",
            normalized,
            flags=re.IGNORECASE,
        )
        if listen_match:
            return listen_match.group(1).strip(), listen_match.group(2).strip()

        track_song_match = re.search(
            r"^(.+?)\s*[·•]\s*Song\s*[·•]\s*([^·•]+)", normalized, flags=re.IGNORECASE
        )
        if track_song_match:
            return track_song_match.group(1).strip(), track_song_match.group(2).strip()

        song_match = re.search(
            r"\bSong\s*[·•]\s*([^·•]+)", normalized, flags=re.IGNORECASE
        )
        if song_match:
            return None, song_match.group(1).strip()

        parts = [p.strip() for p in re.split(r"\s*[·•]\s*", normalized) if p.strip()]
        if len(parts) >= 2:
            # For "Track · Artist" or "... Song · Artist ..."
            if parts[0].lower() not in {"song", "album", "single", "ep", "playlist"}:
                return parts[0], parts[1]
            if len(parts) >= 3:
                return parts[0], parts[2]
        return None, None

    @staticmethod
    def _normalize_spotify_title(title: Optional[str]) -> Optional[str]:
        """Normalize Spotify title text from HTML/oEmbed sources."""
        if not title:
            return None

        normalized = html_lib.unescape(title).strip()
        if not normalized:
            return None

        normalized = re.sub(r"\s*\|\s*Spotify\s*$", "", normalized, flags=re.IGNORECASE)
        normalized = re.sub(
            r"\s*-\s*song and lyrics by .*$", "", normalized, flags=re.IGNORECASE
        )
        listen_match = re.match(
            r"Listen to\s+(.+?)\s+on Spotify\.?$", normalized, flags=re.IGNORECASE
        )
        if listen_match:
            normalized = listen_match.group(1).strip()
        return normalized

    @staticmethod
    def _is_generic_spotify_title(title: Optional[str]) -> bool:
        """Detect non-track generic Spotify page titles."""
        if not title:
            return False

        normalized = title.strip().casefold()
        if not normalized:
            return False
        if normalized == "spotify":
            return True
        if normalized.startswith("spotify - web player"):
            return True
        if normalized in {
            "spotify - web player: music for everyone",
            "open.spotify.com",
        }:
            return True
        return False

    @staticmethod
    def _extract_spotify_track_id(url: str) -> Optional[str]:
        """Extract Spotify track ID from URL."""
        match = re.search(r"spotify\.com/track/([A-Za-z0-9]+)", url)
        if not match:
            return None
        return match.group(1)

    def _extract_artist_from_json_node(self, node: Any) -> Optional[str]:
        """Recursively extract artist name from JSON-LD node."""
        if isinstance(node, dict):
            for key in ("byArtist", "artist", "creator", "author"):
                artist_data = node.get(key)
                if isinstance(artist_data, dict):
                    name = artist_data.get("name")
                    if isinstance(name, str) and name.strip():
                        return name.strip()
                elif isinstance(artist_data, list):
                    for item in artist_data:
                        if isinstance(item, dict):
                            name = item.get("name")
                            if isinstance(name, str) and name.strip():
                                return name.strip()

            for value in node.values():
                candidate = self._extract_artist_from_json_node(value)
                if candidate:
                    return candidate
        elif isinstance(node, list):
            for item in node:
                candidate = self._extract_artist_from_json_node(item)
                if candidate:
                    return candidate
        return None

    def _extract_spotify_artist_from_json_ld(self, html_text: str) -> Optional[str]:
        """Extract artist name from Spotify JSON-LD blocks."""
        _, artist = self._extract_spotify_title_artist_from_json_ld(html_text)
        return artist

    def _extract_spotify_title_artist_from_json_node(
        self, node: Any
    ) -> Tuple[Optional[str], Optional[str]]:
        """Recursively extract title/artist pair from JSON-LD node."""
        if isinstance(node, dict):
            name = node.get("name")
            has_artist_fields = any(
                key in node for key in ("byArtist", "artist", "creator", "author")
            )
            if isinstance(name, str) and name.strip() and has_artist_fields:
                candidate_title = self._normalize_spotify_title(name)
                candidate_artist = self._extract_artist_from_json_node(node)
                if candidate_title and candidate_artist:
                    return candidate_title, candidate_artist

            for value in node.values():
                title, artist = self._extract_spotify_title_artist_from_json_node(value)
                if title or artist:
                    return title, artist
        elif isinstance(node, list):
            for item in node:
                title, artist = self._extract_spotify_title_artist_from_json_node(item)
                if title or artist:
                    return title, artist
        return None, None

    def _extract_spotify_title_artist_from_json_ld(
        self, html_text: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Extract title and artist from Spotify JSON-LD blocks."""
        script_blocks = re.findall(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        for block in script_blocks:
            payload_text = block.strip()
            if not payload_text:
                continue
            try:
                payload = json.loads(payload_text)
            except Exception:
                continue
            title, artist = self._extract_spotify_title_artist_from_json_node(payload)
            if title or artist:
                return title, artist
        return None, None

    def _extract_music_url_from_text(self, value: str) -> Optional[str]:
        """Extract a supported music URL from plain or encoded text."""
        candidate = value.strip().strip('"').strip("'")
        if not candidate:
            return None

        for _ in range(3):
            parsed = urlparse(candidate)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.netloc
                and self._is_music_platform_url(candidate)
            ):
                return candidate

            decoded = unquote(candidate)
            if decoded == candidate:
                break
            candidate = decoded

        url_match = re.search(r'https?://[^\s<>"\']+', candidate)
        if url_match:
            embedded_url = url_match.group(0).rstrip(").,;")
            if self._is_music_platform_url(embedded_url):
                return embedded_url
        return None

    def _extract_music_url_from_json_payload(self, payload: Any) -> Optional[str]:
        """Recursively extract a supported music URL from decoded JSON payload."""
        if isinstance(payload, str):
            return self._extract_music_url_from_text(payload)
        if isinstance(payload, dict):
            for value in payload.values():
                candidate = self._extract_music_url_from_json_payload(value)
                if candidate:
                    return candidate
        elif isinstance(payload, list):
            for item in payload:
                candidate = self._extract_music_url_from_json_payload(item)
                if candidate:
                    return candidate
        return None

    def _extract_music_url_from_cd_param(self, cd_value: str) -> Optional[str]:
        """Decode ffm.to style `cd` payload and extract destination music URL."""
        try:
            padded = cd_value + ("=" * (-len(cd_value) % 4))
            decoded = base64.urlsafe_b64decode(padded.encode("utf-8")).decode(
                "utf-8", errors="ignore"
            )
        except Exception:
            return None

        candidate = self._extract_music_url_from_text(decoded)
        if candidate:
            return candidate

        try:
            payload = json.loads(decoded)
        except Exception:
            return None
        return self._extract_music_url_from_json_payload(payload)

    async def normalize_music_platform_url(
        self, url: str, session: Optional[aiohttp.ClientSession] = None
    ) -> str:
        """Resolve wrapped links to direct platform URLs (Spotify/Deezer/Apple/SoundCloud)."""
        candidate = url.strip()
        if self._is_music_platform_url(candidate):
            return candidate

        parsed = urlparse(candidate)
        query_params = parse_qs(parsed.query)

        # Most wrappers place destination URLs in one of these fields.
        direct_keys = (
            "url",
            "u",
            "dest",
            "desturl",
            "dest_url",
            "destination",
            "destination_url",
            "target",
            "target_url",
            "href",
            "link",
        )

        for key in direct_keys:
            for value in query_params.get(key, []):
                extracted = self._extract_music_url_from_text(value)
                if extracted:
                    general_logger.info(
                        f"Resolved wrapped music URL: {candidate} -> {extracted}"
                    )
                    return extracted

        for cd_value in query_params.get("cd", []):
            extracted = self._extract_music_url_from_cd_param(cd_value)
            if extracted:
                general_logger.info(
                    f"Resolved ffm wrapped music URL: {candidate} -> {extracted}"
                )
                return extracted

        for values in query_params.values():
            for value in values:
                extracted = self._extract_music_url_from_text(value)
                if extracted:
                    general_logger.info(
                        f"Resolved wrapped music URL: {candidate} -> {extracted}"
                    )
                    return extracted

        hostname = (parsed.hostname or "").lower()
        should_follow_redirects = bool(parsed.query) or hostname in {
            "ffm.to",
            "api.ffm.to",
            "smarturl.it",
            "lnk.to",
            "bit.ly",
            "t.co",
        }
        if parsed.scheme not in {"http", "https"} or not should_follow_redirects:
            return candidate

        owns_session = session is None
        http_session = session
        if owns_session:
            http_session = aiohttp.ClientSession()

        try:
            if not http_session:
                return candidate
            async with http_session.get(
                candidate,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as response:
                final_url = str(response.url)
                if self._is_music_platform_url(final_url):
                    general_logger.info(
                        f"Resolved redirected music URL: {candidate} -> {final_url}"
                    )
                    return final_url
        except Exception as e:
            general_logger.warning(
                f"Failed to resolve wrapped music URL {candidate}: {e}"
            )
        finally:
            if owns_session and http_session:
                await http_session.close()

        return candidate

    async def _resolve_deezer(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Deezer track metadata via Deezer public API."""
        try:
            async with session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                final_url = str(response.url)
        except Exception as e:
            general_logger.warning(f"Failed to follow Deezer redirect for {url}: {e}")
            final_url = url

        collection_match = re.search(
            r"deezer\.com/(?:\w{2}/)?(album|playlist)/(\d+)", final_url
        )
        if collection_match:
            return await self._resolve_deezer_collection(
                session, collection_match.group(1), collection_match.group(2)
            )

        match = re.search(r"deezer\.com/(?:\w{2}/)?track/(\d+)", final_url)
        if not match:
            general_logger.warning(
                f"Could not extract Deezer track ID from {final_url}"
            )
            return None, None, None

        track_id = match.group(1)
        try:
            async with session.get(
                f"https://api.deezer.com/track/{track_id}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    title = data.get("title")
                    artist = data.get("artist", {}).get("name")
                    duration_s = data.get("duration")
                    general_logger.info(
                        f"Deezer resolved: '{artist} - {title}' ({duration_s}s)"
                    )
                    return (
                        title,
                        artist,
                        duration_s if isinstance(duration_s, int) else None,
                    )
                else:
                    general_logger.warning(
                        f"Deezer API returned {response.status} for track {track_id}"
                    )
        except Exception as e:
            general_logger.warning(f"Deezer API call failed for track {track_id}: {e}")

        return None, None, None

    async def _resolve_deezer_collection(
        self, session: aiohttp.ClientSession, kind: str, collection_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve a Deezer album/playlist to its most popular track (by Deezer rank)."""
        try:
            async with session.get(
                f"https://api.deezer.com/{kind}/{collection_id}/tracks",
                params={"limit": 100},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    general_logger.warning(
                        f"Deezer API returned {response.status} for {kind} {collection_id}"
                    )
                    return None, None, None
                data = await response.json()
        except Exception as e:
            general_logger.warning(
                f"Deezer API call failed for {kind} {collection_id}: {e}"
            )
            return None, None, None

        tracks = [
            t
            for t in (data.get("data") or [])
            if isinstance(t, dict) and t.get("title") and t.get("readable", True)
        ]
        if not tracks:
            general_logger.warning(f"Deezer {kind} {collection_id} has no tracks")
            return None, None, None

        top = max(
            tracks, key=lambda t: t.get("rank") if isinstance(t.get("rank"), int) else 0
        )
        title = top.get("title")
        artist = (top.get("artist") or {}).get("name")
        duration_s = top.get("duration")
        general_logger.info(
            f"Deezer {kind} {collection_id}: picked most popular track "
            f"'{artist} - {title}' (rank {top.get('rank')}) of {len(tracks)}"
        )
        return title, artist, duration_s if isinstance(duration_s, int) else None

    async def _fetch_spotify_embed_entity(
        self, session: aiohttp.ClientSession, kind: str, entity_id: str
    ) -> Optional[Dict[str, Any]]:
        """Fetch the entity JSON from a Spotify embed page (__NEXT_DATA__ blob)."""
        embed_url = f"https://open.spotify.com/embed/{kind}/{entity_id}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html",
        }
        async with session.get(
            embed_url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                return None
            html_text = await response.text()

        match = re.search(
            r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>\s*(\{.*?\})\s*</script>',
            html_text,
            re.DOTALL,
        )
        if not match:
            return None

        data = json.loads(match.group(1))
        entity = (
            data.get("props", {})
            .get("pageProps", {})
            .get("state", {})
            .get("data", {})
            .get("entity", {})
        )
        return entity or None

    @staticmethod
    def _normalize_track_title_for_match(title: str) -> str:
        """Lowercase and strip bracketed suffixes / punctuation for cross-platform matching."""
        title = re.sub(r"[\(\[].*?[\)\]]", "", title.casefold())
        title = re.split(r"\s+-\s+", title)[0]
        return re.sub(r"[^\w]+", "", title)

    async def _deezer_track_ranks_for_album(
        self, session: aiohttp.ClientSession, album_title: str, artist: Optional[str]
    ) -> Dict[str, int]:
        """Look up the matching Deezer album and return {normalized title: rank}."""
        query = f"{artist} {album_title}" if artist else album_title
        try:
            async with session.get(
                "https://api.deezer.com/search/album",
                params={"q": query, "limit": 10},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return {}
                albums = (await response.json()).get("data") or []

            wanted_title = self._normalize_track_title_for_match(album_title)
            wanted_artist = (artist or "").split(",")[0].strip().casefold()
            album_id = None
            for album in albums:
                if (
                    self._normalize_track_title_for_match(album.get("title") or "")
                    != wanted_title
                ):
                    continue
                album_artist = (
                    (album.get("artist") or {}).get("name") or ""
                ).casefold()
                if wanted_artist and wanted_artist not in album_artist:
                    continue
                album_id = album.get("id")
                break
            if not album_id:
                return {}

            async with session.get(
                f"https://api.deezer.com/album/{album_id}/tracks",
                params={"limit": 100},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return {}
                tracks = (await response.json()).get("data") or []
        except Exception as e:
            general_logger.warning(f"Deezer rank lookup failed for '{query}': {e}")
            return {}

        ranks: Dict[str, int] = {}
        for t in tracks:
            if (
                isinstance(t, dict)
                and t.get("title")
                and isinstance(t.get("rank"), int)
            ):
                key = self._normalize_track_title_for_match(t["title"])
                ranks[key] = max(ranks.get(key, 0), t["rank"])
        return ranks

    async def _resolve_spotify_collection(
        self, session: aiohttp.ClientSession, kind: str, collection_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve a Spotify album/playlist to one track.

        Albums: most popular track (popularity borrowed from Deezer rank), else random.
        Playlists: random track (the embed page exposes no popularity).
        """
        try:
            entity = await self._fetch_spotify_embed_entity(
                session, kind, collection_id
            )
        except Exception as e:
            general_logger.warning(
                f"Spotify embed fetch failed for {kind} {collection_id}: {e}"
            )
            return None, None, None
        if not entity:
            return None, None, None

        tracks = [
            t
            for t in (entity.get("trackList") or [])
            if isinstance(t, dict) and t.get("title") and t.get("isPlayable", True)
        ]
        if not tracks:
            general_logger.warning(f"Spotify {kind} {collection_id} has no tracks")
            return None, None, None

        chosen = None
        how = "random"
        if kind == "album" and entity.get("name"):
            ranks = await self._deezer_track_ranks_for_album(
                session, entity["name"], entity.get("subtitle")
            )
            ranked = [
                (ranks[key], t)
                for t in tracks
                if (key := self._normalize_track_title_for_match(t["title"])) in ranks
            ]
            if ranked:
                chosen = max(ranked, key=lambda pair: pair[0])[1]
                how = "most popular (Deezer rank)"
        if chosen is None:
            chosen = random.choice(tracks)

        title = self._normalize_spotify_title(chosen.get("title"))
        artist = chosen.get("subtitle") or entity.get("subtitle")
        duration_ms = chosen.get("duration")
        duration_s = duration_ms // 1000 if isinstance(duration_ms, int) else None
        general_logger.info(
            f"Spotify {kind} {collection_id}: picked {how} track "
            f"'{artist} - {title}' of {len(tracks)}"
        )
        return title, artist, duration_s

    async def _resolve_spotify_via_embed(
        self, session: aiohttp.ClientSession, track_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Spotify track metadata from the embed page __NEXT_DATA__ JSON blob."""
        try:
            entity = await self._fetch_spotify_embed_entity(session, "track", track_id)
            if not entity:
                return None, None, None

            title = self._normalize_spotify_title(entity.get("name"))
            if not title:
                return None, None, None

            artists_raw = entity.get("artists") or []
            if isinstance(artists_raw, dict):
                artists_raw = artists_raw.get("items", [])
            artist_names = []
            for a in artists_raw:
                if not isinstance(a, dict):
                    continue
                name = a.get("name") or a.get("profile", {}).get("name") or ""
                name = name.strip()
                if name:
                    artist_names.append(name)
            artist = ", ".join(artist_names) if artist_names else None

            duration_raw = entity.get("duration")
            if isinstance(duration_raw, int):
                duration_s = duration_raw // 1000
            elif isinstance(duration_raw, dict):
                duration_ms = duration_raw.get("totalMilliseconds") or duration_raw.get(
                    "milliseconds"
                )
                duration_s = (
                    duration_ms // 1000 if isinstance(duration_ms, int) else None
                )
            else:
                duration_s = None

            general_logger.info(
                f"Spotify resolved via embed: '{artist} - {title}' ({duration_s}s)"
            )
            return title, artist, duration_s
        except Exception as e:
            general_logger.warning(
                f"Spotify embed fallback failed for track {track_id}: {e}"
            )
            return None, None, None

    async def _resolve_spotify(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Spotify track metadata via oEmbed with robust HTML/JSON-LD fallback."""
        collection_match = re.search(
            r"spotify\.com/(?:intl-[\w-]+/)?(album|playlist)/([A-Za-z0-9]+)", url
        )
        if collection_match:
            return await self._resolve_spotify_collection(
                session, collection_match.group(1), collection_match.group(2)
            )

        api_title, api_artist, api_duration = (
            await self._resolve_spotify_track_via_open_api(session, url)
        )
        if api_title:
            general_logger.info(
                f"Spotify resolved via Web API: '{api_artist} - {api_title}' ({api_duration}s)"
            )
            return api_title, api_artist, api_duration

        # Try embed page __NEXT_DATA__ before falling back to brittle HTML scraping
        track_id = self._extract_spotify_track_id(url)
        if track_id:
            embed_title, embed_artist, embed_duration = (
                await self._resolve_spotify_via_embed(session, track_id)
            )
            if embed_title:
                return embed_title, embed_artist, embed_duration

        oembed_title: Optional[str] = None
        oembed_artist: Optional[str] = None
        try:
            async with session.get(
                f"https://open.spotify.com/oembed?url={url}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    oembed_title = self._normalize_spotify_title(data.get("title"))
                    oembed_artist = data.get("author_name")
                    if oembed_title:
                        general_logger.info(
                            f"Spotify oEmbed candidate: '{oembed_artist} - {oembed_title}'"
                        )
                else:
                    general_logger.warning(
                        f"Spotify oEmbed returned {response.status} for {url}"
                    )
        except Exception as e:
            general_logger.warning(f"Spotify oEmbed failed for {url}: {e}")

        scraped_title, scraped_artist = await self._scrape_spotify_metadata(
            session, url
        )
        if scraped_title:
            if oembed_title and oembed_title.casefold() != scraped_title.casefold():
                general_logger.warning(
                    "Spotify metadata mismatch (oEmbed vs scrape): "
                    f"oEmbed='{oembed_artist} - {oembed_title}' "
                    f"scrape='{scraped_artist} - {scraped_title}'. Preferring scrape."
                )
            artist = scraped_artist or oembed_artist
            general_logger.info(
                f"Spotify resolved via HTML fallback: '{artist} - {scraped_title}'"
            )
            return scraped_title, artist, None

        if oembed_title:
            general_logger.info(
                f"Spotify resolved via oEmbed fallback: '{oembed_artist} - {oembed_title}'"
            )
            return oembed_title, oembed_artist, None
        return None, None, None

    async def _resolve_spotify_track_via_open_api(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Spotify track metadata via Spotify Web API using public web player token."""
        track_id = self._extract_spotify_track_id(url)
        if not track_id:
            return None, None, None

        token_url = "https://open.spotify.com/get_access_token?reason=transport&productType=web_player"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        }
        access_token = None
        try:
            async with session.get(
                token_url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    general_logger.warning(
                        f"Spotify token endpoint returned {response.status} for track {track_id}"
                    )
                    return None, None, None
                token_data = await response.json(content_type=None)
                access_token = token_data.get("accessToken")
        except Exception as e:
            general_logger.warning(
                f"Spotify token request failed for track {track_id}: {e}"
            )
            return None, None, None

        if not access_token:
            general_logger.warning(f"Spotify token missing for track {track_id}")
            return None, None, None

        track_url = f"https://api.spotify.com/v1/tracks/{track_id}"
        api_headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        try:
            async with session.get(
                track_url,
                headers=api_headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    general_logger.warning(
                        f"Spotify track API returned {response.status} for track {track_id}"
                    )
                    return None, None, None
                data = await response.json(content_type=None)
                title = self._normalize_spotify_title(data.get("name"))
                artists = data.get("artists") or []
                artist_names = [
                    artist.get("name", "").strip()
                    for artist in artists
                    if isinstance(artist, dict) and artist.get("name")
                ]
                performer = ", ".join(artist_names) if artist_names else None
                duration_ms = data.get("duration_ms")
                duration_s = (
                    duration_ms // 1000 if isinstance(duration_ms, int) else None
                )
                if title:
                    return title, performer, duration_s
        except Exception as e:
            general_logger.warning(
                f"Spotify track API request failed for track {track_id}: {e}"
            )
        return None, None, None

    async def _scrape_spotify_metadata(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Scrape Spotify title/artist from page metadata and JSON-LD."""
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
            async with session.get(
                url,
                headers=headers,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    general_logger.warning(
                        f"Spotify page fetch returned {response.status} for {url}"
                    )
                    return None, None

                html_text = await response.text()
                title = self._extract_meta_tag_content(
                    html_text, "property", "og:title"
                )
                if not title:
                    title = self._extract_meta_tag_content(
                        html_text, "name", "twitter:title"
                    )
                title = self._normalize_spotify_title(title)
                if self._is_generic_spotify_title(title):
                    title = None

                description = self._extract_meta_tag_content(
                    html_text, "property", "og:description"
                )
                if not description:
                    description = self._extract_meta_tag_content(
                        html_text, "name", "description"
                    )

                desc_title, desc_artist = (
                    self._extract_spotify_title_artist_from_description(
                        description or ""
                    )
                )
                if not title and desc_title:
                    title = self._normalize_spotify_title(desc_title)
                artist = desc_artist
                jsonld_title, jsonld_artist = (
                    self._extract_spotify_title_artist_from_json_ld(html_text)
                )
                if not artist and jsonld_artist:
                    artist = jsonld_artist
                if not title and jsonld_title:
                    title = self._normalize_spotify_title(jsonld_title)

                if not artist:
                    # Legacy fallback regex from older Spotify HTML layouts.
                    match = re.search(
                        r'<meta name="description" content="[^"]+\. Song · ([^·"]+)',
                        html_text,
                    )
                    if match:
                        artist = match.group(1).strip()
        except Exception as e:
            general_logger.warning(f"Could not scrape Spotify metadata for {url}: {e}")
            return None, None
        return title, artist

    async def _resolve_apple_music(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Apple Music track metadata via oEmbed or og:title scraping."""
        try:
            async with session.get(
                f"https://music.apple.com/oembed?url={url}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    title = data.get("title")
                    if title:
                        general_logger.info(f"Apple Music resolved (oEmbed): '{title}'")
                        return title, None, None
        except Exception:
            pass

        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
            async with session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status == 200:
                    html = await response.text()
                    m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
                    if m:
                        og_title = m.group(1).strip()
                        # Apple Music og:title is often "Song - Artist"
                        parts = og_title.rsplit(" - ", 1)
                        if len(parts) == 2:
                            general_logger.info(
                                f"Apple Music resolved (scraped): '{parts[1]} - {parts[0]}'"
                            )
                            return parts[0], parts[1], None
                        general_logger.info(
                            f"Apple Music resolved (scraped title only): '{og_title}'"
                        )
                        return og_title, None, None
        except Exception as e:
            general_logger.warning(f"Apple Music scraping failed for {url}: {e}")

        return None, None, None

    @staticmethod
    def _is_shazam_url(url: str) -> bool:
        from modules.const import MusicPlatforms

        hostname = (urlparse(url).hostname or "").lower()
        return hostname == MusicPlatforms.SHAZAM_DOMAIN or hostname.endswith(
            f".{MusicPlatforms.SHAZAM_DOMAIN}"
        )

    @staticmethod
    def _is_shazam_track_url(url: str) -> bool:
        return bool(re.search(r"/(track|song)/\d+", urlparse(url).path))

    async def _lookup_itunes_track(
        self, session: aiohttp.ClientSession, adam_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Look up a track by Apple Music (adam) id via the public iTunes API."""
        try:
            async with session.get(
                "https://itunes.apple.com/lookup",
                params={"id": adam_id, "entity": "song"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return None, None, None
                data = await response.json(content_type=None)
        except Exception as e:
            general_logger.warning(f"iTunes lookup failed for {adam_id}: {e}")
            return None, None, None

        for item in data.get("results") or []:
            title = item.get("trackName")
            if item.get("wrapperType") == "track" and title:
                duration_ms = item.get("trackTimeMillis")
                duration_s = int(duration_ms / 1000) if duration_ms else None
                return title, item.get("artistName"), duration_s
        return None, None, None

    async def _resolve_shazam(
        self, session: aiohttp.ClientSession, url: str
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        """Resolve Shazam track metadata.

        The shazam.com HTML is not usable: it serves the same cached page for
        every track id, so scraping it yields the wrong song. Use the JSON
        discovery API for /track/<shazam id> links and the iTunes lookup for
        /song/<apple music id> links.
        """
        match = re.search(r"/(track|song)/(\d+)", urlparse(url).path)
        if not match:
            general_logger.warning(f"Unrecognised Shazam URL: {url}")
            return None, None, None
        kind, item_id = match.groups()

        if kind == "song":
            title, artist, duration_s = await self._lookup_itunes_track(
                session, item_id
            )
            if title:
                general_logger.info(f"Shazam resolved (iTunes): '{artist} - {title}'")
            return title, artist, duration_s

        try:
            async with session.get(
                f"https://amp.shazam.com/discovery/v5/en/US/web/-/track/{item_id}",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                # Unknown track ids come back as 204 with an empty body.
                if response.status != 200:
                    general_logger.warning(
                        f"Shazam API returned {response.status} for {url}"
                    )
                    return None, None, None
                data = await response.json(content_type=None)
        except Exception as e:
            general_logger.warning(f"Shazam API request failed for {url}: {e}")
            return None, None, None

        title = data.get("title")
        artist = data.get("subtitle")
        if not title:
            return None, None, None

        # Shazam has no track length; the linked Apple Music id does, and a
        # duration makes the YouTube match far more reliable.
        duration_s = None
        adam_id = next(
            (
                action.get("id")
                for action in (data.get("hub") or {}).get("actions") or []
                if action.get("type") == "applemusicplay" and action.get("id")
            ),
            None,
        )
        if adam_id:
            _, _, duration_s = await self._lookup_itunes_track(session, adam_id)

        general_logger.info(f"Shazam resolved: '{artist} - {title}'")
        return title, artist, duration_s

    @staticmethod
    def _pick_best_youtube_candidate(
        candidates: list,
        expected_title: str,
        expected_artist: Optional[str],
        expected_duration_s: Optional[int],
    ) -> Optional[dict]:
        """Score YouTube search candidates and return the best match.

        Returns None when the best candidate fails both the duration AND artist checks —
        indicating we cannot reliably identify the correct track.
        """
        import unicodedata

        def _norm(s: str) -> str:
            s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
            return re.sub(r"[^a-z0-9 ]", " ", s.lower())

        def _tokens(s: str) -> set:
            return set(_norm(s).split())

        def _strip_noise(s: str) -> str:
            return re.sub(
                r"\b(official\s*(music\s*)?video|official\s*audio|official\s*lyric\s*video|"
                r"lyrics|lyric\s*video|audio|hd|hq|4k|feat\.?|ft\.?|extended\s*mix|"
                r"radio\s*edit|remaster(?:ed)?|re-?upload)\b",
                "",
                s,
                flags=re.IGNORECASE,
            ).strip()

        def _artist_tokens(artist_str: str) -> set:
            parts = re.split(
                r"[,&]|\bfeat\.?\b|\bft\.?\b|\bx\b|×", artist_str, flags=re.IGNORECASE
            )
            result: set = set()
            for part in parts:
                result.update(_tokens(part.strip()))
            return result

        title_tokens = _tokens(_strip_noise(expected_title))
        artist_tokens = _artist_tokens(expected_artist) if expected_artist else set()

        best_score = -999
        best_candidate: Optional[dict] = None
        best_duration_miss: Optional[int] = None
        best_artist_overlap = False

        for cand in candidates:
            score = 0

            cand_duration = cand.get("duration")
            duration_miss: Optional[int] = None
            if expected_duration_s and isinstance(cand_duration, (int, float)):
                duration_miss = abs(int(cand_duration) - expected_duration_s)
                if duration_miss <= 3:
                    score += 40
                elif duration_miss <= 10:
                    score += 10
                elif duration_miss <= 15:
                    score -= 10
                else:
                    score -= 40

            cand_artist_str = " ".join(
                filter(
                    None,
                    [
                        cand.get("artist") or "",
                        cand.get("uploader") or "",
                        cand.get("channel") or "",
                    ],
                )
            )
            cand_artist_tokens = _tokens(cand_artist_str)
            artist_overlap = (
                bool(artist_tokens & cand_artist_tokens) if artist_tokens else False
            )
            if artist_overlap:
                score += 30

            uploader = cand.get("uploader") or ""
            if uploader.endswith(" - Topic"):
                score += 15

            cand_title_str = cand.get("track") or cand.get("title") or ""
            cand_title_tokens = _tokens(_strip_noise(cand_title_str))
            if title_tokens and cand_title_tokens:
                overlap = len(title_tokens & cand_title_tokens)
                union = len(title_tokens | cand_title_tokens)
                jaccard = overlap / union if union > 0 else 0
                score += int(jaccard * 20)

            if score > best_score:
                best_score = score
                best_candidate = cand
                best_duration_miss = duration_miss
                best_artist_overlap = artist_overlap

        if best_candidate is None:
            return None

        # Reject when both duration AND artist clearly miss (only when we have expected values)
        if (
            artist_tokens
            and expected_duration_s
            and best_duration_miss is not None
            and best_duration_miss > 15
            and not best_artist_overlap
        ):
            general_logger.warning(
                f"Low-confidence: best candidate '{best_candidate.get('title')}' "
                f"duration_miss={best_duration_miss}s, no artist overlap "
                f"(expected_artist='{expected_artist}')"
            )
            return None

        return best_candidate

    async def _download_youtube_by_url(
        self, url_or_query: str
    ) -> Tuple[
        Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]
    ]:
        """Download a track from a direct YouTube URL or ytsearchN: query.

        Returns:
            (filename, display_title, performer, webpage_url, video_id) or 5-tuple of None
        """
        service_result = await self._download_audio_from_service(url_or_query)
        if service_result[0]:
            return service_result

        os.makedirs(MUSIC_DIR, exist_ok=True)
        output_template = os.path.join(MUSIC_DIR, "%(title)s.%(ext)s")

        env = os.environ.copy()
        deno_path = os.path.expanduser("~/.deno/bin")
        if os.path.exists(deno_path):
            env["PATH"] = f"{deno_path}:{env.get('PATH', '')}"

        yt_cookies_path = self._youtube_cookies_path()
        cookies_args = ["--cookies", yt_cookies_path] if yt_cookies_path else []

        cmd = [
            self.yt_dlp_path,
            url_or_query,
            "-f",
            "bestaudio/best",
            "-x",
            "--audio-format",
            "mp3",
            "--audio-quality",
            "0",
            "-o",
            output_template,
            "--embed-metadata",
            "--embed-thumbnail",
            "--add-metadata",
            "--no-check-certificate",
            "--geo-bypass",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--print",
            "after_move:%(.{id,artist,track,title,uploader,duration,webpage_url})j",
            "--print",
            "after_move:filepath",
        ]
        if cookies_args:
            cmd.extend(cookies_args)

        try:
            returncode, stdout, stderr = await self._run_yt_dlp_subprocess(
                cmd, env, timeout=180.0
            )

            lines = (
                [l for l in stdout.decode().strip().split("\n") if l.strip()]
                if stdout
                else []
            )
            output_path = lines[-1] if lines else None
            meta: dict = {}
            for line in lines[:-1]:
                try:
                    meta = json.loads(line)
                    break
                except Exception:
                    pass

            if returncode == 0 and output_path and os.path.exists(output_path):
                display_title, performer, webpage_url = self._compose_display_title(
                    meta
                )
                video_id = meta.get("id") or ""
                general_logger.info(f"Track downloaded: {display_title}")
                return output_path, display_title, performer, webpage_url, video_id
            else:
                general_logger.warning(
                    f"Track download failed (code {returncode}): {stderr.decode()[:200]}"
                )
        except asyncio.TimeoutError:
            general_logger.warning(f"Track download timed out for: {url_or_query}")
        except Exception as e:
            error_logger.error(f"_download_youtube_by_url error: {e}")
        return None, None, None, None, None

    async def search_and_download_track(
        self,
        query: str,
        expected_title: Optional[str] = None,
        expected_artist: Optional[str] = None,
        expected_duration_s: Optional[int] = None,
    ) -> Tuple[
        Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]
    ]:
        """Search YouTube for a track and download it as MP3.

        When expected_title/artist/duration_s are provided, candidates are ranked and
        the best match is validated. Raises LowConfidenceMatchError when all candidates
        fail the confidence gate (duration AND artist both miss badly).

        Args:
            query: Search query, e.g. "Artist - Song Name"
            expected_title: Known track title for candidate scoring (optional)
            expected_artist: Known artist name for confidence validation (optional)
            expected_duration_s: Known track duration in seconds for confidence validation (optional)

        Returns:
            (filename, display_title, performer, webpage_url, video_id) or (None, None, None, None, None)
        """
        general_logger.info(f"Searching YouTube: {query!r}")

        rank_title = expected_title or query
        candidates = await self.fast_youtube_search(query, limit=5)

        if candidates:
            best = self._pick_best_youtube_candidate(
                candidates, rank_title, expected_artist, expected_duration_s
            )
            if best is None:
                raise LowConfidenceMatchError(
                    f"No reliable YouTube match for '{expected_artist} - {expected_title}'"
                )
            webpage_url = best.get("webpage_url") or ""
            if webpage_url:
                return await self._download_youtube_by_url(webpage_url)

        # Fallback: no candidates from fast search — use ytsearch1 directly
        general_logger.warning(
            f"fast_youtube_search returned no results for {query!r}, using ytsearch1 fallback"
        )
        return await self._download_youtube_by_url(f"ytsearch1:{query}")

    async def download_music_platform_url(self, url: str) -> Tuple[
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
    ]:
        """Download audio from a streaming platform URL.

        For SoundCloud: downloads directly via yt-dlp.
        For Spotify/Deezer/Apple Music/Shazam: resolves metadata, then searches YouTube.

        Returns:
            (filename, display_title, performer, webpage_url, video_id, error_reason)
            error_reason is None on success, or a user-facing message string on failure.
        """
        from modules.const import MusicPlatforms

        normalized_url = await self.normalize_music_platform_url(url)
        if normalized_url != url:
            general_logger.info(f"Using normalized music URL: {normalized_url}")
        url = normalized_url

        if MusicPlatforms.SOUNDCLOUD_DOMAIN in url.lower():
            general_logger.info(f"Direct SoundCloud download: {url}")
            os.makedirs(MUSIC_DIR, exist_ok=True)
            output_template = os.path.join(
                MUSIC_DIR, "%(uploader)s - %(title)s.%(ext)s"
            )

            cmd = [
                self.yt_dlp_path,
                url,
                "-f",
                "bestaudio/best",
                "-x",
                "--audio-format",
                "mp3",
                "--audio-quality",
                "0",
                "-o",
                output_template,
                "--embed-metadata",
                "--embed-thumbnail",
                "--add-metadata",
                "--no-check-certificate",
                "--no-playlist",
                "--socket-timeout",
                "30",
                "--retries",
                "3",
                "--print",
                "after_move:filepath",
            ]
            try:
                env = os.environ.copy()
                returncode, stdout, stderr = await self._run_yt_dlp_subprocess(
                    cmd, env, timeout=180.0
                )
                output_path = (
                    stdout.decode().strip().split("\n")[-1] if stdout else None
                )
                if returncode == 0 and output_path and os.path.exists(output_path):
                    title = os.path.splitext(os.path.basename(output_path))[0]
                    general_logger.info(f"SoundCloud downloaded: {title}")
                    # SoundCloud: uploader is the artist; no YouTube video_id
                    return output_path, title, None, url, "", None
                else:
                    general_logger.warning(
                        f"SoundCloud download failed: {stderr.decode()[:200]}"
                    )
            except asyncio.TimeoutError:
                general_logger.warning(f"SoundCloud download timed out: {url}")
            except Exception as e:
                error_logger.error(f"SoundCloud download error: {e}")
            return None, None, None, None, None, None

        # Spotify / Deezer / Apple Music / Shazam: resolve metadata then search YouTube
        title, artist, duration_s = await self.resolve_streaming_url(url)
        if not title:
            error_logger.error(f"❌ Could not resolve metadata for music URL: {url}")
            return None, None, None, None, None, None

        query = f"{artist} - {title}" if artist else title
        try:
            filename, display_title, performer, webpage_url, video_id = (
                await self.search_and_download_track(
                    query,
                    expected_title=title,
                    expected_artist=artist,
                    expected_duration_s=duration_s,
                )
            )
            return filename, display_title, performer, webpage_url, video_id, None
        except LowConfidenceMatchError:
            error_logger.warning(
                f"Low-confidence match rejected for '{artist} - {title}' ({url})"
            )
            return (
                None,
                None,
                None,
                None,
                None,
                "Couldn't find a reliable match for this track on YouTube. "
                "The title may be too generic or the track too obscure.",
            )

    async def handle_music_platform_link(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Auto-handler: detect music platform URLs in messages and send audio."""
        from modules.const import MusicPlatforms

        if not update.message or not update.message.text:
            return

        # Check per-chat disable config
        if self.config_manager and update.effective_chat:
            try:
                config = await self.config_manager.get_config(module_name="music_auto")
                disabled_chats = config.get("disabled_chats", [])
                if update.effective_chat.id in disabled_chats:
                    return
            except Exception:
                pass

        urls = self.extract_urls(update.message.text)
        music_url = None
        for url in urls:
            normalized_url = await self.normalize_music_platform_url(url)
            if not self._is_music_platform_url(normalized_url):
                continue
            # Only Shazam track/song pages resolve to a track; skip charts etc.
            if self._is_shazam_url(normalized_url) and not self._is_shazam_track_url(
                normalized_url
            ):
                continue
            music_url = normalized_url
            break

        if not music_url:
            return

        general_logger.info(f"Music platform link detected: {music_url}")
        processing_msg = await update.message.reply_text("⏳ Downloading track...")

        filename = None
        title = performer = youtube_url = video_id = None
        try:
            async with _chat_action(update, context, ChatAction.UPLOAD_VOICE):
                filename, title, performer, youtube_url, video_id, error_reason = (
                    await asyncio.wait_for(
                        self.download_music_platform_url(music_url), timeout=60
                    )
                )

                if not filename or not os.path.exists(filename):
                    msg = (
                        f"❌ {error_reason}"
                        if error_reason
                        else "❌ Failed to download track."
                    )
                    await processing_msg.edit_text(msg)
                    return

                if os.path.getsize(filename) > max_upload_bytes():
                    await processing_msg.edit_text(
                        f"❌ Audio file is too large to send (>{max_upload_label()})."
                    )
                    return

                try:
                    await processing_msg.delete()
                except Exception:
                    pass
            # chat_action exited — keepalive cancelled, indicator stops refreshing

            await self._send_audio(
                update,
                context,
                filename,
                title,
                performer=performer,
                youtube_url=youtube_url,
                platform_url=music_url,
            )

            if update.effective_chat:
                from modules.event_tracker import record_bot_event

                user_id = update.effective_user.id if update.effective_user else None
                await record_bot_event("song_sent", update.effective_chat.id, user_id)

        except Exception as e:
            error_logger.error(f"handle_music_platform_link error: {e}", exc_info=True)
            try:
                await processing_msg.edit_text(f"❌ Error: {str(e)[:100]}")
            except Exception:
                pass
        finally:
            if filename and os.path.exists(filename):
                try:
                    os.remove(filename)
                except Exception:
                    pass

    async def _send_audio(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        filename: str,
        title: Optional[str],
        performer: Optional[str] = None,
        youtube_url: Optional[str] = None,
        platform_url: Optional[str] = None,
    ) -> None:
        """Send downloaded audio file to chat."""
        try:
            file_size = os.path.getsize(filename)
            max_size = max_upload_bytes()

            if file_size > max_size:
                error_logger.warning(f"Audio file too large: {file_size} bytes")
                if update.message:
                    await update.message.reply_text("❌ Audio file too large to send.")
                return

            special_chars = [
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

            def esc(s: str) -> str:
                for c in special_chars:
                    s = s.replace(c, f"\\{c}")
                return s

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

            # None in a 1:1 chat or when the sender has private mode on (/private): no "Від" line then
            username = privacy.sender_name(
                update.effective_user,
                update.effective_chat.id if update.effective_chat else None,
            )

            tg_title, tg_performer = self._normalize_telegram_audio_metadata(
                title, performer
            )
            caption_title = f"{tg_performer} - {tg_title}" if tg_performer else tg_title
            caption = f"🎵 {esc(caption_title)}"
            if username:
                caption += f"\n\n👤 Від: @{esc(username)}"

            if platform_url:
                source_label = platform_label_from_url(platform_url)
                caption += f"\n\n🔗 [{esc(source_label)}]({esc(platform_url)})"
            if youtube_url:
                caption += f"\n\n🔗 [YouTube]({esc(youtube_url)})"

            reply_markup = None
            buttons = []
            if youtube_url:
                buttons.append(InlineKeyboardButton("🔗 YouTube", url=youtube_url))
            if platform_url and platform_url != youtube_url:
                source_label = platform_label_from_url(platform_url)
                buttons.append(
                    InlineKeyboardButton(f"🎵 {source_label}", url=platform_url)
                )
            if buttons:
                reply_markup = InlineKeyboardMarkup([buttons])

            audio_file = Path(filename)
            send_kwargs = dict(
                audio=audio_file,
                title=tg_title,
                performer=tg_performer,
                caption=caption,
                parse_mode="MarkdownV2",
                reply_markup=reply_markup,
            )
            if update.message and update.message.reply_to_message:
                await update.message.reply_to_message.reply_audio(**send_kwargs)
            elif update.effective_chat:
                await context.bot.send_audio(
                    chat_id=update.effective_chat.id, **send_kwargs
                )

            try:
                if update.message:
                    await update.message.delete()
            except Exception as e:
                error_logger.error(f"Failed to delete original message: {str(e)}")

        except Exception as e:
            error_logger.error(f"Audio sending error: {str(e)}")
            await self.send_error_sticker(update)

    async def handle_inline_query(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle inline queries for YouTube Shorts, TikTok, and cat photos."""
        query = update.inline_query
        if not query:
            return

        query_text = query.query.strip()
        error_logger.info(
            f"🔍 Inline query received: '{query_text}' from user {query.from_user.id}"
        )

        # Check for supported URLs first
        urls = extract_urls(query_text)

        if urls:
            url = urls[0]
            # Route to appropriate handler based on URL
            if "youtube.com/shorts" in url.lower():
                await self._handle_inline_youtube_shorts(query, context, url)
            elif "tiktok.com" in url.lower():
                await self._handle_inline_tiktok(query, context, url)
            else:
                # Unsupported URL - still show cat button
                await self._show_cat_with_hint(
                    query,
                    f"Unsupported link. Try youtube.com/shorts or tiktok.com",
                )
            return

        # Empty or text query - show cat photo button
        await self._handle_inline_cat(query, context)

    async def _handle_inline_cat(
        self, query: Any, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle inline cat photo request."""
        error_logger.info("🐱 Fetching cat photo for inline...")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "https://api.thecatapi.com/v1/images/search", timeout=5
                ) as response:
                    error_logger.info(f"🐱 Cat API response: {response.status}")
                    if response.status == 200:
                        data = await response.json()
                        cat_image_url = data[0]["url"]
                        error_logger.info(f"🐱 Cat image URL: {cat_image_url}")

                        from telegram import InlineQueryResultPhoto

                        results = [
                            InlineQueryResultPhoto(
                                id=f"cat_{uuid.uuid4().hex[:8]}",
                                photo_url=cat_image_url,
                                thumbnail_url=cat_image_url,
                                caption="🐱 Meow!",
                            )
                        ]
                        await query.answer(
                            results, cache_time=0
                        )  # No cache for random cats
                        error_logger.info("✅ Inline cat photo answered")
                    else:
                        error_logger.warning(f"🐱 Cat API returned {response.status}")
                        await query.answer([], cache_time=5)
        except Exception as e:
            error_logger.error(f"🐱 Inline cat error: {e}")
            await query.answer([], cache_time=5)

    async def fast_youtube_search(
        self, query: str, limit: int = 5, timeout: float = 8.0
    ) -> list:
        """Fast metadata-only YouTube search (no download).

        Returns list of metadata dicts with id, title, artist, track, uploader, duration, webpage_url.
        """
        search_query = f"ytsearch{limit}:{query}"
        env = os.environ.copy()
        deno_path = os.path.expanduser("~/.deno/bin")
        if os.path.exists(deno_path):
            env["PATH"] = f"{deno_path}:{env.get('PATH', '')}"

        # Flat search: listing results needs no per-video extraction, which is
        # slower and is what YouTube blocks on datacenter IPs. Flat entries
        # carry no artist/track, only title/uploader/duration.
        cmd = [
            self.yt_dlp_path,
            search_query,
            "--flat-playlist",
            "--no-check-certificate",
            "--socket-timeout",
            "10",
            "--print",
            "%(.{id,title,artist,track,uploader,duration,webpage_url})j",
        ]

        yt_cookies_path = self._youtube_cookies_path()
        if yt_cookies_path:
            cmd.extend(["--cookies", yt_cookies_path])

        try:
            _, stdout, _ = await self._run_yt_dlp_subprocess(cmd, env, timeout=timeout)
            results = []
            for line in stdout.decode().strip().split("\n"):
                line = line.strip()
                if not line:
                    continue
                try:
                    results.append(json.loads(line))
                except Exception:
                    pass
            return results
        except asyncio.TimeoutError:
            error_logger.warning(f"fast_youtube_search timed out for: {query}")
        except Exception as e:
            error_logger.error(f"fast_youtube_search error: {e}")
        return []

    async def _handle_inline_tiktok(
        self, query: Any, context: ContextTypes.DEFAULT_TYPE, url: str
    ) -> None:
        """Handle inline TikTok video download."""
        error_logger.info(f"🎬 Inline TikTok: {url}")

        try:
            # Download the video
            filename, title = await self._download_tiktok_ytdlp(url)

            if filename and os.path.exists(filename):
                file_size = os.path.getsize(filename)

                if file_size > max_upload_bytes():
                    error_logger.warning(f"Inline: Video file too large: {file_size}")
                    await self._send_inline_error(query, "Video file too large")
                    return

                # Send video to user privately to get file_id (will be deleted immediately)
                video_file = Path(filename)
                message = await context.bot.send_video(
                    chat_id=query.from_user.id,
                    video=video_file,
                    **upload_timeouts(file_size),
                    disable_notification=True,
                )

                if message and message.video:
                    # Delete the temporary message from private chat
                    try:
                        await message.delete()
                    except Exception as e:
                        error_logger.warning(f"Could not delete temp message: {e}")

                    from telegram import InlineQueryResultCachedVideo

                    results = [
                        InlineQueryResultCachedVideo(
                            id=f"video_{uuid.uuid4().hex[:8]}",
                            video_file_id=message.video.file_id,
                            title=title or "TikTok Video",
                            caption=f"🎬 {title or 'TikTok'}\n\n🔗 {url}",
                        )
                    ]
                    await query.answer(results, cache_time=300)
                    error_logger.info(f"✅ Inline TikTok video ready: {title}")
                else:
                    await self._send_inline_error(query, "Failed to upload video")

                # Cleanup local file
                try:
                    os.remove(filename)
                except Exception:
                    pass  # cleanup
            else:
                await self._send_inline_error(query, "Download failed")

        except Exception as e:
            error_logger.error(f"Inline TikTok error: {e}")
            await self._send_inline_error(query, str(e))

    async def _handle_inline_youtube_shorts(
        self, query: Any, context: ContextTypes.DEFAULT_TYPE, url: str
    ) -> None:
        """Handle inline YouTube Shorts video download."""
        error_logger.info(f"🎬 Inline YouTube Shorts: {url}")

        try:
            # Try service first, then fall back to direct strategies
            filename, title = None, None
            if await self._check_service_health():
                result = await self._download_from_service(url)
                if result and result[0]:
                    filename, title = result
                    error_logger.info(
                        f"✅ Service download successful for Shorts: {url}"
                    )

            if not filename:
                filename, title = await self._download_youtube_with_strategies(
                    url, is_shorts=True
                )

            if filename and os.path.exists(filename):
                file_size = os.path.getsize(filename)

                if file_size > max_upload_bytes():
                    error_logger.warning(f"Inline: Video file too large: {file_size}")
                    await self._send_inline_error(query, "Video file too large")
                    return

                # Send video to user privately to get file_id
                video_file = Path(filename)
                message = await context.bot.send_video(
                    chat_id=query.from_user.id,
                    video=video_file,
                    **upload_timeouts(file_size),
                    caption=f"🎬 {title or 'YouTube Shorts'}\n\n🔗 {url}",
                    disable_notification=True,
                )

                if message and message.video:
                    from telegram import InlineQueryResultCachedVideo

                    results = [
                        InlineQueryResultCachedVideo(
                            id=f"video_{uuid.uuid4().hex[:8]}",
                            video_file_id=message.video.file_id,
                            title=title or "YouTube Shorts",
                            caption=f"🎬 {title or 'YouTube Shorts'}\n\n🔗 {url}",
                        )
                    ]
                    try:
                        await query.answer(results, cache_time=300)
                        # Only delete the temp message if inline answer succeeded
                        try:
                            await message.delete()
                        except Exception as e:
                            error_logger.warning(f"Could not delete temp message: {e}")
                        error_logger.info(
                            f"✅ Inline YouTube Shorts video ready: {title}"
                        )
                    except BadRequest as e:
                        # Inline query expired - keep the video in private chat as fallback
                        error_logger.warning(
                            f"Inline query expired for Shorts, video kept in private chat: {e}"
                        )
                else:
                    await self._send_inline_error(query, "Failed to upload video")

                # Cleanup local file
                try:
                    os.remove(filename)
                except Exception:
                    pass  # cleanup
            else:
                await self._send_inline_error(query, "Download failed")

        except Exception as e:
            error_logger.error(f"Inline YouTube Shorts error: {e}")
            await self._send_inline_error(query, str(e))

    async def _send_inline_error(self, query: Any, error_msg: str) -> None:
        """Send error result for inline query."""
        results = [
            InlineQueryResultArticle(
                id="error",
                title="❌ Error",
                description=error_msg[:100],
                input_message_content=InputTextMessageContent(
                    message_text=f"❌ {error_msg}"
                ),
            )
        ]
        try:
            await query.answer(results, cache_time=10)
        except BadRequest as e:
            error_logger.warning(f"Inline error answer failed (query expired): {e}")

    async def _show_cat_with_hint(self, query: Any, hint: str) -> None:
        """Show cat photo with a hint message."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "https://api.thecatapi.com/v1/images/search"
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        cat_image_url = data[0]["url"]

                        from telegram import InlineQueryResultPhoto

                        results = [
                            InlineQueryResultPhoto(
                                id=f"cat_{uuid.uuid4().hex[:8]}",
                                photo_url=cat_image_url,
                                thumbnail_url=cat_image_url,
                                caption="🐱 Meow!",
                            ),
                            InlineQueryResultArticle(
                                id="hint",
                                title="💡 Hint",
                                description=hint,
                                input_message_content=InputTextMessageContent(
                                    message_text=hint
                                ),
                            ),
                        ]
                        await query.answer(results, cache_time=0)
                    else:
                        await query.answer([], cache_time=5)
        except Exception as e:
            error_logger.error(f"Inline cat with hint error: {e}")
            await query.answer([], cache_time=5)

    async def _try_youtube_strategy(
        self, url: str, strategy: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str]]:
        """Try a single YouTube download strategy."""
        unique_filename = f"yt_{uuid.uuid4().hex[:8]}.mp4"
        output_path = os.path.join(self.download_path, unique_filename)

        # Environment with deno in PATH for JS challenge solving
        env = os.environ.copy()
        deno_path = os.path.expanduser("~/.deno/bin")
        if os.path.exists(deno_path):
            env["PATH"] = f"{deno_path}:{env.get('PATH', '')}"

        # Build command
        cmd = [
            self.yt_dlp_path,
            url,
            "-o",
            output_path,
            "--merge-output-format",
            "mp4",
            "--no-check-certificate",
            "--geo-bypass",
            "--ignore-errors",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--retries",
            "2",
            "--fragment-retries",
            "2",
            "-f",
            strategy["format"],
        ] + strategy["args"]

        error_logger.info(f"   Command: {' '.join(cmd[:8])}... (truncated)")

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90.0)

            if process.returncode == 0 and os.path.exists(output_path):
                file_size = os.path.getsize(output_path)
                error_logger.info(f"   ✅ Downloaded {file_size} bytes")

                # Get title
                title = await self._get_video_title(url)
                return output_path, title
            else:
                stderr_text = stderr.decode()
                error_logger.warning(
                    f"   ❌ Process failed (code {process.returncode})"
                )
                error_logger.warning(f"   Error: {stderr_text[:200]}...")
                return None, None

        except asyncio.TimeoutError:
            error_logger.warning(f"   ⏰ Strategy timed out after 90 seconds")
            return None, None
        except Exception as e:
            error_logger.error(f"   ❌ Strategy execution error: {e}")
            return None, None
        finally:
            # Clean up any partial files
            if os.path.exists(output_path):
                try:
                    # Only remove if download failed
                    if not (
                        process.returncode == 0 and os.path.getsize(output_path) > 0
                    ):
                        os.remove(output_path)
                except Exception:
                    pass  # cleanup

    async def _get_video_title(self, url: str) -> str:
        process: Optional[asyncio.subprocess.Process] = None
        try:
            # For YouTube Shorts, get both title and hashtags with better error handling
            if "youtube.com/shorts" in url.lower():
                error_logger.info(f"Getting title for YouTube Shorts: {url}")

                # Extract video ID for fallback
                video_id = (
                    url.split("/shorts/")[1].split("?")[0]
                    if "/shorts/" in url
                    else "unknown"
                )

                try:
                    # First try to get just the title (more likely to succeed)
                    title_process = await asyncio.create_subprocess_exec(
                        self.yt_dlp_path,
                        "--get-title",
                        "--no-warnings",
                        url,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                    # Get title with timeout
                    title_stdout, title_stderr = await asyncio.wait_for(
                        title_process.communicate(), timeout=15.0
                    )
                    title = title_stdout.decode().strip()

                    if not title:
                        error_logger.warning(f"Empty title for YouTube Shorts: {url}")
                        error_logger.warning(
                            f"Title stderr: {title_stderr.decode().strip()}"
                        )
                        title = f"YouTube Short {video_id}"

                    # Try to get tags if we have a title
                    hashtags = ""
                    try:
                        tags_process = await asyncio.create_subprocess_exec(
                            self.yt_dlp_path,
                            "--get-tags",
                            "--no-warnings",
                            url,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )

                        # Get tags with a shorter timeout
                        tags_stdout, _ = await asyncio.wait_for(
                            tags_process.communicate(), timeout=10.0
                        )
                        tags = tags_stdout.decode().strip()

                        # Add hashtags if available
                        if tags:
                            hashtags = " ".join(
                                [f"#{tag.strip()}" for tag in tags.split(",")]
                            )
                    except (asyncio.TimeoutError, Exception) as e:
                        error_logger.warning(
                            f"Failed to get tags for YouTube Shorts: {str(e)}"
                        )

                    # Combine title and hashtags if we have both
                    if hashtags:
                        return f"{title} {hashtags}"
                    return title

                except (asyncio.TimeoutError, Exception) as e:
                    error_logger.error(f"Error getting YouTube Shorts title: {str(e)}")
                    return f"YouTube Short {video_id}"
            else:
                # For other platforms, just get the title
                error_logger.info(f"Getting title for URL: {url}")
                process = await asyncio.create_subprocess_exec(
                    self.yt_dlp_path,
                    "--get-title",
                    "--no-warnings",
                    url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

                # Add timeout
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=15.0
                )
                # Multi-video posts print one "<title> #N" line per item; keep one.
                lines = [l.strip() for l in stdout.decode().splitlines() if l.strip()]
                title = lines[0] if lines else ""
                if len(lines) > 1:
                    title = re.sub(r"\s+#1$", "", title)

                if not title:
                    error_logger.warning(f"Empty title for URL: {url}")
                    error_logger.warning(f"Stderr: {stderr.decode().strip()}")
                    # Try to extract some identifier from the URL
                    parts = url.split("/")
                    if len(parts) > 3:
                        return f"Video {parts[-1]}"
                return title or "Video"

        except asyncio.TimeoutError:
            # Not fatal: the video itself downloaded; fall back to a URL-based title.
            error_logger.warning(f"Title fetch timeout for URL: {url}")
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                    await process.wait()
                except Exception:
                    pass  # cleanup
            return "Video from " + url.rstrip("/").split("/")[-1]
        except Exception as e:
            import traceback

            error_logger.error(f"Error getting title: {str(e)}")
            error_logger.error(f"Traceback: {traceback.format_exc()}")
            return "Video"

    async def send_error_sticker(self, update: Update) -> None:
        """Send error sticker with enhanced error logging."""
        try:
            chosen_sticker = random.choice(self.ERROR_STICKERS)
            if update.message:
                await update.message.reply_sticker(sticker=chosen_sticker)
        except Exception as e:
            user_id = update.effective_user.id if update.effective_user else "Unknown"
            username = (
                update.effective_user.username if update.effective_user else "Unknown"
            )
            error_logger.error(
                f"🚨 Sticker Error\n"
                f"Error: {str(e)}\n"
                f"User ID: {user_id}\n"
                f"Username: @{username}",
                extra={
                    "chat_id": (
                        update.effective_chat.id if update.effective_chat else "N/A"
                    ),
                    "username": (
                        update.effective_user.username
                        if update.effective_user
                        else "N/A"
                    ),
                    "chat_title": (
                        update.effective_chat.title if update.effective_chat else "N/A"
                    ),
                },
            )
            if update.message:
                await update.message.reply_text(
                    "❌ Error occurred. This has been reported to the developer."
                )

    async def handle_video_link(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle video link with improved error handling and resource cleanup."""
        processing_msg = None
        filename = None

        try:
            if not update.message or not update.message.text:
                return

            message_text = update.message.text.strip()
            if not self.extract_urls:
                error_logger.error("extract_urls function is not available")
                return

            error_logger.info(f"Video handler called with message: {message_text}")
            urls = self.extract_urls(message_text)
            error_logger.info(f"Extracted URLs: {urls}")

            if not urls:
                await self.send_error_sticker(update)
                return

            # Drop promo/landing links (e.g. TikTok Lite share text)
            urls = [url for url in urls if not self._is_non_content_url(url)]
            if not urls:
                return

            # Filter out story URLs
            urls = [url for url in urls if not self._is_story_url(url)]
            if not urls:
                if update.message:
                    await update.message.reply_text(
                        "❌ Stories are not supported for download."
                    )
                return

            # Get chat info for config BEFORE sending processing message
            chat_id = str(update.effective_chat.id) if update.effective_chat else None
            chat_type = (
                "private"
                if update.effective_chat and update.effective_chat.type == "private"
                else "group"
            )

            error_logger.info(f"DEBUG: chat_id={chat_id}, chat_type={chat_type}")

            # Now send processing message
            if update.message:
                processing_msg = await update.message.reply_text(
                    "⏳ Processing your request..."
                )

            async with self._video_work_semaphore:
                for url in urls:
                    is_youtube_music = "music.youtube.com" in url.lower()
                    if not is_youtube_music:
                        cached = self.video_cache.get(url)
                        if cached and await self._send_cached_media(
                            update, context, cached, source_url=url
                        ):
                            continue
                    if not is_youtube_music and (
                        self._get_platform(url) == Platform.TIKTOK
                        or social_images.is_x_url(url)
                    ):
                        if await self._try_send_image_post(update, context, url):
                            continue
                    async with _chat_action(update, context, ChatAction.UPLOAD_VIDEO):
                        if is_youtube_music:
                            # Handle YouTube Music - download as MP3
                            filename, title, performer, youtube_url, video_id = (
                                await asyncio.wait_for(
                                    self.download_youtube_music(url), timeout=60
                                )
                            )
                        else:
                            # Handle regular video platforms
                            filename, title = await asyncio.wait_for(
                                self.download_video(url, chat_id, chat_type),
                                timeout=_VIDEO_DOWNLOAD_TIMEOUT,
                            )
                    # chat_action exited — keepalive cancelled, indicator stops refreshing
                    if is_youtube_music:
                        if filename and os.path.exists(filename):
                            await self._send_audio(
                                update,
                                context,
                                filename,
                                title,
                                performer=performer,
                                youtube_url=youtube_url or url,
                            )
                        else:
                            await self._handle_download_error(update, url)
                    else:
                        if filename and os.path.exists(filename):
                            if self._file_is_image(filename):
                                await self._send_photo(
                                    update, context, filename, title, source_url=url
                                )
                            else:
                                await self._send_video(
                                    update, context, filename, title, source_url=url
                                )
                        else:
                            await self._handle_download_error(update, url)

        except Exception as e:
            await self._handle_processing_error(update, e, message_text)
        finally:
            await self._cleanup(processing_msg, filename, update)

    async def _try_send_image_post(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, url: str
    ) -> bool:
        """Send a TikTok/X photo post for a chat message. False if not a photo post."""
        if not update.effective_chat:
            return False
        async with _chat_action(update, context, ChatAction.UPLOAD_PHOTO):
            post = await self.fetch_image_post(url)
            if not post:
                return False
            try:
                caption, entities = self._build_media_caption(update, post.title, url)
                reply_to = (
                    update.message.reply_to_message.message_id
                    if update.message and update.message.reply_to_message
                    else None
                )
                sent = await self.send_image_post(
                    context.bot,
                    update.effective_chat.id,
                    post,
                    caption,
                    entities,
                    reply_to_message_id=reply_to,
                    source_url=url,
                )
            except Exception as e:
                error_logger.error(f"Photo post sending error for {url}: {e!r}", exc_info=True)
                sent = None
            finally:
                for path in post.paths:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        if not sent:
            return False
        if sent == "timed_out":
            # Probably delivered; keep the original link so nothing is lost,
            # and don't fall back to the video pipeline (it would only error).
            return True

        from modules.event_tracker import record_bot_event

        user_id = update.effective_user.id if update.effective_user else None
        asyncio.ensure_future(
            record_bot_event("video_download", update.effective_chat.id, user_id)
        )
        if update.message:
            try:
                await asyncio.wait_for(update.message.delete(), timeout=10)
            except Exception as e:
                error_logger.error(f"Failed to delete original message: {e}")
        return True

    def _build_media_caption(
        self, update: Update, title: Optional[str], source_url: Optional[str]
    ) -> tuple[str, list]:
        """Build the shared caption and entities for uploaded or cached media."""
        from telegram import MessageEntity

        def utf16_len(value: str) -> int:
            return len(value.encode("utf-16-le")) // 2

        # None in a 1:1 chat or when the sender has private mode on (/private): no "Від" line then
        username = privacy.sender_name(
            update.effective_user,
            update.effective_chat.id if update.effective_chat else None,
        )
        caption = f"👤 Від: @{username}" if username else ""
        entities = []
        offset = utf16_len(caption)
        if source_url:
            prefix, label = ("\n\n🔗 " if caption else "🔗 "), "Посилання"
            offset += utf16_len(prefix)
            entities.append(
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=offset,
                    length=utf16_len(label),
                    url=source_url,
                )
            )
            caption += prefix + label
            offset += utf16_len(label)
        if title:
            prefix = "\n\n" if caption else ""
            available_units = 1024 - utf16_len(caption) - utf16_len(prefix)
            if utf16_len(title) <= available_units:
                truncated = title
            else:
                limit = max(0, available_units - utf16_len("..."))
                truncated = ""
                for character in title:
                    if utf16_len(truncated + character) > limit:
                        break
                    truncated += character
                truncated += "..."
            offset += utf16_len(prefix)
            entities.append(
                MessageEntity(
                    type="expandable_blockquote",
                    offset=offset,
                    length=utf16_len(truncated),
                )
            )
            caption += prefix + truncated
        return caption, entities

    async def _send_cached_media(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        entry: dict,
        source_url: str,
    ) -> bool:
        """Send cached Telegram media, evicting only stale bot-scoped file IDs."""
        try:
            media_kind = entry.get("media_kind")
            if media_kind not in ("video", "photo") or not entry.get("file_id"):
                return False
            title = entry.get("title") if media_kind == "video" else None
            caption, caption_entities = self._build_media_caption(
                update, title, source_url
            )
            send_kwargs = dict(caption=caption, caption_entities=caption_entities)
            if update.message and update.message.reply_to_message:
                if media_kind == "photo":
                    await update.message.reply_to_message.reply_photo(
                        photo=entry["file_id"], **send_kwargs
                    )
                else:
                    await update.message.reply_to_message.reply_video(
                        video=entry["file_id"], **send_kwargs
                    )
            elif update.effective_chat:
                if media_kind == "photo":
                    await context.bot.send_photo(
                        chat_id=update.effective_chat.id,
                        photo=entry["file_id"],
                        **send_kwargs,
                    )
                else:
                    await context.bot.send_video(
                        chat_id=update.effective_chat.id,
                        video=entry["file_id"],
                        **send_kwargs,
                    )
            else:
                return False
            if update.effective_chat:
                from modules.event_tracker import record_bot_event

                user_id = update.effective_user.id if update.effective_user else None
                asyncio.ensure_future(
                    record_bot_event(
                        "video_download", update.effective_chat.id, user_id
                    )
                )
            if update.message:
                try:
                    await asyncio.wait_for(update.message.delete(), timeout=10)
                except Exception as error:
                    error_logger.error("Failed to delete original message: %s", error)
            return True
        except BadRequest:
            self.video_cache.evict(source_url)
            return False
        except Exception as error:
            error_logger.error("Cached media sending error: %s", error)
            return False

    async def _send_video(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        filename: str,
        title: Optional[str],
        source_url: Optional[str] = None,
    ) -> None:
        try:
            sent_message = None
            # Get video config for this chat
            chat_id = str(update.effective_chat.id) if update.effective_chat else None
            chat_type = (
                "private"
                if update.effective_chat and update.effective_chat.type == "private"
                else "group"
            )

            file_size = os.path.getsize(filename)

            if file_size > max_upload_bytes():
                error_logger.warning(f"File too large: {file_size} bytes")
                if update.message:
                    await update.message.reply_text(
                        f"❌ Video file too large to send (>{max_upload_label()})."
                    )
                return

            caption, caption_entities = self._build_media_caption(
                update, title, source_url
            )

            _upload_timeouts = dict(upload_timeouts(file_size), pool_timeout=10)

            # Pass a path, not a file handle: in local Bot API mode it becomes a
            # file:// URI instead of loading the whole file into memory.
            video_file = Path(filename)
            send_kwargs = dict(caption=caption, caption_entities=caption_entities)
            # Check if the original message was a reply to another message
            if update.message and update.message.reply_to_message:
                sent_message = await update.message.reply_to_message.reply_video(
                    video=video_file, **send_kwargs, **_upload_timeouts
                )
            else:
                if update.effective_chat:
                    sent_message = await context.bot.send_video(
                        chat_id=update.effective_chat.id,
                        video=video_file,
                        **send_kwargs,
                        **_upload_timeouts,
                    )

            if source_url and sent_message and sent_message.video:
                self.video_cache.set(
                    source_url, sent_message.video.file_id, title, "video"
                )

            # Track successful video download
            if update.effective_chat:
                from modules.event_tracker import record_bot_event

                _user_id = update.effective_user.id if update.effective_user else None
                asyncio.ensure_future(
                    record_bot_event(
                        "video_download", update.effective_chat.id, _user_id
                    )
                )

            # Delete the original message after successful video send
            try:
                if update.message:
                    await asyncio.wait_for(update.message.delete(), timeout=10)
            except (asyncio.TimeoutError, Exception) as e:
                error_logger.error(f"Failed to delete original message: {str(e)}")

        except Exception as e:
            error_logger.error(f"Video sending error: {str(e)}")
            await self.send_error_sticker(update)

    async def _send_photo(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        filename: str,
        title: Optional[str],
        source_url: Optional[str] = None,
    ) -> None:
        try:
            sent_message = None
            caption, caption_entities = self._build_media_caption(
                update, None, source_url
            )

            _upload_timeouts = dict(
                write_timeout=60,
                read_timeout=30,
                connect_timeout=30,
                pool_timeout=10,
            )

            with open(filename, "rb") as photo_file:
                send_kwargs = dict(caption=caption, caption_entities=caption_entities)
                if update.message and update.message.reply_to_message:
                    sent_message = await update.message.reply_to_message.reply_photo(
                        photo=photo_file, **send_kwargs, **_upload_timeouts
                    )
                else:
                    if update.effective_chat:
                        sent_message = await context.bot.send_photo(
                            chat_id=update.effective_chat.id,
                            photo=photo_file,
                            **send_kwargs,
                            **_upload_timeouts,
                        )

            if source_url and sent_message and sent_message.photo:
                self.video_cache.set(
                    source_url, sent_message.photo[-1].file_id, title, "photo"
                )

            if update.effective_chat:
                from modules.event_tracker import record_bot_event

                _user_id = update.effective_user.id if update.effective_user else None
                asyncio.ensure_future(
                    record_bot_event(
                        "video_download", update.effective_chat.id, _user_id
                    )
                )

            try:
                if update.message:
                    await asyncio.wait_for(update.message.delete(), timeout=10)
            except (asyncio.TimeoutError, Exception) as e:
                error_logger.error(f"Failed to delete original message: {str(e)}")

        except Exception as e:
            error_logger.error(f"Photo sending error: {str(e)}")
            await self.send_error_sticker(update)

    async def _handle_download_error(self, update: Update, url: str) -> None:
        """Handle download errors with standardized handling."""
        from modules.error_handler import (
            ErrorHandler,
            ErrorCategory,
            ErrorSeverity,
            send_error_feedback,
        )

        # Determine platform for better error context
        platform = "unknown"
        if "music.youtube.com" in url:
            platform = "music.youtube.com"
        elif "youtube.com" in url or "youtu.be" in url:
            if "shorts" in url:
                platform = "youtube.com/shorts"
            elif "clip" in url:
                platform = "youtube.com/clips"
            else:
                platform = "youtube.com"
        elif "instagram.com" in url:
            platform = "instagram.com"
        elif "tiktok.com" in url:
            platform = "tiktok.com"
        else:
            platform = next(
                (p for p in self.supported_platforms if p in url), "unknown"
            )

        # Create context information
        context = {
            "url": url,
            "platform": platform,
            "user_id": (
                update.effective_user.id if update and update.effective_user else None
            ),
            "username": (
                update.effective_user.username
                if update and update.effective_user
                else None
            ),
        }

        # Create a standard error
        error = ErrorHandler.create_error(
            message=f"Failed to download video from {platform}",
            severity=ErrorSeverity.MEDIUM,
            category=ErrorCategory.NETWORK,
            context=context,
        )

        # Log error with our standard format
        error_message = ErrorHandler.format_error_message(error, update, prefix="⬇️")
        error_logger.error(error_message)

        # Send error feedback to user
        await send_error_feedback(update=update, stickers=self.ERROR_STICKERS)

        # Record the failure in chat history so GPT replies know the download did not work
        if update and update.effective_chat:
            from modules.utils import chat_history_manager

            chat_history_manager.add_message(
                update.effective_chat.id,
                {
                    "text": f"[Video download failed for {url}; replied with an error sticker instead of the video]",
                    "is_user": False,
                    "user_id": None,
                    "message_id": None,
                    "reply_to_message_id": (
                        update.message.message_id if update.message else None
                    ),
                    "timestamp": update.message.date if update.message else None,
                },
            )

    async def _handle_processing_error(
        self, update: Update, error: Exception, message_text: str
    ) -> None:
        """Handle processing errors with standardized handling."""
        from modules.error_handler import (
            ErrorHandler,
            ErrorCategory,
            ErrorSeverity,
            send_error_feedback,
        )

        # Create a standard error with the original exception
        std_error = ErrorHandler.create_error(
            message="Error processing video request",
            severity=ErrorSeverity.MEDIUM,
            category=ErrorCategory.GENERAL,
            context={
                "message_text": message_text,
                "user_id": (
                    update.effective_user.id
                    if update and update.effective_user
                    else None
                ),
                "username": (
                    update.effective_user.username
                    if update and update.effective_user
                    else None
                ),
            },
            original_exception=error,
        )

        # Use our centralized error handler
        await ErrorHandler.handle_error(
            error=std_error,
            update=update,
            user_feedback_fn=lambda u, _: send_error_feedback(
                u, stickers=self.ERROR_STICKERS
            ),
        )

    async def _cleanup(
        self, processing_msg: Any, filename: Optional[str], update: Update
    ) -> None:
        """Clean up resources after processing."""
        if processing_msg:
            try:
                await processing_msg.delete()
            except Exception as e:
                user_id = (
                    update.effective_user.id if update.effective_user else "Unknown"
                )
                username = (
                    update.effective_user.username
                    if update.effective_user
                    else "Unknown"
                )
                error_logger.error(
                    f"🗑️ Cleanup Error\n"
                    f"Error: {str(e)}\n"
                    f"User ID: {user_id}\n"
                    f"Username: @{username}"
                )

        if filename and os.path.exists(filename):
            try:
                os.remove(filename)
            except Exception as e:
                user_id = (
                    update.effective_user.id if update.effective_user else "Unknown"
                )
                username = (
                    update.effective_user.username
                    if update.effective_user
                    else "Unknown"
                )
                error_logger.error(
                    f"🗑️ File Removal Error\n"
                    f"Error: {str(e)}\n"
                    f"File: {filename}\n"
                    f"User ID: {user_id}\n"
                    f"Username: @{username}"
                )

    def _get_yt_dlp_path(self) -> str:
        """Get the path to yt-dlp executable."""
        path = shutil.which("yt-dlp")
        if path:
            return path

        common_paths = [
            "/usr/local/bin/yt-dlp",
            "/usr/bin/yt-dlp",
            os.path.expanduser("~/.local/bin/yt-dlp"),
        ]
        for p in common_paths:
            if os.path.exists(p):
                return p

        return "yt-dlp"

    def _verify_yt_dlp(self) -> None:
        """Verify yt-dlp is installed and accessible."""
        try:
            subprocess.run(
                [self.yt_dlp_path, "--version"],
                check=True,
                capture_output=True,
                text=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            error_logger.warning(
                f"yt-dlp verification failed: {e}. The application will rely on the service."
            )

    async def _can_impersonate(self) -> bool:
        """Check (once) whether yt-dlp has a usable Chrome impersonate target."""
        if self._impersonation_available is None:
            try:
                process = await asyncio.create_subprocess_exec(
                    self.yt_dlp_path,
                    "--list-impersonate-targets",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
                self._impersonation_available = any(
                    line.lower().startswith("chrome")
                    and "unavailable" not in line.lower()
                    for line in stdout.decode(errors="replace").splitlines()
                )
            except Exception as e:
                error_logger.warning(f"Could not probe yt-dlp impersonate targets: {e}")
                self._impersonation_available = False
            if not self._impersonation_available:
                error_logger.warning(
                    "yt-dlp browser impersonation unavailable (is curl_cffi installed?); "
                    "downloading without --impersonate"
                )
        return self._impersonation_available

    def _init_download_path(self) -> None:
        """Initialize the download directory."""
        try:
            os.makedirs(self.download_path, exist_ok=True)
            error_logger.info(f"Download directory initialized: {self.download_path}")
        except Exception as e:
            error_logger.error(f"Failed to create download directory: {str(e)}")
            raise RuntimeError(
                f"Could not create download directory: {self.download_path}"
            )

    def _get_platform(self, url: str) -> Platform:
        url = url.lower()
        # Use more precise URL matching to avoid substring attacks
        # Include all TikTok URL variants: www, vm (short links), m (mobile), vt (video short links)
        if url.startswith(
            (
                "https://tiktok.com/",
                "https://www.tiktok.com/",
                "https://vm.tiktok.com/",
                "https://m.tiktok.com/",
                "https://vt.tiktok.com/",
            )
        ):
            return Platform.TIKTOK
        else:
            return Platform.OTHER

    async def _fetch_tikwm_data(
        self, url: str, force: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Return the tikwm API payload for a TikTok URL (cached for 2 minutes)."""
        now = time.monotonic()
        cached = self._tikwm_cache.get(url)
        if cached and not force and now - cached[0] < 120:
            return cached[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "https://www.tikwm.com/api/",
                    params={"url": url, "hd": "1"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status != 200:
                        error_logger.warning(
                            f"tikwm API returned status {response.status}"
                        )
                        return None
                    data = await response.json(content_type=None)
        except Exception as e:
            error_logger.warning(f"tikwm API request failed: {e!r}")
            return None
        if not isinstance(data, dict) or data.get("code") != 0:
            msg = data.get("msg") if isinstance(data, dict) else data
            error_logger.warning(f"tikwm API error: {msg}")
            return None
        if len(self._tikwm_cache) > 200:
            self._tikwm_cache = {
                k: v for k, v in self._tikwm_cache.items() if now - v[0] < 120
            }
        self._tikwm_cache[url] = (now, data)
        return data

    async def _get_tiktok_title_from_tikwm(self, url: str) -> Optional[str]:
        """Fetch the full TikTok title from tikwm API (yt-dlp --get-title truncates it)."""
        data = await self._fetch_tikwm_data(url)
        if not data:
            return None
        return (data.get("data") or {}).get("title")

    async def _download_tiktok_ytdlp(
        self, url: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Download TikTok video using yt-dlp with tikwm fallback."""
        config = self.platform_configs[Platform.TIKTOK]

        # Try yt-dlp first
        result = await self._download_generic(
            url, Platform.TIKTOK, config, self.download_path
        )

        # If yt-dlp fails, try tikwm API as fallback
        if not result or not result[0]:
            error_logger.info(f"yt-dlp failed for TikTok, trying tikwm fallback: {url}")
            result = await self._download_tiktok_tikwm(url)
            if not result or not result[0]:
                error_logger.error(f"TikTok download failed (yt-dlp and tikwm): {url}")
        elif result[0]:
            # yt-dlp's --get-title truncates TikTok titles; get the full title from tikwm
            full_title = await self._get_tiktok_title_from_tikwm(url)
            result = (result[0], full_title or result[1] or "TikTok Video")

        return result

    def _youtube_cookies_path(self) -> Optional[str]:
        """Return a Netscape cookies file for YouTube if one is configured.

        YOUTUBE_COOKIES_FILE wins; then data/youtube_cookies.txt (data/ is a
        mounted volume in production, so the file survives redeploys); then
        youtube_cookies.txt in the project root, for local runs. Logged-in
        cookies unlock age-restricted videos ("Sign in to confirm your age").
        """
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env_path = os.getenv("YOUTUBE_COOKIES_FILE")
        candidates = [env_path] if env_path else [
            os.path.join(project_root, "data", "youtube_cookies.txt"),
            os.path.join(project_root, "youtube_cookies.txt"),
        ]
        return next((c for c in candidates if os.path.isfile(c)), None)

    def _tiktok_cookies_path(self) -> Optional[str]:
        """Return a Netscape cookies file for TikTok if one is configured.

        TIKTOK_COOKIES_FILE wins; otherwise data/tiktok_cookies.txt (data/ is a
        mounted volume in production, so the file survives redeploys).
        """
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidate = os.getenv("TIKTOK_COOKIES_FILE") or os.path.join(
            project_root, "data", "tiktok_cookies.txt"
        )
        return candidate if os.path.isfile(candidate) else None

    async def _download_tiktok_tikwm(
        self, url: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Download TikTok video using tikwm.com API as fallback."""
        data = await self._fetch_tikwm_data(url)
        if not data:
            return None, None
        video_data = data.get("data") or {}
        if video_data.get("images"):
            # Photo post: "play" is the background sound, not a video.
            error_logger.info("tikwm: TikTok post is a photo slideshow, not a video")
            return None, None
        video_url = video_data.get("hdplay") or video_data.get("play")
        title = video_data.get("title") or "TikTok Video"
        if not video_url:
            error_logger.warning("tikwm API returned no video URL")
            return None, None

        output_path = os.path.join(self.download_path, f"video_{uuid.uuid4()}.mp4")
        if await social_images.download_file(video_url, output_path, timeout=120):
            error_logger.info(f"✅ tikwm download successful: {title}")
            return output_path, title
        error_logger.warning("tikwm video download failed or produced an empty file")
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        return None, None

    # ------------------------------------------------------------------
    # Photo posts (TikTok slideshows, X image tweets)
    # ------------------------------------------------------------------

    async def fetch_image_post(self, url: str) -> Optional[ImagePost]:
        """Resolve a TikTok/X link to a photo post and download its images.

        Returns None when the link is not a photo post (e.g. it is a video),
        so callers can fall through to the regular video pipeline.
        """
        post: Optional[ImagePost] = None
        referer: Optional[str] = None
        try:
            if self._get_platform(url) == Platform.TIKTOK:
                data = await self._fetch_tikwm_data(url)
                post = social_images.parse_tikwm_images(data) if data else None
                referer = "https://www.tiktok.com/"
            elif social_images.is_x_url(url):
                post = await social_images.fetch_x_image_post(url)
        except Exception as e:
            error_logger.warning(f"Photo post lookup failed for {url}: {e!r}")
            return None
        if not post:
            return None

        videos = sum(1 for m in post.media if m.kind == "video")
        await social_images.download_media(
            post.media, self.download_path, f"{post.platform}_media", referer
        )
        if post.platform == "tiktok":
            await self._retry_missing_tiktok_media(url, post, referer)
        if not post.paths:
            error_logger.warning(f"No media could be downloaded for {url}")
            return None
        total = sum(os.path.getsize(p) for p in post.paths)
        general_logger.info(
            f"📷 {post.platform} post: {len(post.paths)}/{len(post.media)} item(s) "
            f"downloaded ({videos} video), {total / 1024 / 1024:.1f} MB total: {url}"
        )
        return post

    async def _retry_missing_tiktok_media(
        self, url: str, post: ImagePost, referer: Optional[str], attempts: int = 3
    ) -> None:
        """Re-download photos that failed, using freshly signed URLs.

        tikwm sometimes hands out CDN URLs with a bad signature that answer 403
        no matter how often they are retried; a new tikwm response carries new
        signatures, so only a refetch recovers those photos.
        """
        for attempt in range(attempts):
            missing = [i for i, m in enumerate(post.media) if not m.path]
            if not missing:
                return
            error_logger.info(
                f"TikTok post: {len(missing)}/{len(post.media)} photo(s) failed, "
                f"refetching signed URLs (attempt {attempt + 1}/{attempts}): {url}"
            )
            await asyncio.sleep(1 + attempt)
            data = await self._fetch_tikwm_data(url, force=True)
            fresh = social_images.parse_tikwm_images(data) if data else None
            if not fresh or len(fresh.media) != len(post.media):
                continue
            retry = [fresh.media[i] for i in missing]
            await social_images.download_media(
                retry, self.download_path, f"{post.platform}_media", referer
            )
            for i, item in zip(missing, retry):
                if item.path:
                    post.media[i].path = item.path
        missing = sum(1 for m in post.media if not m.path)
        if missing:
            error_logger.warning(
                f"TikTok post: {missing}/{len(post.media)} photo(s) still missing: {url}"
            )

    def _register_post_audio(self, post: ImagePost, source_url: str) -> Optional[str]:
        """Remember a post's sound so a button can fetch it later. Returns the key."""
        if not post.audio:
            return None
        import hashlib

        key = hashlib.md5(source_url.encode()).hexdigest()[:8]
        if len(self._post_audio_requests) > 500:
            for old_key in list(self._post_audio_requests)[:250]:
                del self._post_audio_requests[old_key]
        self._post_audio_requests[key] = {
            "url": post.audio.url,
            "title": post.audio.title,
            "performer": post.audio.performer,
            "source_url": source_url,
        }
        return key

    async def send_image_post(
        self,
        bot: Any,
        chat_id: int,
        post: ImagePost,
        caption: str,
        caption_entities: Optional[list] = None,
        reply_to_message_id: Optional[int] = None,
        source_url: Optional[str] = None,
    ) -> Optional[str]:
        """Send a photo post as a photo or album(s); offer the sound via a button.

        Returns "sent", "timed_out" (Telegram did not answer in time — the media
        was most likely delivered anyway, so callers must not treat it as a
        failure or re-send), or None when nothing could be sent.
        """
        from telegram import InputMediaPhoto, InputMediaVideo
        from telegram.error import TimedOut

        # Albums of several photos/videos take Telegram a while to process.
        items = post.downloaded
        if not items:
            return None
        total_size = sum(os.path.getsize(m.path) for m in items if m.path and os.path.exists(m.path))
        timeouts = dict(upload_timeouts(total_size, write=180, read=120), pool_timeout=30)
        timed_out = False
        started = time.monotonic()
        audio_key = self._register_post_audio(post, source_url) if source_url else None
        audio_markup = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🎵 Завантажити звук", callback_data=f"ttaudio:{audio_key}")]]
            )
            if audio_key
            else None
        )
        reply_kwargs = (
            {"reply_to_message_id": reply_to_message_id, "allow_sending_without_reply": True}
            if reply_to_message_id
            else {}
        )

        if len(items) == 1:
            item = items[0]
            send = bot.send_video if item.kind == "video" else bot.send_photo
            try:
                await send(
                    chat_id=chat_id,
                    **{item.kind: Path(item.path)},  # type: ignore[arg-type]
                    caption=caption,
                    caption_entities=caption_entities,
                    reply_markup=audio_markup,
                    **reply_kwargs,
                    **timeouts,
                )
            except TimedOut:
                error_logger.warning(
                    f"Telegram timed out sending {item.kind} after "
                    f"{time.monotonic() - started:.0f}s; likely delivered"
                )
                return "timed_out"
            general_logger.info(f"📤 {item.kind} sent in {time.monotonic() - started:.1f}s")
            return "sent"

        first_message_id: Optional[int] = None
        limit = social_images.MEDIA_GROUP_LIMIT
        for start in range(0, len(items), limit):
            chunk = items[start : start + limit]
            handles = [media_input(m.path, bot) for m in chunk]  # type: ignore[arg-type]
            try:
                media = []
                for i, (item, h) in enumerate(zip(chunk, handles)):
                    first = start == 0 and i == 0
                    kwargs = dict(
                        media=h,
                        caption=caption if first else None,
                        caption_entities=caption_entities if first else None,
                    )
                    media.append(
                        InputMediaVideo(supports_streaming=True, **kwargs)
                        if item.kind == "video"
                        else InputMediaPhoto(**kwargs)
                    )
                try:
                    sent = await bot.send_media_group(
                        chat_id=chat_id,
                        media=media,
                        **(reply_kwargs if start == 0 else {}),
                        **timeouts,
                    )
                except TimedOut:
                    error_logger.warning(
                        f"Telegram timed out sending album part {start // limit + 1} after "
                        f"{time.monotonic() - started:.0f}s; likely delivered"
                    )
                    timed_out = True
                    continue
                if first_message_id is None and sent:
                    first_message_id = sent[0].message_id
            finally:
                for h in handles:
                    close_media_input(h)

        if audio_markup:
            # Albums cannot carry buttons, so the sound gets its own small message.
            label = " — ".join(
                x for x in (post.audio.performer, post.audio.title) if x  # type: ignore[union-attr]
            )
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"🎵 {label}" if label else "🎵 Звук із TikTok",
                    reply_markup=audio_markup,
                    reply_to_message_id=first_message_id,
                    allow_sending_without_reply=True,
                )
            except TimedOut:
                timed_out = True
        general_logger.info(
            f"📤 album of {len(items)} sent in {time.monotonic() - started:.1f}s"
            + (" (with timeouts)" if timed_out else "")
        )
        return "timed_out" if timed_out else "sent"

    async def handle_post_audio_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Send the sound of a TikTok photo post when its button is pressed."""
        query = update.callback_query
        if not query or not query.data or not query.message:
            return
        key = query.data.split(":", 1)[-1]
        message = query.message
        chat_id = message.chat_id
        info = self._post_audio_requests.get(key)
        if not info:
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ Кнопка застаріла — надішліть посилання ще раз.",
                reply_to_message_id=message.message_id,
                allow_sending_without_reply=True,
            )
            return

        # A standalone button message (album case) is replaced by the audio;
        # a single photo keeps its message and just loses the button.
        is_button_message = not getattr(message, "photo", None)
        reply_to = message.message_id
        if is_button_message and getattr(message, "reply_to_message", None):
            reply_to = message.reply_to_message.message_id

        path = os.path.join(self.download_path, f"tiktok_sound_{uuid.uuid4().hex[:8]}.mp3")
        try:
            ok = await social_images.download_file(info["url"], path)
            if not ok:
                # tikwm media URLs expire; refresh once.
                data = await self._fetch_tikwm_data(info["source_url"], force=True)
                fresh = social_images.parse_tikwm_images(data) if data else None
                if fresh and fresh.audio:
                    info["url"] = fresh.audio.url
                    ok = await social_images.download_file(info["url"], path)
            if not ok:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="❌ Не вдалося завантажити звук.",
                    reply_to_message_id=reply_to,
                    allow_sending_without_reply=True,
                )
                return
            audio = Path(path)
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=audio,
                title=info.get("title") or "TikTok sound",
                performer=info.get("performer"),
                reply_to_message_id=reply_to,
                allow_sending_without_reply=True,
                write_timeout=120,
                read_timeout=60,
            )
            try:
                if is_button_message:
                    await message.delete()
                else:
                    await message.edit_reply_markup(reply_markup=None)
            except Exception as e:
                error_logger.warning(f"Could not tidy up sound button: {e}")
        finally:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    async def _download_generic(
        self,
        url: str,
        platform: Platform,
        special_config: Optional[DownloadConfig] = None,
        download_path: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Generic video download using yt-dlp with bot detection avoidance."""
        config = special_config or self.platform_configs.get(platform)
        if not config:
            return None, None

        download_path = download_path or self.download_path
        unique_filename = f"video_{uuid.uuid4()}.mp4"
        output_template = os.path.join(download_path, unique_filename)

        # Base yt-dlp arguments with bot detection avoidance
        yt_dlp_args = [
            self.yt_dlp_path,
            url,
            "-o",
            output_template,
            "--merge-output-format",
            "mp4",
            "--no-check-certificate",  # Skip SSL certificate verification
            "--geo-bypass",  # Try to bypass geo-restrictions
        ]

        # Add format if specified
        if config.format:
            yt_dlp_args.extend(["-f", config.format])

        # Add extra arguments if specified
        if config.extra_args:
            extra_args = list(config.extra_args)
            if "--impersonate" in extra_args and not await self._can_impersonate():
                # yt-dlp aborts outright when the impersonate target is missing,
                # so fall back to a plain request rather than failing every download.
                idx = extra_args.index("--impersonate")
                del extra_args[idx : idx + 2]
            yt_dlp_args.extend(extra_args)

        # Add headers if specified
        if config.headers:
            for key, value in config.headers.items():
                yt_dlp_args.extend(["--add-header", f"{key}:{value}"])

        if platform == Platform.TIKTOK:
            cookies_file = self._tiktok_cookies_path()
            if cookies_file:
                # Logged-in cookies unlock age-restricted ("Log in for access") posts.
                yt_dlp_args.extend(["--cookies", cookies_file])

        # Special handling for YouTube URLs - add comprehensive bot detection avoidance
        is_youtube = "youtube.com" in url.lower() or "youtu.be" in url.lower()
        if is_youtube:
            error_logger.info(f"Applying YouTube bot detection avoidance for: {url}")

            # Try multiple strategies for YouTube API extraction issues
            # Note: This is a fallback when the service is unavailable
            # Based on successful strategies from the service
            strategies: List[DownloadStrategy] = [
                # Strategy 1: Simple formats with Android client (most reliable)
                {
                    "name": "Android client with simple formats",
                    "format": "18/22/best[ext=mp4]/best",  # 360p, 720p, then best MP4
                    "args": [
                        "--user-agent",
                        "com.google.android.youtube/17.36.4 (Linux; U; Android 12; GB) gzip",
                        "--extractor-args",
                        "youtube:player_client=android",
                        "--sleep-interval",
                        "1",
                        "--max-sleep-interval",
                        "3",
                    ],
                },
                # Strategy 2: iOS client with H.264 preference
                {
                    "name": "iOS client with H.264",
                    "format": "bestvideo[vcodec^=avc1]+bestaudio/best[vcodec^=avc1]/best",
                    "args": [
                        "--user-agent",
                        "com.google.ios.youtube/17.36.4 (iPhone14,3; U; CPU iOS 15_6 like Mac OS X)",
                        "--extractor-args",
                        "youtube:player_client=ios",
                    ],
                },
                # Strategy 3: Web client with browser headers
                {
                    "name": "Web client with headers",
                    "format": "18/22/best[ext=mp4]/best",
                    "args": [
                        "--user-agent",
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "--referer",
                        "https://www.youtube.com/",
                        "--extractor-args",
                        "youtube:player_client=web",
                        "--sleep-interval",
                        "1",
                        "--max-sleep-interval",
                        "3",
                    ],
                },
                # Strategy 4: Fallback to any format
                {
                    "name": "Any format fallback",
                    "format": "best",
                    "args": [
                        "--user-agent",
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "--extractor-args",
                        "youtube:player_client=web",
                    ],
                },
            ]

            # Try each strategy
            for i, strategy in enumerate(strategies):
                strategy_name = strategy["name"]
                strategy_format = strategy["format"]
                strategy_args = strategy["args"]

                error_logger.info(
                    f"Trying YouTube strategy {i+1}/{len(strategies)}: {strategy_name}"
                )

                # Create base args for this strategy
                strategy_yt_dlp_args = [
                    self.yt_dlp_path,
                    url,
                    "-o",
                    output_template,
                    "--merge-output-format",
                    "mp4",
                    "--no-check-certificate",
                    "--geo-bypass",
                    "--retries",
                    "2",
                    "--fragment-retries",
                    "3",
                    "-f",
                    strategy_format,
                ]

                # Add strategy-specific args
                strategy_yt_dlp_args.extend(strategy_args)

                try:
                    error_logger.info(
                        f"Executing: {' '.join(strategy_yt_dlp_args[:8])}... (truncated)"
                    )
                    process = await asyncio.create_subprocess_exec(
                        *strategy_yt_dlp_args,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(
                        process.communicate(), timeout=120.0
                    )

                    if process.returncode == 0 and os.path.exists(output_template):
                        error_logger.info(
                            f"✅ YouTube download successful with strategy: {strategy_name}"
                        )
                        return output_template, await self._get_video_title(url)
                    else:
                        stderr_text = stderr.decode()

                        # Check for specific errors
                        if (
                            "could not find" in stderr_text
                            and "cookies database" in stderr_text
                        ):
                            error_logger.warning(
                                f"❌ Strategy '{strategy_name}' failed: missing browser cookies"
                            )
                        elif "Sign in to confirm you're not a bot" in stderr_text:
                            error_logger.warning(
                                f"❌ Strategy '{strategy_name}' failed: bot detection"
                            )
                        elif (
                            "Failed to extract" in stderr_text
                            and "player response" in stderr_text
                        ):
                            error_logger.warning(
                                f"❌ Strategy '{strategy_name}' failed: YouTube API extraction error"
                            )
                        else:
                            error_logger.warning(
                                f"❌ Strategy '{strategy_name}' failed: {stderr_text[:150]}..."
                            )

                        # Clean up any partial files
                        if os.path.exists(output_template):
                            try:
                                os.remove(output_template)
                            except Exception:
                                pass  # cleanup

                        # If this is not the last strategy, continue to next
                        if i < len(strategies) - 1:
                            continue
                        else:
                            error_logger.error(
                                f"❌ All YouTube strategies failed for {url}"
                            )
                            return None, None

                except (asyncio.TimeoutError, Exception) as e:
                    error_logger.warning(f"❌ Strategy '{strategy_name}' error: {e}")
                    if "process" in locals() and process.returncode is None:
                        try:
                            process.kill()
                            await process.wait()
                        except Exception:
                            pass  # cleanup

                    # Clean up any partial files
                    if os.path.exists(output_template):
                        try:
                            os.remove(output_template)
                        except Exception:
                            pass  # cleanup

                    # If this is not the last strategy, continue to next
                    if i < len(strategies) - 1:
                        continue
                    else:
                        error_logger.error(
                            f"❌ All YouTube strategies failed with errors for {url}"
                        )
                        return None, None

            # This should not be reached, but just in case
            return None, None

        # For non-YouTube URLs, use the standard approach
        try:
            error_logger.info(
                f"Starting yt-dlp download with args: {' '.join(yt_dlp_args)}"
            )  # Log full command
            process = await asyncio.create_subprocess_exec(
                *yt_dlp_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=90.0
            )  # Increased timeout

            if process.returncode == 0:
                if os.path.exists(output_template):
                    error_logger.info(f"Download successful: {output_template}")
                    if platform == Platform.TIKTOK:
                        # The caller fetches the full title from tikwm; yt-dlp's
                        # --get-title truncates it and often times out on TikTok.
                        return output_template, None
                    return output_template, await self._get_video_title(url)
                else:
                    error_logger.warning(
                        f"Download completed but file not found: {output_template}"
                    )
            else:
                reason = _summarize_ytdlp_error(stderr.decode(errors="replace"))
                # TikTok has a tikwm fallback, so a yt-dlp failure is not final there;
                # the caller reports an error only if every strategy fails.
                log = error_logger.warning if platform == Platform.TIKTOK else error_logger.error
                log(f"yt-dlp download failed for {url}: {reason}")

        except (asyncio.TimeoutError, Exception) as e:
            log = error_logger.warning if platform == Platform.TIKTOK else error_logger.error
            log(f"Generic download error for {url}: {e!r}")
            if "process" in locals() and process.returncode is None:
                try:
                    process.kill()
                    await process.wait()
                except Exception:
                    pass  # cleanup

        return None, None

    def _is_story_url(self, url: str) -> bool:
        """Detect if the URL is a story (Instagram, Facebook, etc)."""
        # Add more patterns as needed for other platforms
        story_patterns = [
            r"instagram\.com/stories/",
            r"facebook\.com/stories/",
            r"snapchat\.com/add/",  # Snapchat stories
            r"tiktok\.com/@[\w\.-]+/story/",  # TikTok stories
            r"youtube\.com/stories/",
            r"youtu\.be/stories/",
        ]
        for pattern in story_patterns:
            if re.search(pattern, url, re.IGNORECASE):
                return True
        return False

    # Non-video tiktok.com pages that show up in share text, e.g. the
    # "Download TikTok Lite: https://www.tiktok.com/tiktoklite" promo line.
    _TIKTOK_NON_CONTENT_PATHS = frozenset(
        {"", "tiktoklite", "lite", "download", "app", "about", "legal", "foryou"}
    )

    @classmethod
    def _is_non_content_url(cls, url: str) -> bool:
        """Detect promo/landing links that can never yield media."""
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com"):
            first_segment = parsed.path.strip("/").split("/", 1)[0].lower()
            return first_segment in cls._TIKTOK_NON_CONTENT_PATHS
        return False


def _summarize_ytdlp_error(stderr_text: str) -> str:
    """Return the meaningful ERROR line(s) of yt-dlp stderr (drops WARNING noise)."""
    lines = [line.strip() for line in stderr_text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    summary = " | ".join(errors or lines[-3:])
    if "Log in for access" in summary or "--cookies" in summary:
        summary += " [age-restricted: add data/tiktok_cookies.txt or TIKTOK_COOKIES_FILE]"
    return summary[:1000] or "no output"


def setup_video_handlers(
    application: Any,
    extract_urls_func: Optional[Callable[..., Any]] = None,
    config_manager: Optional[Any] = None,
) -> None:
    """Set up video handlers with improved configuration."""
    # Check if handler is already registered to prevent duplicates
    if hasattr(application, "_video_handler_set"):
        general_logger.warning(
            "Video handler already registered, skipping duplicate registration"
        )
        return

    general_logger.info("Initializing video downloader...")
    video_downloader = VideoDownloader(
        download_path="downloads",
        extract_urls_func=extract_urls_func,
        config_manager=config_manager,
    )

    application.bot_data["video_downloader"] = video_downloader

    # Use the supported platforms from const.py
    video_pattern = "|".join(VideoPlatforms.SUPPORTED_PLATFORMS)
    general_logger.info(f"Setting up video handler with pattern: {video_pattern}")

    # Add the video handler with high priority
    def debug_video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Any:
        message_text = update.message.text if update.message else "No message"
        general_logger.info(f"🎬 VIDEO HANDLER TRIGGERED for message: {message_text}")
        return video_downloader.handle_video_link(update, context)

    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(video_pattern),
            debug_video_handler,
            block=False,
        ),
        group=1,  # Higher priority group
    )

    # Add music platform auto-download handler
    from modules.const import MusicPlatforms

    music_pattern = "|".join(re.escape(d) for d in MusicPlatforms.AUTO_DOWNLOAD_DOMAINS)
    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(music_pattern),
            video_downloader.handle_music_platform_link,
            block=False,
        ),
        group=1,
    )
    general_logger.info(
        f"Music platform handler registered for: {', '.join(MusicPlatforms.AUTO_DOWNLOAD_DOMAINS)}"
    )

    # Add inline query handler for YouTube Music, TikTok, cat photos, and song search
    application.add_handler(InlineQueryHandler(video_downloader.handle_inline_query))
    general_logger.info(
        "Inline query handler registered (music, youtube shorts, tiktok, cat, song search)"
    )

    # Mark as registered to prevent duplicates
    application._video_handler_set = True

    general_logger.info("Video handler setup complete")
