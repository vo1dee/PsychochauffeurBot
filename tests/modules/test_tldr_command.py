"""Tests for /tldr: reply mode and inline-link mode."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.handlers import tldr_command as tldr
from modules.handlers.tldr_command import _parse_args, tldr_command


@pytest.mark.parametrize(
    "args, expected",
    [
        ([], ("ukrainian", None)),
        (None, ("ukrainian", None)),
        (["english"], ("english", None)),
        (["https://example.com/a"], ("ukrainian", "https://example.com/a")),
        (["ORIGINAL", "https://example.com/a"], ("original", "https://example.com/a")),
        (["https://example.com/a", "english"], ("english", "https://example.com/a")),
        (["foo"], ("ukrainian", None)),
    ],
)
def test_parse_args(args, expected):
    assert _parse_args(args) == expected


def _make_update(reply_to=None):
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    message = MagicMock()
    message.reply_to_message = reply_to
    message.reply_text = AsyncMock(return_value=status_msg)
    update = MagicMock()
    update.message = message
    update.effective_chat = None
    return update, message, status_msg


def _make_context(args):
    context = MagicMock()
    context.args = args
    return context


@pytest.mark.asyncio
async def test_no_reply_no_link_shows_usage():
    update, message, _ = _make_update()
    with patch.object(tldr, "_fetch_url_text", new=AsyncMock()) as fetch:
        await tldr_command(update, _make_context([]))
    fetch.assert_not_called()
    assert "/tldr" in message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_inline_link_without_reply_is_summarized():
    update, _, status_msg = _make_update()
    with (
        patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value="page text")) as fetch,
        patch.object(tldr, "_summarize_chunked", new=AsyncMock(return_value="summary")) as summarize,
    ):
        await tldr_command(update, _make_context(["english", "https://example.com/a"]))
    fetch.assert_awaited_once_with("https://example.com/a")
    summarize.assert_awaited_once_with("page text", "english")
    status_msg.edit_text.assert_awaited_with("summary")


@pytest.mark.asyncio
async def test_inline_link_wins_over_reply():
    replied = MagicMock()
    replied.text = "see https://other.example/b"
    replied.caption = None
    update, _, _ = _make_update(reply_to=replied)
    with (
        patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value="page text")) as fetch,
        patch.object(tldr, "_summarize_chunked", new=AsyncMock(return_value="summary")),
    ):
        await tldr_command(update, _make_context(["https://example.com/a"]))
    fetch.assert_awaited_once_with("https://example.com/a")


@pytest.mark.asyncio
async def test_inline_link_fetch_failure_reports_error():
    update, _, status_msg = _make_update()
    with (
        patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value=None)),
        patch.object(tldr, "_summarize_chunked", new=AsyncMock()) as summarize,
    ):
        await tldr_command(update, _make_context(["https://example.com/a"]))
    summarize.assert_not_called()
    assert "example.com" in status_msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_reply_mode_still_works():
    replied = MagicMock()
    replied.text = "read this https://other.example/b"
    replied.caption = None
    update, _, _ = _make_update(reply_to=replied)
    with (
        patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value="page text")) as fetch,
        patch.object(tldr, "_summarize_chunked", new=AsyncMock(return_value="summary")),
    ):
        await tldr_command(update, _make_context(["original"]))
    fetch.assert_awaited_once_with("https://other.example/b")


@pytest.mark.asyncio
async def test_reddit_fetch_failure_explains_block():
    update, _, status_msg = _make_update()
    with patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value=None)):
        await tldr_command(update, _make_context(["https://www.reddit.com/r/x/comments/abc/t/"]))
    text = status_msg.edit_text.call_args.args[0]
    assert tldr.REDDIT_BLOCKED in text
    assert tldr.REDDIT_HINT in text


@pytest.mark.asyncio
async def test_reddit_failure_with_message_text_summarizes_text():
    replied = MagicMock()
    replied.text = "look at this https://www.reddit.com/r/x/comments/abc/t/ wild stuff"
    replied.caption = None
    update, message, _ = _make_update(reply_to=replied)
    with (
        patch.object(tldr, "_fetch_url_text", new=AsyncMock(return_value=None)),
        patch.object(tldr, "_summarize_chunked", new=AsyncMock(return_value="summary")) as summarize,
    ):
        await tldr_command(update, _make_context([]))
    summarize.assert_awaited_once_with("look at this  wild stuff", "ukrainian")
    warning = message.reply_text.call_args_list[1].args[0]
    assert tldr.REDDIT_BLOCKED in warning and tldr.REDDIT_HINT not in warning
