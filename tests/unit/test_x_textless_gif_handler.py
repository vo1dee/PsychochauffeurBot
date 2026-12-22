"""Tests for automatic textless X/Twitter GIF extraction in message URL processing and download button."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.handlers.message_handlers import process_urls
from modules.keyboards import button_callback


def _make_update(chat_id: int = -1001, user_id: int = 42, username: str = "alice"):
    message = MagicMock(message_id=10, reply_to_message=None)
    message.reply_text = AsyncMock()
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test"),
        effective_user=SimpleNamespace(id=user_id, username=username, first_name="Alice"),
        message=SimpleNamespace(
            from_user=SimpleNamespace(id=user_id, username=username, first_name="Alice"),
            message_id=10,
            reply_to_message=None,
            reply_text=message.reply_text,
            delete=AsyncMock(),
        ),
    )


class TestProcessUrlsTextlessXGif:
    @pytest.mark.asyncio
    async def test_bare_textless_gif_skips_fixupx_repost_and_deletes_original(self):
        vd = MagicMock()
        vd.try_send_x_textless_gif = AsyncMock(return_value=True)
        update = _make_update()
        context = SimpleNamespace(bot_data={"video_downloader": vd})
        url = "https://fixupx.com/user/status/123"

        with (
            patch("modules.handlers.message_handlers.construct_and_send_message", AsyncMock()) as send_fixup,
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            await process_urls(update, context, [url], url)

        vd.try_send_x_textless_gif.assert_awaited_once_with(update, context, url, delete_original=True)
        send_fixup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_textless_gif_with_user_commentary_keeps_original(self):
        vd = MagicMock()
        vd.try_send_x_textless_gif = AsyncMock(return_value=True)
        update = _make_update()
        context = SimpleNamespace(bot_data={"video_downloader": vd})
        url = "https://fixupx.com/user/status/123"

        with patch("modules.handlers.message_handlers.construct_and_send_message", AsyncMock()) as send_fixup:
            await process_urls(update, context, [url], f"me every Monday {url}")

        vd.try_send_x_textless_gif.assert_awaited_once_with(update, context, url, delete_original=False)
        send_fixup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_textless_gif_with_unmodified_link_keeps_original(self):
        """A message with another (unmodified) link must NOT delete the user's message."""
        vd = MagicMock()
        vd.try_send_x_textless_gif = AsyncMock(return_value=True)
        update = _make_update()
        context = SimpleNamespace(bot_data={"video_downloader": vd})
        url = "https://fixupx.com/user/status/123"

        with patch("modules.handlers.message_handlers.construct_and_send_message", AsyncMock()) as send_fixup:
            await process_urls(update, context, [url], f"https://example.com/article {url}")

        vd.try_send_x_textless_gif.assert_awaited_once_with(update, context, url, delete_original=False)
        send_fixup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tweet_with_text_falls_back_to_fixupx(self):
        vd = MagicMock()
        vd.try_send_x_textless_gif = AsyncMock(return_value=False)
        update = _make_update()
        context = SimpleNamespace(bot_data={"video_downloader": vd})
        url = "https://fixupx.com/user/status/123"

        with (
            patch("modules.handlers.message_handlers.construct_and_send_message", AsyncMock()) as send_fixup,
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            await process_urls(update, context, [url], url)

        vd.try_send_x_textless_gif.assert_awaited_once()
        send_fixup.assert_awaited_once_with(-1001, "alice", url, [url], update, context)

    @pytest.mark.asyncio
    async def test_mixed_message_extracts_gif_and_keeps_other_link(self):
        gif_url = "https://fixupx.com/user/status/111"
        text_url = "https://fixupx.com/user/status/222"
        vd = MagicMock()
        vd.try_send_x_textless_gif = AsyncMock(side_effect=[True, False])
        update = _make_update()
        context = SimpleNamespace(bot_data={"video_downloader": vd})

        with (
            patch("modules.handlers.message_handlers.construct_and_send_message", AsyncMock()) as send_fixup,
            patch("modules.event_tracker.record_bot_event", AsyncMock()),
        ):
            await process_urls(update, context, [gif_url, text_url], f"{gif_url}\n{text_url}")

        assert vd.try_send_x_textless_gif.await_count == 2
        # Multi-link message never deletes original
        assert vd.try_send_x_textless_gif.await_args_list[0].kwargs["delete_original"] is False
        send_fixup.assert_awaited_once_with(-1001, "alice", text_url, [text_url], update, context)


class TestDownloadButtonCachedAnimation:
    @pytest.mark.asyncio
    async def test_download_button_sends_cached_animation(self):
        link = "https://fixupx.com/user/status/555"
        link_hash = "deadbeef"
        vd = MagicMock()
        vd.video_cache.get.return_value = {
            "file_id": "anim-555",
            "title": "nice gif",
            "media_kind": "animation",
        }

        query_msg = MagicMock(chat_id=123)
        query_msg.edit_text = AsyncMock()
        query = SimpleNamespace(
            data=f"download_video:{link_hash}",
            message=query_msg,
            answer=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        context = SimpleNamespace(
            bot=MagicMock(send_animation=AsyncMock()),
            bot_data={link_hash: link, "video_downloader": vd},
        )

        await button_callback(update, context)

        context.bot.send_animation.assert_awaited_once_with(
            chat_id=123,
            animation="anim-555",
            caption="🎞 nice gif",
        )
        query_msg.edit_text.assert_any_await("✅ Download complete!")
