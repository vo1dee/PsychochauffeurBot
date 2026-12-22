"""Photo-post support for TikTok slideshows and X/Twitter photo/mixed tweets.

yt-dlp only understands video, so photo posts (TikTok "photo mode" carousels,
X tweets with only pictures) fail in the regular video pipeline. This module
looks them up through public JSON mirrors instead:

* TikTok: tikwm.com returns ``data.images`` for photo posts, plus the
  background sound under ``data.music`` / ``data.music_info``.
* X/Twitter: api.fxtwitter.com (with api.vxtwitter.com as a fallback) returns
  the tweet's media list. Tweets with photos (alone or mixed with videos/GIFs)
  or with several videos/GIFs are sent as one album; single-video tweets stay
  on the yt-dlp path (yt-dlp would only fetch one item of a multi-video tweet).

The parse_* functions are pure so they can be unit-tested without network.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import aiofiles
import httpx

from modules.http_client import get_http_client
from modules.logger import error_logger
from modules.telegram_files import max_upload_bytes

# Telegram allows at most 10 items per media group.
MEDIA_GROUP_LIMIT = 10
# Telegram rejects photo uploads above 10 MB; the video limit depends on the Bot API
# server (50 MB cloud, 2000 MB local), see modules/telegram_files.py.
MAX_PHOTO_BYTES = 10 * 1024 * 1024

_X_HOSTS = (
    "x.com",
    "twitter.com",
    "fixupx.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "fixvx.com",
    "nitter.net",
)
_TIKTOK_HOSTS = ("tiktok.com",)
_STATUS_ID_RE = re.compile(r"/status(?:es)?/(\d+)")

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class PostAudio:
    """Background sound attached to a photo post."""

    url: str
    title: str | None = None
    performer: str | None = None


@dataclass
class MediaItem:
    """One photo, video, or GIF of a post; ``path`` is set once downloaded."""

    kind: str  # "photo", "video", or "gif"
    url: str
    path: str | None = None
    width: int | None = None
    height: int | None = None


@dataclass
class ImagePost:
    """A post with photos (optionally mixed with videos) resolved to direct URLs."""

    platform: str  # "tiktok" or "x"
    media: list[MediaItem]
    title: str | None = None
    audio: PostAudio | None = None

    @property
    def image_urls(self) -> list[str]:
        return [m.url for m in self.media if m.kind == "photo"]

    @property
    def downloaded(self) -> list[MediaItem]:
        return [m for m in self.media if m.path]

    @property
    def paths(self) -> list[str]:
        return [m.path for m in self.media if m.path]


def _host_matches(url: str, hosts: tuple) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_x_url(url: str) -> bool:
    return _host_matches(url, _X_HOSTS) and bool(_STATUS_ID_RE.search(url))


def is_tiktok_url(url: str) -> bool:
    return _host_matches(url, _TIKTOK_HOSTS)


def extract_x_status_id(url: str) -> str | None:
    match = _STATUS_ID_RE.search(urlparse(url).path)
    return match.group(1) if match else None


def _x_large_image(url: str) -> str:
    """Request the 'large' rendition (≤2048px) of a pbs.twimg.com image.

    'orig' can exceed Telegram's photo size/dimension limits; the default
    (no name param) is a downscaled 'medium'.
    """
    if "pbs.twimg.com/media/" not in url:
        return url
    base = url.split("?", 1)[0]
    return f"{base}?name=large"


def parse_tikwm_images(data: dict[str, Any]) -> ImagePost | None:
    """Build an ImagePost from a tikwm ``/api/`` response, or None for videos."""
    if not isinstance(data, dict) or data.get("code") != 0:
        return None
    payload = data.get("data") or {}
    images = [u for u in (payload.get("images") or []) if isinstance(u, str) and u]
    if not images:
        return None

    audio: PostAudio | None = None
    music_info = payload.get("music_info") or {}
    audio_url = payload.get("music") or music_info.get("play")
    if isinstance(audio_url, str) and audio_url:
        audio = PostAudio(
            url=audio_url,
            title=music_info.get("title") or None,
            performer=music_info.get("author") or None,
        )

    return ImagePost(
        platform="tiktok",
        media=[MediaItem("photo", u) for u in images],
        title=(payload.get("title") or "").strip() or None,
        audio=audio,
    )


_TRAILING_TCO_RE = re.compile(r"(?:\s|^)https?://t\.co/[A-Za-z0-9]+\s*$")


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _is_x_gif_entry(entry: dict[str, Any]) -> bool:
    """Return True if an fxtwitter/vxtwitter media entry is a native X/Twitter GIF."""
    entry_type = entry.get("type")
    if entry_type == "gif":
        return True
    if entry_type == "video":
        url = entry.get("url")
        if isinstance(url, str) and "/tweet_video/" in url:
            return True
    return False


def _entry_dimensions(entry: dict[str, Any]) -> tuple[int | None, int | None]:
    raw_size = entry.get("size")
    size: dict[str, Any] = raw_size if isinstance(raw_size, dict) else {}
    width = _positive_int(entry.get("width")) or _positive_int(size.get("width"))
    height = _positive_int(entry.get("height")) or _positive_int(size.get("height"))
    return width, height


def _has_meaningful_tweet_text(
    text: Any,
    *,
    strip_trailing_tco: bool = False,
    has_quote: bool = False,
    has_poll: bool = False,
    has_article: bool = False,
) -> bool:
    """Return True when a tweet carries text or embedded context (quote/poll/article)."""
    if has_quote or has_poll or has_article:
        return True
    if not isinstance(text, str):
        return False
    cleaned = text.strip()
    if strip_trailing_tco and cleaned:
        cleaned = _TRAILING_TCO_RE.sub("", cleaned).strip()
    return bool(cleaned)


def _x_post(items: list[MediaItem], text: Any) -> ImagePost | None:
    """Tweets with photos, GIFs, or several items become a post.

    A single regular video (or no media) → None: that stays on the yt-dlp video path.
    """
    if len(items) < 2 and not any(m.kind in ("photo", "gif") for m in items):
        return None
    return ImagePost(
        platform="x",
        media=items,
        title=(text or "").strip() or None,
    )


def _extract_fxtwitter_items(tweet: dict[str, Any]) -> list[MediaItem]:
    media = tweet.get("media") or {}
    entries = media.get("all") or ((media.get("photos") or []) + (media.get("videos") or []))
    items: list[MediaItem] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not url:
            continue
        width, height = _entry_dimensions(entry)
        if entry.get("type") == "photo":
            items.append(MediaItem("photo", _x_large_image(url), width=width, height=height))
        elif _is_x_gif_entry(entry):
            items.append(MediaItem("gif", url, width=width, height=height))
        elif entry.get("type") == "video":
            items.append(MediaItem("video", url, width=width, height=height))
    return items


def _extract_vxtwitter_items(data: dict[str, Any]) -> list[MediaItem]:
    items: list[MediaItem] = []
    for entry in data.get("media_extended") or []:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not url:
            continue
        width, height = _entry_dimensions(entry)
        if entry.get("type") == "image":
            items.append(MediaItem("photo", _x_large_image(url), width=width, height=height))
        elif _is_x_gif_entry(entry):
            items.append(MediaItem("gif", url, width=width, height=height))
        elif entry.get("type") == "video":
            items.append(MediaItem("video", url, width=width, height=height))
    return items


def parse_fxtwitter(data: dict[str, Any]) -> ImagePost | None:
    """Build a post from an api.fxtwitter.com response.

    Returns None for a single regular-video tweet — it stays on the yt-dlp video path.
    Single GIFs, photo tweets, mixed tweets, and multi-video tweets keep every item in order.
    """
    if not isinstance(data, dict):
        return None
    tweet = data.get("tweet") or {}
    if not isinstance(tweet, dict):
        return None
    return _x_post(_extract_fxtwitter_items(tweet), tweet.get("text"))


def parse_vxtwitter(data: dict[str, Any]) -> ImagePost | None:
    """Build a post from an api.vxtwitter.com response."""
    if not isinstance(data, dict):
        return None
    return _x_post(_extract_vxtwitter_items(data), data.get("text"))


def parse_fxtwitter_textless_gif(data: dict[str, Any]) -> ImagePost | None:
    """Build a GIF-only ImagePost from api.fxtwitter.com when the tweet has no text/context."""
    if not isinstance(data, dict):
        return None
    tweet = data.get("tweet")
    if not isinstance(tweet, dict):
        return None

    text = tweet.get("text")
    strip_tco = False
    if text is None and isinstance(tweet.get("raw_text"), dict):
        text = tweet["raw_text"].get("text")
        strip_tco = True

    if _has_meaningful_tweet_text(
        text,
        strip_trailing_tco=strip_tco,
        has_quote=bool(tweet.get("quote")),
        has_poll=bool(tweet.get("poll")),
        has_article=bool(tweet.get("article")),
    ):
        return None

    items = _extract_fxtwitter_items(tweet)
    if not items or not all(m.kind == "gif" for m in items):
        return None
    return ImagePost(platform="x", media=items, title=None)


def parse_vxtwitter_textless_gif(data: dict[str, Any]) -> ImagePost | None:
    """Build a GIF-only ImagePost from api.vxtwitter.com when the tweet has no text/context."""
    if not isinstance(data, dict):
        return None
    if _has_meaningful_tweet_text(
        data.get("text"),
        strip_trailing_tco=True,
        has_quote=bool(data.get("qrt")),
        has_poll=bool(data.get("pollData")),
    ):
        return None

    items = _extract_vxtwitter_items(data)
    if not items or not all(m.kind == "gif" for m in items):
        return None
    return ImagePost(platform="x", media=items, title=None)


async def _get_json(url: str, timeout: float = 15) -> dict[str, Any] | None:
    try:
        client = get_http_client()
        response = await client.get(
            url,
            headers={"User-Agent": _BROWSER_UA, "Accept": "application/json"},
            timeout=timeout,
        )
        if response.status_code != 200:
            error_logger.warning(f"{url} returned HTTP {response.status_code}")
            return None
        return response.json()
    except (TimeoutError, httpx.HTTPError, ValueError) as e:
        error_logger.warning(f"JSON fetch failed for {url}: {e!r}")
        return None


async def fetch_x_image_post(url: str) -> ImagePost | None:
    """Resolve an X/Twitter status URL to its media (None for a single regular video)."""
    status_id = extract_x_status_id(url)
    if not status_id:
        return None
    data = await _get_json(f"https://api.fxtwitter.com/status/{status_id}")
    if data is not None and data.get("code") == 200:
        # fxtwitter answered authoritatively; don't second-guess a video tweet.
        return parse_fxtwitter(data)
    data = await _get_json(f"https://api.vxtwitter.com/Twitter/status/{status_id}")
    return parse_vxtwitter(data) if data else None


async def fetch_x_textless_gif_post(url: str, timeout: float = 5.0) -> ImagePost | None:
    """Resolve an X/Twitter status URL if it is a textless GIF-only tweet, else None."""
    status_id = extract_x_status_id(url)
    if not status_id:
        return None
    data = await _get_json(f"https://api.fxtwitter.com/status/{status_id}", timeout=timeout)
    if data is not None and data.get("code") == 200:
        return parse_fxtwitter_textless_gif(data)
    data = await _get_json(f"https://api.vxtwitter.com/Twitter/status/{status_id}", timeout=timeout)
    return parse_vxtwitter_textless_gif(data) if data else None


# Photos above this size/side are re-encoded before upload: Telegram downscales
# photos to 2560px anyway, and smaller uploads avoid Bot API timeouts.
_PHOTO_MAX_SIDE = 2560
_PHOTO_REENCODE_BYTES = 2 * 1024 * 1024


def _normalize_image(raw: bytes) -> tuple:
    """Return (bytes, ext) ready for sendPhoto.

    JPEG/PNG under the size and dimension caps pass through untouched; anything
    else (WebP/HEIC, oversized, huge dimensions) is re-encoded as a JPEG of at
    most 2560px on the long side.
    """
    is_jpeg = raw[:3] == b"\xff\xd8\xff"
    is_png = raw[:8] == b"\x89PNG\r\n\x1a\n"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            small_enough = max(img.size) <= _PHOTO_MAX_SIDE and len(raw) <= _PHOTO_REENCODE_BYTES
            if (is_jpeg or is_png) and small_enough:
                return raw, "jpg" if is_jpeg else "png"
            img = img.convert("RGB")
            img.thumbnail((_PHOTO_MAX_SIDE, _PHOTO_MAX_SIDE))
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=88, optimize=True)
            return out.getvalue(), "jpg"
    except Exception as e:  # unknown format / no Pillow: let Telegram decide
        error_logger.warning(f"Image conversion failed, sending as-is: {e!r}")
        return raw, "png" if is_png else "jpg"


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


async def download_media(items: list[MediaItem], download_dir: str, prefix: str, referer: str | None = None) -> None:
    """Stream media items concurrently to disk, setting ``item.path``; failures stay None."""
    os.makedirs(download_dir, exist_ok=True)
    headers = {"User-Agent": _BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    semaphore = asyncio.Semaphore(4)

    async def fetch_one(client: httpx.AsyncClient, index: int, item: MediaItem) -> None:
        is_video_stream = item.kind in ("video", "gif")
        limit = max_upload_bytes() if is_video_stream else MAX_PHOTO_BYTES
        stem = os.path.join(download_dir, f"{prefix}_{uuid.uuid4().hex[:8]}_{index:02d}")
        dest_path = f"{stem}.mp4" if is_video_stream else f"{stem}.tmp"
        total_bytes = 0
        downloaded_ok = False
        async with semaphore:
            try:
                async with client.stream(
                    "GET",
                    item.url,
                    headers=headers,
                    timeout=120.0 if is_video_stream else 30.0,
                ) as response:
                    if response.status_code != 200:
                        error_logger.warning(f"Media {index} download returned HTTP {response.status_code}")
                        return
                    try:
                        content_length = int(response.headers.get("content-length") or 0)
                    except ValueError:
                        content_length = 0
                    if content_length > limit:
                        error_logger.warning(f"Media {index} too large for Telegram, skipped")
                        return
                    async with aiofiles.open(dest_path, "wb") as f:
                        async for chunk in response.aiter_bytes(65536):
                            total_bytes += len(chunk)
                            if total_bytes > limit:
                                error_logger.warning(f"Media {index} too large for Telegram, skipped")
                                return
                            await f.write(chunk)
                    downloaded_ok = total_bytes > 0
            except (TimeoutError, httpx.HTTPError, OSError) as e:
                error_logger.warning(f"Media {index} download failed: {e!r}")
                return
            finally:
                if not downloaded_ok:
                    _remove_quietly(dest_path)

        if is_video_stream:
            item.path = dest_path
            return

        try:
            async with aiofiles.open(dest_path, "rb") as f:
                raw = await f.read()
            raw, ext = await asyncio.to_thread(_normalize_image, raw)
            if len(raw) > limit:
                error_logger.warning(f"Media {index} too large for Telegram, skipped")
                return
            path = f"{stem}.{ext}"
            async with aiofiles.open(path, "wb") as f:
                await f.write(raw)
            item.path = path
        except OSError as e:
            error_logger.warning(f"Media {index} save failed: {e!r}")
        finally:
            _remove_quietly(dest_path)

    client = get_http_client()
    await asyncio.gather(*(fetch_one(client, i, m) for i, m in enumerate(items)))


async def download_file(url: str, path: str, timeout: float = 60) -> bool:
    """Stream a URL to disk. Returns True when a non-empty file was written."""
    try:
        client = get_http_client()
        async with client.stream(
            "GET",
            url,
            headers={"User-Agent": _BROWSER_UA},
            timeout=timeout,
        ) as response:
            if response.status_code != 200:
                error_logger.warning(f"Download {url[:80]} returned HTTP {response.status_code}")
                return False
            async with aiofiles.open(path, "wb") as f:
                async for chunk in response.aiter_bytes(65536):
                    await f.write(chunk)
    except (TimeoutError, httpx.HTTPError, OSError) as e:
        _remove_quietly(path)
        error_logger.warning(f"Download {url[:80]} failed: {e!r}")
        return False
    if await asyncio.to_thread(os.path.exists, path) and await asyncio.to_thread(os.path.getsize, path) > 0:
        return True
    _remove_quietly(path)
    return False
