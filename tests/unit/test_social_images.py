"""Tests for TikTok/X photo-post support."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules import social_images
from modules.social_images import ImagePost, MediaItem, PostAudio
from modules.video_downloader import VideoDownloader

TIKWM_PHOTO = {
    "code": 0,
    "msg": "success",
    "data": {
        "title": "my slideshow",
        "play": "https://cdn.example/sound.mp3",
        "music": "https://cdn.example/sound.mp3",
        "music_info": {"title": "original sound", "author": "someone"},
        "images": ["https://cdn.example/1.jpeg", "https://cdn.example/2.jpeg"],
    },
}
TIKWM_VIDEO = {
    "code": 0,
    "data": {"title": "a video", "play": "https://cdn.example/v.mp4"},
}


class TestParsers:
    def test_tikwm_photo_post(self):
        post = social_images.parse_tikwm_images(TIKWM_PHOTO)
        assert post is not None
        assert post.platform == "tiktok"
        assert post.image_urls == TIKWM_PHOTO["data"]["images"]
        assert post.title == "my slideshow"
        assert post.audio == PostAudio(
            url="https://cdn.example/sound.mp3",
            title="original sound",
            performer="someone",
        )

    def test_tikwm_video_is_not_photo_post(self):
        assert social_images.parse_tikwm_images(TIKWM_VIDEO) is None
        assert social_images.parse_tikwm_images({"code": -1, "msg": "limit"}) is None

    def test_fxtwitter_photos(self):
        data = {
            "code": 200,
            "tweet": {
                "text": "look",
                "media": {
                    "photos": [
                        {"type": "photo", "url": "https://pbs.twimg.com/media/AAA.jpg"},
                        {"type": "photo", "url": "https://pbs.twimg.com/media/BBB.png?name=orig"},
                    ]
                },
            },
        }
        post = social_images.parse_fxtwitter(data)
        assert post is not None
        assert post.image_urls == [
            "https://pbs.twimg.com/media/AAA.jpg?name=large",
            "https://pbs.twimg.com/media/BBB.png?name=large",
        ]
        assert post.title == "look"

    def test_fxtwitter_mixed_tweet_keeps_all_media_in_order(self):
        data = {
            "code": 200,
            "tweet": {
                "media": {
                    "all": [
                        {"type": "video", "url": "https://video.twimg.com/v.mp4"},
                        {"type": "photo", "url": "https://pbs.twimg.com/media/AAA.jpg"},
                        {"type": "gif", "url": "https://video.twimg.com/g.mp4"},
                    ],
                }
            },
        }
        post = social_images.parse_fxtwitter(data)
        assert post is not None
        assert [(m.kind, m.url) for m in post.media] == [
            ("video", "https://video.twimg.com/v.mp4"),
            ("photo", "https://pbs.twimg.com/media/AAA.jpg?name=large"),
            ("gif", "https://video.twimg.com/g.mp4"),
        ]

    def test_fxtwitter_video_only_tweet_stays_on_video_path(self):
        data = {
            "code": 200,
            "tweet": {
                "media": {
                    "all": [{"type": "video", "url": "https://video.twimg.com/x.mp4"}],
                    "videos": [{"type": "video", "url": "https://video.twimg.com/x.mp4"}],
                }
            },
        }
        assert social_images.parse_fxtwitter(data) is None
        assert social_images.parse_fxtwitter({"code": 200, "tweet": {"text": "hi"}}) is None

    def test_fxtwitter_multi_video_tweet_becomes_album(self):
        gifs = [{"type": "gif", "url": f"https://video.twimg.com/tweet_video/{i}.mp4"} for i in range(6)]
        data = {"code": 200, "tweet": {"text": "gifs", "media": {"all": gifs}}}
        post = social_images.parse_fxtwitter(data)
        assert post is not None
        assert [m.kind for m in post.media] == ["gif"] * 6
        assert post.title == "gifs"

    def test_fxtwitter_single_gif_becomes_post(self):
        data = {
            "code": 200,
            "tweet": {
                "text": "with caption",
                "media": {
                    "all": [
                        {
                            "type": "gif",
                            "url": "https://video.twimg.com/tweet_video/abc.mp4",
                            "width": 480,
                            "height": 270,
                        }
                    ]
                },
            },
        }
        post = social_images.parse_fxtwitter(data)
        assert post is not None
        assert len(post.media) == 1
        assert post.media[0].kind == "gif"
        assert post.media[0].width == 480
        assert post.media[0].height == 270
        assert post.title == "with caption"

    def test_vxtwitter(self):
        data = {
            "text": "pics",
            "media_extended": [{"type": "image", "url": "https://pbs.twimg.com/media/CCC.jpg"}],
        }
        post = social_images.parse_vxtwitter(data)
        assert post and post.image_urls == ["https://pbs.twimg.com/media/CCC.jpg?name=large"]
        data["media_extended"].append({"type": "video", "url": "https://v"})
        mixed = social_images.parse_vxtwitter(data)
        assert mixed and [m.kind for m in mixed.media] == ["photo", "video"]
        data["media_extended"].pop(0)
        assert social_images.parse_vxtwitter(data) is None
        data["media_extended"].append({"type": "gif", "url": "https://g"})
        multi = social_images.parse_vxtwitter(data)
        assert multi and [m.kind for m in multi.media] == ["video", "gif"]

    def test_parse_fxtwitter_gif_cases(self):
        gif_media = {
            "all": [
                {
                    "type": "gif",
                    "url": "https://video.twimg.com/tweet_video/only.mp4",
                    "width": 320,
                    "height": 240,
                }
            ]
        }
        # Textless single GIF -> extracted
        post = social_images.parse_fxtwitter_gif({"code": 200, "tweet": {"text": "", "media": gif_media}})
        assert post is not None
        assert len(post.media) == 1
        assert post.media[0].kind == "gif"
        assert post.media[0].width == 320 and post.media[0].height == 240
        assert post.title is None

        # Whitespace-only text -> extracted
        assert social_images.parse_fxtwitter_gif({"code": 200, "tweet": {"text": "   \n", "media": gif_media}})

        # raw_text fallback with only trailing t.co -> extracted; with real text -> captioned
        assert social_images.parse_fxtwitter_gif(
            {"code": 200, "tweet": {"raw_text": {"text": "https://t.co/abc123"}, "media": gif_media}}
        )
        lol = social_images.parse_fxtwitter_gif(
            {"code": 200, "tweet": {"raw_text": {"text": "lol https://t.co/abc123"}, "media": gif_media}}
        )
        assert lol is not None and lol.title == "lol"

        # Text present -> becomes the title used as caption
        captioned = social_images.parse_fxtwitter_gif({"code": 200, "tweet": {"text": "caption", "media": gif_media}})
        assert captioned is not None and captioned.title == "caption"

        # Quote tweet, poll, or article present -> None (preserve context)
        assert (
            social_images.parse_fxtwitter_gif(
                {"code": 200, "tweet": {"text": "", "quote": {"text": "quoted"}, "media": gif_media}}
            )
            is None
        )
        assert (
            social_images.parse_fxtwitter_gif(
                {"code": 200, "tweet": {"text": "", "poll": {"choices": []}, "media": gif_media}}
            )
            is None
        )
        assert (
            social_images.parse_fxtwitter_gif(
                {"code": 200, "tweet": {"text": "", "article": {"title": "a"}, "media": gif_media}}
            )
            is None
        )

        # Regular video, photo, or mixed media -> None
        assert (
            social_images.parse_fxtwitter_gif(
                {
                    "code": 200,
                    "tweet": {
                        "text": "",
                        "media": {"all": [{"type": "video", "url": "https://video.twimg.com/ext_tw_video/1.mp4"}]},
                    },
                }
            )
            is None
        )
        assert (
            social_images.parse_fxtwitter_gif(
                {
                    "code": 200,
                    "tweet": {
                        "text": "",
                        "media": {
                            "all": [
                                {"type": "photo", "url": "https://pbs.twimg.com/media/A.jpg"},
                                {"type": "gif", "url": "https://video.twimg.com/tweet_video/only.mp4"},
                            ]
                        },
                    },
                }
            )
            is None
        )

    def test_parse_vxtwitter_gif_cases(self):
        vx_gif = {
            "text": "https://t.co/uOWb5HNsFD",
            "media_extended": [
                {
                    "type": "video",
                    "url": "https://video.twimg.com/tweet_video/FeU5fh1XkA0vDAE.mp4",
                    "size": {"width": 194, "height": 206},
                }
            ],
        }
        post = social_images.parse_vxtwitter_gif(vx_gif)
        assert post is not None
        assert len(post.media) == 1
        assert post.media[0].kind == "gif"
        assert post.media[0].width == 194 and post.media[0].height == 206

        assert post.title is None

        # Caption keeps its text but drops the media's own trailing t.co link
        captioned = social_images.parse_vxtwitter_gif({**vx_gif, "text": "reaction https://t.co/uOWb5HNsFD"})
        assert captioned is not None and captioned.title == "reaction"
        linked = social_images.parse_vxtwitter_gif({**vx_gif, "text": "https://t.co/link https://t.co/media"})
        assert linked is not None and linked.title == "https://t.co/link"
        # Quote, poll or article -> None
        assert social_images.parse_vxtwitter_gif({**vx_gif, "article": {"title": "a"}}) is None
        assert social_images.parse_vxtwitter_gif({**vx_gif, "pollData": {"options": []}}) is None
        # Quoted tweet -> None
        assert social_images.parse_vxtwitter_gif({**vx_gif, "qrt": {"text": "original"}}) is None

    @pytest.mark.asyncio
    async def test_fetch_x_gif_authoritative_fxtwitter_and_vx_fallback(self):
        # fxtwitter authoritative 200 without a GIF -> does NOT hit vxtwitter
        with patch.object(
            social_images,
            "_get_json",
            AsyncMock(return_value={"code": 200, "tweet": {"text": "hi", "media": {}}}),
        ) as get_json:
            assert await social_images.fetch_x_gif_post("https://x.com/u/status/123") is None
            assert get_json.await_count == 1

        # fxtwitter fails -> falls back to vxtwitter
        vx_payload = {
            "text": "https://t.co/media1",
            "media_extended": [{"type": "gif", "url": "https://video.twimg.com/tweet_video/g.mp4"}],
        }
        with patch.object(social_images, "_get_json", AsyncMock(side_effect=[None, vx_payload])) as get_json:
            post = await social_images.fetch_x_gif_post("https://fixupx.com/u/status/456")
            assert post is not None and post.media[0].kind == "gif"
            assert get_json.await_count == 2

    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://x.com/mannymarotta/status/2123771928464805991?s=46", "2123771928464805991"),
            ("https://fixupx.com/u/status/123/ua", "123"),
            ("https://d.fixupx.com/u/status/456", "456"),
            ("https://twitter.com/u/statuses/789", "789"),
        ],
    )
    def test_x_urls(self, url, expected):
        assert social_images.is_x_url(url)
        assert social_images.extract_x_status_id(url) == expected

    def test_non_x_urls(self):
        assert not social_images.is_x_url("https://x.com/user")
        assert not social_images.is_x_url("https://notx.com/u/status/1")

    def test_normalize_image_converts_webp(self):
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (4, 4), "red").save(buf, format="WEBP")
        data, ext = social_images._normalize_image(buf.getvalue())
        assert ext == "jpg" and data[:3] == b"\xff\xd8\xff"

    def test_normalize_image_shrinks_large_photos(self):
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (4000, 3000), "blue").save(buf, format="PNG")
        data, ext = social_images._normalize_image(buf.getvalue())
        assert ext == "jpg"
        with Image.open(BytesIO(data)) as img:
            assert max(img.size) == 2560

    def test_normalize_image_keeps_small_jpeg(self):
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (800, 600), "green").save(buf, format="JPEG")
        raw = buf.getvalue()
        assert social_images._normalize_image(raw) == (raw, "jpg")


@pytest.fixture
def downloader(tmp_path):
    with patch.object(VideoDownloader, "_verify_yt_dlp"):
        vd = VideoDownloader(download_path=str(tmp_path), extract_urls_func=lambda t: [])
    from modules.video_cache import VideoCache

    vd.video_cache = VideoCache(str(tmp_path / "video_cache.json"))
    return vd


def _make_items(tmp_path, kinds):
    items = []
    for i, kind in enumerate(kinds):
        p = tmp_path / f"m{i}.{'mp4' if kind == 'video' else 'jpg'}"
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 10)
        items.append(MediaItem(kind, f"https://cdn/{i}", path=str(p)))
    return items


class TestVideoDownloaderPhotoPosts:
    @pytest.mark.asyncio
    async def test_fetch_image_post_tiktok(self, downloader, tmp_path):
        async def fake_download(items, *args, **kwargs):
            for i, item in enumerate(items):
                path = tmp_path / f"{i}.jpg"
                path.write_bytes(b"\xff\xd8\xff")
                item.path = str(path)

        with (
            patch.object(downloader, "_fetch_tikwm_data", AsyncMock(return_value=TIKWM_PHOTO)),
            patch.object(social_images, "download_media", side_effect=fake_download),
        ):
            post = await downloader.fetch_image_post("https://vt.tiktok.com/ZSpErXFbh/")
        assert post is not None and len(post.paths) == 2 and post.audio

    @pytest.mark.asyncio
    async def test_fetch_image_post_tiktok_refetches_bad_signed_urls(self, downloader, tmp_path):
        """A photo whose signed CDN URL 403s is re-downloaded from a fresh tikwm URL."""
        fresh = {
            **TIKWM_PHOTO,
            "data": {
                **TIKWM_PHOTO["data"],
                "images": ["https://cdn.example/1b.jpeg", "https://cdn.example/2b.jpeg"],
            },
        }
        downloaded_urls = []

        async def fake_download(items, *args, **kwargs):
            for item in items:
                downloaded_urls.append(item.url)
                if item.url == "https://cdn.example/2.jpeg":  # bad signature -> 403
                    continue
                path = tmp_path / item.url.rsplit("/", 1)[-1]
                path.write_bytes(b"\xff\xd8\xff")
                item.path = str(path)

        tikwm = AsyncMock(side_effect=[TIKWM_PHOTO, fresh])
        with (
            patch.object(downloader, "_fetch_tikwm_data", tikwm),
            patch.object(social_images, "download_media", side_effect=fake_download),
            patch("modules.video_downloader.asyncio.sleep", AsyncMock()),
        ):
            post = await downloader.fetch_image_post("https://vt.tiktok.com/ZSpErXFbh/")

        assert post is not None
        assert [os.path.basename(p) for p in post.paths] == ["1.jpeg", "2b.jpeg"]
        assert downloaded_urls[2:] == ["https://cdn.example/2b.jpeg"]
        assert tikwm.await_args_list[1].kwargs == {"force": True}

    @pytest.mark.asyncio
    async def test_fetch_image_post_tiktok_video_returns_none(self, downloader):
        with patch.object(downloader, "_fetch_tikwm_data", AsyncMock(return_value=TIKWM_VIDEO)):
            assert await downloader.fetch_image_post("https://vt.tiktok.com/abc/") is None

    @pytest.mark.asyncio
    async def test_tikwm_fallback_skips_photo_posts(self, downloader):
        with (
            patch.object(downloader, "_fetch_tikwm_data", AsyncMock(return_value=TIKWM_PHOTO)),
            patch.object(social_images, "download_file", AsyncMock()) as dl,
        ):
            assert await downloader._download_tiktok_tikwm("https://vt.tiktok.com/a/") == (None, None)
        dl.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_album_with_sound_button(self, downloader, tmp_path):
        post = ImagePost(
            platform="tiktok",
            media=_make_items(tmp_path, ["photo"] * 12),
            audio=PostAudio(url="https://cdn/s.mp3", title="t", performer="p"),
        )
        bot = MagicMock()
        bot.send_media_group = AsyncMock(return_value=[SimpleNamespace(message_id=77)])
        bot.send_message = AsyncMock()
        ok = await downloader.send_image_post(bot, 1, post, "cap", source_url="https://vt.tiktok.com/x/")
        assert ok == "sent"
        assert bot.send_media_group.await_count == 2  # 10 + 2
        first_media = bot.send_media_group.await_args_list[0].kwargs["media"]
        assert len(first_media) == 10 and first_media[0].caption == "cap"
        assert first_media[1].caption is None
        msg_kwargs = bot.send_message.await_args.kwargs
        assert msg_kwargs["reply_to_message_id"] == 77
        callback = msg_kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        assert callback.startswith("ttaudio:")
        assert callback.split(":")[1] in downloader._post_audio_requests

    @pytest.mark.asyncio
    async def test_send_single_photo_attaches_button(self, downloader, tmp_path):
        post = ImagePost(
            platform="tiktok",
            media=_make_items(tmp_path, ["photo"]),
            audio=PostAudio(url="https://cdn/s.mp3"),
        )
        bot = MagicMock()
        bot.send_photo = AsyncMock()
        bot.send_message = AsyncMock()
        assert await downloader.send_image_post(bot, 1, post, "cap", source_url="u")
        assert bot.send_photo.await_args.kwargs["reply_markup"] is not None
        bot.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_timeout_is_reported_not_raised(self, downloader, tmp_path):
        from telegram.error import TimedOut

        post = ImagePost(platform="x", media=_make_items(tmp_path, ["photo"] * 12))
        bot = MagicMock()
        bot.send_media_group = AsyncMock(side_effect=[TimedOut(), [SimpleNamespace(message_id=2)]])
        assert await downloader.send_image_post(bot, 1, post, "cap") == "timed_out"
        assert bot.send_media_group.await_count == 2  # later parts still sent

    @pytest.mark.asyncio
    async def test_timeout_keeps_link_and_skips_video_fallback(self, downloader, tmp_path):
        post = ImagePost(platform="tiktok", media=_make_items(tmp_path, ["photo"]))
        message = MagicMock(reply_to_message=None)
        message.delete = AsyncMock()
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=1, type="private"),
            effective_user=SimpleNamespace(id=2, username="u", first_name="u"),
        )
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_chat_action = AsyncMock()
        with (
            patch.object(downloader, "fetch_image_post", AsyncMock(return_value=post)),
            patch.object(downloader, "send_image_post", AsyncMock(return_value="timed_out")),
        ):
            handled = await downloader._try_send_image_post(update, context, "https://vt.tiktok.com/x/")
        assert handled is True
        message.delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_mixed_x_album(self, downloader, tmp_path):
        from telegram import InputMediaPhoto, InputMediaVideo

        items = _make_items(tmp_path, ["photo", "video", "photo"])
        items.append(MediaItem("video", "https://cdn/failed"))  # download failed
        post = ImagePost(platform="x", media=items)
        bot = MagicMock()
        bot.send_media_group = AsyncMock(return_value=[SimpleNamespace(message_id=1)])
        bot.send_message = AsyncMock()
        assert await downloader.send_image_post(bot, 1, post, "cap", source_url="u")
        media = bot.send_media_group.await_args.kwargs["media"]
        assert [type(m) for m in media] == [InputMediaPhoto, InputMediaVideo, InputMediaPhoto]
        bot.send_message.assert_not_called()  # no sound button for X

    @pytest.mark.asyncio
    async def test_send_single_remaining_video(self, downloader, tmp_path):
        post = ImagePost(
            platform="x",
            media=[MediaItem("photo", "https://cdn/x")] + _make_items(tmp_path, ["video"]),
        )
        bot = MagicMock()
        bot.send_video = AsyncMock()
        assert await downloader.send_image_post(bot, 1, post, "cap")
        assert "video" in bot.send_video.await_args.kwargs

    @pytest.mark.asyncio
    async def test_send_single_gif_uses_send_animation_and_caches(self, downloader, tmp_path):
        gif_path = tmp_path / "anim.mp4"
        gif_path.write_bytes(b"mp4data")
        post = ImagePost(
            platform="x",
            media=[
                MediaItem("gif", "https://video.twimg.com/tweet_video/1.mp4", path=str(gif_path), width=400, height=300)
            ],
            title="caption",
        )
        bot = MagicMock()
        bot.send_animation = AsyncMock(return_value=SimpleNamespace(animation=SimpleNamespace(file_id="anim-file-1")))
        assert await downloader.send_image_post(bot, 1, post, "cap", source_url="https://x.com/u/status/1") == "sent"
        kwargs = bot.send_animation.await_args.kwargs
        assert kwargs["width"] == 400 and kwargs["height"] == 300
        cached = downloader.video_cache.get("https://x.com/u/status/1")
        assert cached is not None
        assert cached["media_kind"] == "animation"
        assert cached["file_id"] == "anim-file-1"
        await downloader.video_cache.flush()

    @pytest.mark.asyncio
    async def test_try_send_x_gif_downloads_sends_caches_and_deletes(self, downloader, tmp_path):
        url = "https://fixupx.com/u/status/777"
        post = ImagePost(
            platform="x",
            media=[MediaItem("gif", "https://video.twimg.com/tweet_video/777.mp4", width=300, height=200)],
            title="special delivery",
        )

        async def fake_download(items, download_dir, prefix, referer=None):
            p = tmp_path / "x_gif_00.mp4"
            p.write_bytes(b"mp4bytes")
            items[0].path = str(p)

        message = MagicMock(message_id=50, reply_to_message=SimpleNamespace(message_id=40))
        message.delete = AsyncMock()
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
            effective_user=SimpleNamespace(id=99, username="alice", first_name="Alice"),
        )
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_chat_action = AsyncMock()
        context.bot.send_animation = AsyncMock(
            return_value=SimpleNamespace(animation=SimpleNamespace(file_id="gif-id-777"))
        )

        with (
            patch.object(social_images, "fetch_x_gif_post", AsyncMock(return_value=post)),
            patch.object(social_images, "download_media", side_effect=fake_download),
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            handled = await downloader.try_send_x_gif(update, context, url, delete_original=True)

        assert handled is True
        kwargs = context.bot.send_animation.await_args.kwargs
        assert kwargs["chat_id"] == -1001
        assert kwargs["reply_to_message_id"] == 40
        assert kwargs["width"] == 300 and kwargs["height"] == 200
        assert "Посилання" in kwargs["caption"]
        assert "special delivery" in kwargs["caption"]
        message.delete.assert_awaited_once()
        # Temp file cleaned up
        assert not (tmp_path / "x_gif_00.mp4").exists()
        # Cached as animation
        cached = downloader.video_cache.get("https://x.com/u/status/777")
        assert cached is not None and cached["media_kind"] == "animation" and cached["file_id"] == "gif-id-777"
        assert cached["title"] == "special delivery"
        await downloader.video_cache.flush()

    @pytest.mark.asyncio
    async def test_try_send_x_gif_uses_cache_and_keeps_commentary_message(self, downloader):
        url = "https://fixupx.com/u/status/888"
        downloader.video_cache.set(url, "cached-anim-888", None, "animation")
        post = ImagePost(
            platform="x",
            media=[MediaItem("gif", "https://video.twimg.com/tweet_video/888.mp4")],
            title=None,
        )
        message = MagicMock(message_id=60, reply_to_message=None)
        message.delete = AsyncMock()
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
            effective_user=SimpleNamespace(id=99, username="alice", first_name="Alice"),
        )
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_animation = AsyncMock()

        with (
            patch.object(social_images, "fetch_x_gif_post", AsyncMock(return_value=post)),
            patch.object(social_images, "download_media", AsyncMock()) as dl_mock,
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            handled = await downloader.try_send_x_gif(update, context, url, delete_original=False)

        assert handled is True
        dl_mock.assert_not_awaited()
        kwargs = context.bot.send_animation.await_args.kwargs
        assert kwargs["animation"] == "cached-anim-888"
        assert kwargs["reply_to_message_id"] == 60
        message.delete.assert_not_awaited()
        await downloader.video_cache.flush()

    @pytest.mark.asyncio
    async def test_try_send_x_gif_cache_timeout_does_not_double_send(self, downloader):
        from telegram.error import TimedOut

        url = "https://fixupx.com/u/status/999"
        downloader.video_cache.set(url, "cached-anim-999", None, "animation")
        post = ImagePost(
            platform="x",
            media=[MediaItem("gif", "https://video.twimg.com/tweet_video/999.mp4")],
            title=None,
        )
        message = MagicMock(message_id=70, reply_to_message=None)
        message.delete = AsyncMock()
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
            effective_user=SimpleNamespace(id=99, username="alice", first_name="Alice"),
        )
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_animation = AsyncMock(side_effect=TimedOut())

        with (
            patch.object(social_images, "fetch_x_gif_post", AsyncMock(return_value=post)),
            patch.object(social_images, "download_media", AsyncMock()) as dl_mock,
        ):
            handled = await downloader.try_send_x_gif(update, context, url, delete_original=True)

        assert handled is True
        dl_mock.assert_not_awaited()
        message.delete.assert_not_awaited()
        await downloader.video_cache.flush()

    @pytest.mark.asyncio
    async def test_try_send_x_gif_cache_bad_request_evicts_and_downloads(self, downloader, tmp_path):
        from telegram.error import BadRequest

        url = "https://fixupx.com/u/status/998"
        downloader.video_cache.set(url, "stale-anim-998", None, "animation")
        post = ImagePost(
            platform="x",
            media=[MediaItem("gif", "https://video.twimg.com/tweet_video/998.mp4")],
            title=None,
        )

        async def fake_download(items, download_dir, prefix, referer=None):
            p = tmp_path / "fresh_998.mp4"
            p.write_bytes(b"fresh")
            items[0].path = str(p)

        message = MagicMock(message_id=71, reply_to_message=None)
        message.delete = AsyncMock()
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
            effective_user=SimpleNamespace(id=99, username="alice", first_name="Alice"),
        )
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_chat_action = AsyncMock()
        context.bot.send_animation = AsyncMock(
            side_effect=[
                BadRequest("wrong file id"),
                SimpleNamespace(animation=SimpleNamespace(file_id="fresh-id-998")),
            ]
        )

        with (
            patch.object(social_images, "fetch_x_gif_post", AsyncMock(return_value=post)),
            patch.object(social_images, "download_media", side_effect=fake_download),
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            handled = await downloader.try_send_x_gif(update, context, url, delete_original=True)

        assert handled is True
        assert context.bot.send_animation.await_count == 2
        cached = downloader.video_cache.get(url)
        assert cached is not None and cached["file_id"] == "fresh-id-998"
        message.delete.assert_awaited_once()
        await downloader.video_cache.flush()

    @pytest.mark.asyncio
    async def test_audio_callback_sends_audio_and_removes_button_message(self, downloader):
        downloader._post_audio_requests["abcd1234"] = {
            "url": "https://cdn/s.mp3",
            "title": "t",
            "performer": "p",
            "source_url": "https://vt.tiktok.com/x/",
        }
        message = MagicMock(
            chat_id=5,
            message_id=10,
            photo=None,
            reply_to_message=SimpleNamespace(message_id=9),
        )
        message.delete = AsyncMock()
        update = SimpleNamespace(callback_query=SimpleNamespace(data="ttaudio:abcd1234", message=message))
        context = SimpleNamespace(bot=MagicMock())
        context.bot.send_audio = AsyncMock()

        async def fake_download(url, path, timeout=60):
            with open(path, "wb") as f:
                f.write(b"ID3")
            return True

        with patch.object(social_images, "download_file", side_effect=fake_download):
            await downloader.handle_post_audio_callback(update, context)

        kwargs = context.bot.send_audio.await_args.kwargs
        assert kwargs["reply_to_message_id"] == 9
        assert kwargs["title"] == "t" and kwargs["performer"] == "p"
        message.delete.assert_awaited_once()
        assert not [f for f in os.listdir(downloader.download_path) if f.endswith(".mp3")]


class TestSocialImagesHttpClient:
    """Tests for httpx streaming and JSON fetching in modules/social_images.py."""

    @pytest.mark.asyncio
    async def test_get_json_uses_shared_httpx_client(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"code": 200, "ok": True}
        client = MagicMock()
        client.get = AsyncMock(return_value=response)

        with patch("modules.social_images.get_http_client", return_value=client):
            data = await social_images._get_json("https://api.fxtwitter.com/status/1", timeout=10)

        assert data == {"code": 200, "ok": True}
        client.get.assert_awaited_once()
        assert client.get.await_args.kwargs["timeout"] == 10

    @pytest.mark.asyncio
    async def test_download_media_streams_and_cleans_up_oversized_partial(self, tmp_path):
        class StreamResponse:
            def __init__(self, status_code, chunks, headers=None):
                self.status_code = status_code
                self._chunks = chunks
                self.headers = headers or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, chunk_size=65536):
                assert chunk_size == 65536
                for chunk in self._chunks:
                    yield chunk

        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(buf, format="JPEG")
        valid_jpeg = buf.getvalue()

        items = [
            MediaItem("photo", "https://cdn.example/ok.jpg"),
            MediaItem("photo", "https://cdn.example/too_big.jpg"),
        ]

        def fake_stream(method, url, **kwargs):
            assert method == "GET"
            if url.endswith("ok.jpg"):
                return StreamResponse(200, [valid_jpeg[:10], valid_jpeg[10:]])
            return StreamResponse(200, [b"x" * 64, b"y" * 64])

        client = MagicMock()
        client.stream.side_effect = fake_stream

        with (
            patch("modules.social_images.get_http_client", return_value=client),
            patch.object(social_images, "MAX_PHOTO_BYTES", max(len(valid_jpeg), 100)),
        ):
            # Make the second item exceed the limit
            def fake_stream_sized(method, url, **kwargs):
                if url.endswith("ok.jpg"):
                    return StreamResponse(200, [valid_jpeg[:10], valid_jpeg[10:]])
                return StreamResponse(200, [b"x" * 80, b"y" * (len(valid_jpeg) + 100)])

            client.stream.side_effect = fake_stream_sized
            await social_images.download_media(items, str(tmp_path), prefix="test")

        assert items[0].path is not None and os.path.exists(items[0].path)
        assert items[1].path is None
        # No stray .tmp files left behind
        assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]

    @pytest.mark.asyncio
    async def test_download_file_streams_to_disk(self, tmp_path):
        class StreamResponse:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, chunk_size=65536):
                assert chunk_size == 65536
                yield b"hello "
                yield b"world"

        client = MagicMock()
        client.stream.return_value = StreamResponse()
        out_path = str(tmp_path / "audio.mp3")

        with patch("modules.social_images.get_http_client", return_value=client):
            ok = await social_images.download_file("https://cdn.example/a.mp3", out_path, timeout=45)

        assert ok is True
        assert open(out_path, "rb").read() == b"hello world"
        assert client.stream.call_args.kwargs["timeout"] == 45
