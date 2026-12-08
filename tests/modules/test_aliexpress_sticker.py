"""
Tests for the AliExpress dog sticker: sent for user messages and for assistant (GPT) replies
that contain an AliExpress link.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.const import Stickers
from modules.url_processor import contains_aliexpress_url, send_aliexpress_sticker_if_needed


class TestContainsAliexpressUrl:
    @pytest.mark.parametrize(
        "text",
        [
            "глянь https://aliexpress.com/item/123.html",
            "https://www.aliexpress.com/item/1.html",
            "https://m.aliexpress.com/item/1.html",
            "https://a.aliexpress.com/_abc",
            "https://WWW.AliExpress.com/item/1.html",
            "[товар](https://www.aliexpress.com/item/1.html)",
            "ось NanoKVM: https://ja.aliexpress.com/i/1005008597602453.html",
            "NanoKVM-PCIe: https://de.aliexpress.com/item/1005008498803039.html",
            "https://aliexpress.ru/item/1.html",
            "https://aliexpress.com",
        ],
    )
    def test_detects_aliexpress_links(self, text):
        assert contains_aliexpress_url(text)

    @pytest.mark.parametrize(
        "text",
        [
            None,
            "",
            "без посилань",
            "https://example.com/aliexpress.com/item",
            "https://notaliexpress.com/item",
            "https://aliexpress.com.evil.example/item",
            "aliexpress.com без протоколу",
        ],
    )
    def test_ignores_other_text(self, text):
        assert not contains_aliexpress_url(text)


class TestSendAliexpressStickerIfNeeded:
    @pytest.mark.asyncio
    async def test_sends_sticker(self):
        message = MagicMock()
        message.reply_sticker = AsyncMock()
        assert await send_aliexpress_sticker_if_needed(message, "https://aliexpress.com/item/1.html")
        message.reply_sticker.assert_awaited_once_with(sticker=Stickers.ALIEXPRESS)

    @pytest.mark.asyncio
    async def test_no_link_no_sticker(self):
        message = MagicMock()
        message.reply_sticker = AsyncMock()
        assert not await send_aliexpress_sticker_if_needed(message, "https://example.com")
        message.reply_sticker.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sticker_error_is_swallowed(self):
        message = MagicMock()
        message.reply_sticker = AsyncMock(side_effect=Exception("boom"))
        assert not await send_aliexpress_sticker_if_needed(message, "https://aliexpress.com/item/1.html")


def _make_update(text: str) -> MagicMock:
    update = MagicMock()
    update.message.text = text
    update.message.caption = None
    update.message.message_id = 10
    update.message.date = datetime.now(UTC)
    update.message.from_user.is_bot = False
    update.message.reply_sticker = AsyncMock()
    update.message.reply_text = AsyncMock()
    update.effective_chat.id = -100123
    update.effective_chat.type = "supergroup"
    update.effective_chat.title = "Test chat"
    update.effective_user.id = 42
    update.effective_user.first_name = "Tester"
    update.effective_user.username = "tester"
    return update


class TestUserMessageSticker:
    """The existing user-message flow keeps sending the sticker."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("дивись https://www.aliexpress.com/item/1.html", True),
            ("дивись https://example.com/item/1.html", False),
        ],
    )
    async def test_handle_message_logging(self, text, expected):
        from modules import message_handler

        update = _make_update(text)
        with (
            patch.object(message_handler.chat_streamer, "stream_message", new=AsyncMock()),
            patch.object(message_handler, "_maybe_react_to_message", new=AsyncMock()),
            patch.object(message_handler.Database, "save_message", new=AsyncMock()),
        ):
            await message_handler.handle_message_logging(update, MagicMock())

        if expected:
            update.message.reply_sticker.assert_awaited_once_with(sticker=Stickers.ALIEXPRESS)
        else:
            update.message.reply_sticker.assert_not_awaited()


class TestAssistantReplySticker:
    """A GPT reply with an AliExpress link is followed by the same sticker."""

    async def _run_gpt_response(self, response_text: str):
        from modules import gpt

        update = _make_update("порадь щось на алі")
        sent_message = MagicMock()
        sent_message.message_id = 11
        sent_message.reply_sticker = AsyncMock()

        config_manager = MagicMock()
        config_manager.get_config = AsyncMock(return_value={})
        context = MagicMock()
        context.bot.username = "TestBot"
        context.bot_data = {}

        with (
            patch.object(gpt, "get_shared_config_manager", return_value=config_manager),
            patch.object(gpt, "get_context_messages", new=AsyncMock(return_value=[])),
            patch.object(gpt, "_complete_with_tools", new=AsyncMock(return_value=response_text)),
            patch.object(gpt, "_reply_markdown_or_plain", new=AsyncMock(return_value=sent_message)) as reply,
            patch("modules.utils.chat_history_manager"),
        ):
            await gpt.gpt_response(update, context, response_type="command")

        reply.assert_awaited_once()
        return update, sent_message

    @pytest.mark.asyncio
    async def test_sticker_sent_after_reply_with_aliexpress_link(self):
        update, sent_message = await self._run_gpt_response(
            "Ось NanoKVM на Алі: https://ja.aliexpress.com/i/1005008597602453.html"
        )
        sent_message.reply_sticker.assert_awaited_once_with(sticker=Stickers.ALIEXPRESS)
        update.message.reply_sticker.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_sticker_for_reply_without_aliexpress_link(self):
        update, sent_message = await self._run_gpt_response("Ось варіант: https://example.com/item")
        sent_message.reply_sticker.assert_not_awaited()
        update.message.reply_sticker.assert_not_awaited()
