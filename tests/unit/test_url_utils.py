from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.url_processor import (
    contains_aliexpress_url,
    extract_urls,
    is_aliexpress_url,
    modify_url,
    send_aliexpress_sticker_if_needed,
)


def test_extract_urls():
    text = "Check https://example.com/a?x=1 and http://foo.bar/baz"
    assert extract_urls(text) == ["https://example.com/a?x=1", "http://foo.bar/baz"]


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://aliexpress.com/item/123.html", True),
        ("https://www.aliexpress.com/item/123.html", True),
        ("https://a.aliexpress.com/_msomething", True),
        ("https://m.aliexpress.ru/item/123.html", True),
        ("https://example.com/aliexpress.com", False),
        ("not-a-url", False),
    ],
)
def test_is_aliexpress_url(url, expected):
    assert is_aliexpress_url(url) is expected


def test_contains_aliexpress_url():
    assert contains_aliexpress_url("Buy https://a.aliexpress.com/_abc now") is True
    assert contains_aliexpress_url("See https://example.com") is False
    assert contains_aliexpress_url(None) is False
    assert contains_aliexpress_url("") is False


@pytest.mark.asyncio
async def test_send_aliexpress_sticker_if_needed():
    msg = MagicMock()
    msg.reply_sticker = AsyncMock()
    assert await send_aliexpress_sticker_if_needed(msg, "no links here") is False
    msg.reply_sticker.assert_not_awaited()

    assert await send_aliexpress_sticker_if_needed(msg, "https://aliexpress.com/item/1.html") is True
    msg.reply_sticker.assert_awaited_once()


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/user/status/123?s=20&t=abc",
        "https://www.x.com/user/status/123?s=20",
        "https://mobile.x.com/user/status/123?t=xyz",
        "https://twitter.com/user/status/123?s=46",
        "https://www.twitter.com/user/status/123?s=46",
        "https://mobile.twitter.com/user/status/123?s=46",
    ],
)
def test_modify_url_twitter_strips_query(url):
    result = modify_url(url)
    assert result == "https://fixupx.com/user/status/123"


def test_modify_url_unmodified_returns_none():
    assert modify_url("https://example.com/page") is None
