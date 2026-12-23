"""Tests for reading shared links into the GPT conversation context."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from modules import link_reader
from modules.gpt import _link_context_message


@pytest.fixture(autouse=True)
def clear_cache():
    link_reader._cache.clear()
    yield
    link_reader._cache.clear()


class TestFindUrls:
    def test_finds_urls_in_order_without_trailing_punctuation(self):
        urls = link_reader.find_urls(["see https://example.com/a.", "and (https://news.site/b)"])
        assert urls == ["https://example.com/a", "https://news.site/b"]

    def test_same_tweet_on_different_mirrors_counts_once(self):
        urls = link_reader.find_urls(
            [
                "https://x.com/IntCyberDigest/status/2129580872013844522?a=ynG&s=20",
                "@vo1dee хотів відправити:\nhttps://fixupx.com/IntCyberDigest/status/2129580872013844522",
            ]
        )
        assert urls == ["https://x.com/IntCyberDigest/status/2129580872013844522?a=ynG&s=20"]

    def test_limit(self):
        texts = [f"https://site{i}.com/" for i in range(10)]
        assert len(link_reader.find_urls(texts)) == link_reader.MAX_LINKS

    def test_ignores_non_strings(self):
        assert link_reader.find_urls([None, 5, MagicMock()]) == []


def test_message_link_texts_includes_hidden_text_links():
    entity = SimpleNamespace(type="text_link", url="https://hidden.example/page")
    other = SimpleNamespace(type="bold", url=None)
    message = SimpleNamespace(text="read this", caption=None, entities=[entity, other], caption_entities=None)

    assert link_reader.message_link_texts(message) == ["read this", "https://hidden.example/page"]
    assert link_reader.message_link_texts(None) == []


class TestExtractPageText:
    PAGE = """
    <html><head>
      <title>Fallback title</title>
      <meta property="og:title" content="Big &amp; important news">
      <meta name="description" content="Summary of the article">
      <style>.x{color:red}</style><script>var tracking = 1;</script>
    </head><body>
      <nav>Home | World | Sport</nav>
      <header>Site header</header>
      <article><h1>Headline</h1><p>First paragraph of the article that matters a lot.</p>
      <p>Second paragraph with more details about what happened today in the city.</p>
      <p>Third paragraph explaining the consequences for everyone involved here.</p></article>
      <footer>Copyright</footer>
    </body></html>
    """

    def test_keeps_title_description_and_article_text(self):
        text = link_reader.extract_page_text(self.PAGE)
        assert text.startswith("Title: Big & important news\nDescription: Summary of the article")
        assert "First paragraph of the article" in text
        assert "Third paragraph" in text

    def test_drops_navigation_scripts_and_styles(self):
        text = link_reader.extract_page_text(self.PAGE)
        for junk in ("Home | World", "Site header", "Copyright", "tracking", "color:red"):
            assert junk not in text

    def test_strips_noscript_and_svg(self):
        html = (
            "<html><body><noscript>Enable JS</noscript><svg><text>Icon</text></svg>"
            "<p>" + "Readable article content. " * 5 + "</p></body></html>"
        )
        text = link_reader.extract_page_text(html)
        assert text is not None
        assert "Readable article content." in text
        assert "Enable JS" not in text
        assert "Icon" not in text

    def test_truncates(self):
        page = "<html><body><p>" + "word " * 5000 + "</p></body></html>"
        text = link_reader.extract_page_text(page, max_chars=500)
        assert len(text) <= 501 and text.endswith("…")

    def test_empty_page(self):
        assert link_reader.extract_page_text("<html><body></body></html>") is None


class TestSteamNews:
    BODY = (
        "[h1]Minor Patch 0.3.3[/h1][p]Hey all, quick update.[/p]"
        '[p][img src="{STEAM_CLAN_IMAGE}/1/a.jpg"][/img][/p]'
        "[h2][b]Balance[/b][/h2][list][*][p]DMR damage increased.[/p][/*][*][p]Bipods reduce recoil.[/p][/*][/list]"
        "[p]See [url=https://example.com]the roadmap[/url].[/p]"
    )

    def _page(self, body: str) -> str:
        import html as html_lib
        import json

        store = json.dumps(
            [{"event_name": "Patch", "announcement_body": {"headline": "WARDOGS | Minor Patch 0.3.3", "body": body}}]
        )
        return (
            '<html><head><meta property="og:title" content="WARDOGS — Steam News">'
            '<meta property="og:description" content="Patch 0.3.3 is now live"></head><body>'
            "<div>STORE Home Discovery Queue Wishlist</div>"
            f'<div id="application_config" data-partnereventstore="{html_lib.escape(store)}"></div>'
            "<div>Language Українська English</div></body></html>"
        )

    def test_reads_announcement_from_embedded_json(self):
        text = link_reader.extract_page_text(self._page(self.BODY))
        assert text.splitlines() == [
            "Title: WARDOGS | Minor Patch 0.3.3",
            "Minor Patch 0.3.3",
            "Hey all, quick update.",
            "Balance",
            "DMR damage increased.",
            "Bipods reduce recoil.",
            "See the roadmap.",
        ]

    def test_falls_back_to_html_when_event_has_no_body(self):
        text = link_reader.extract_page_text(self._page(""))
        assert text is not None and "Discovery Queue" in text


class TestFormatTweets:
    def test_fxtwitter_with_quote_and_media(self):
        data = {
            "code": 200,
            "tweet": {
                "text": "Major breach disclosed",
                "created_at": "Sat Dec 06 14:00:00 +0000 2026",
                "author": {"name": "Cyber Digest", "screen_name": "IntCyberDigest"},
                "media": {"all": [{"type": "photo", "url": "u", "altText": "Screenshot of a leak"}]},
                "quote": {"text": "Original report", "author": {"name": "Researcher", "screen_name": "res"}},
            },
        }
        text = link_reader.format_fxtwitter(data)
        assert "Author: Cyber Digest (@IntCyberDigest)" in text
        assert "Text: Major breach disclosed" in text
        assert "1 photo(s)" in text and "Screenshot of a leak" in text
        assert "Quoted post:" in text and "Original report" in text

    def test_fxtwitter_without_tweet(self):
        assert link_reader.format_fxtwitter({"code": 404}) is None

    def test_vxtwitter(self):
        data = {"text": "hello", "user_name": "A", "user_screen_name": "a", "media_extended": [{"type": "video"}]}
        text = link_reader.format_vxtwitter(data)
        assert "Author: A (@a)" in text and "Text: hello" in text and "1 video(s)" in text

    @pytest.mark.asyncio
    async def test_fetch_falls_back_to_vxtwitter(self):
        responses = [{"code": 404}, {"text": "from vx", "user_screen_name": "a"}]
        with patch.object(link_reader, "_get_json", AsyncMock(side_effect=responses)) as get_json:
            text = await link_reader.fetch_x_post_text("https://fixupx.com/a/status/123")
        assert "from vx" in text
        assert "api.fxtwitter.com/status/123" in get_json.await_args_list[0].args[0]


class TestPublicUrls:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/admin",
            "http://localhost:8080/",
            "http://10.0.0.5/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "ftp://example.com/",
            "http://printer.local/",
        ],
    )
    async def test_refuses_private_hosts(self, url):
        assert not await link_reader.is_public_url(url)

    @pytest.mark.asyncio
    async def test_accepts_public_ip(self):
        assert await link_reader.is_public_url("https://93.184.215.14/page")


class TestFetchHtml:
    @pytest.mark.asyncio
    async def test_reads_html_page(self):
        def handler(request):
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>hi</p>")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with (
                patch.object(link_reader, "get_http_client", return_value=fake_client),
                patch.object(link_reader, "is_public_url", AsyncMock(return_value=True)),
            ):
                assert await link_reader.fetch_html("https://example.com/") == "<p>hi</p>"

    @pytest.mark.asyncio
    async def test_redirect_to_private_address_is_refused(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

        async def public(url):
            return "127.0.0.1" not in url

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with (
                patch.object(link_reader, "get_http_client", return_value=fake_client),
                patch.object(link_reader, "is_public_url", public),
            ):
                assert await link_reader.fetch_html("https://example.com/go") is None
        assert requested == ["https://example.com/go"]

    @pytest.mark.asyncio
    async def test_skips_non_text_content(self):
        def handler(request):
            return httpx.Response(200, headers={"content-type": "image/png"}, content=b"\x89PNG")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
            with (
                patch.object(link_reader, "get_http_client", return_value=fake_client),
                patch.object(link_reader, "is_public_url", AsyncMock(return_value=True)),
            ):
                assert await link_reader.fetch_html("https://example.com/pic") is None

    @pytest.mark.asyncio
    async def test_impersonated_fetch_retries_transport_failures(self):
        """curl_cffi should retry transient HTTP/2 resets before giving up."""
        session_options = {}

        class MockResponse:
            status_code = 200
            headers = {"content-type": "text/html"}
            encoding = "utf-8"

            async def aiter_content(self):
                yield b"<p>recovered</p>"

        class MockStream:
            async def __aenter__(self):
                return MockResponse()

            async def __aexit__(self, *args):
                return False

        class MockSession:
            def __init__(self, **kwargs):
                session_options.update(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, *_args, **_kwargs):
                return MockStream()

        with (
            patch("curl_cffi.requests.AsyncSession", MockSession),
            patch.object(link_reader, "is_public_url", AsyncMock(return_value=True)),
        ):
            html = await link_reader._fetch_html_impersonated("https://www.polygon.com/article", 15)

        assert html == "<p>recovered</p>"
        assert session_options["retry"] == 2


class TestLinkedContentContext:
    @pytest.mark.asyncio
    async def test_no_links(self):
        assert await link_reader.linked_content_context(["just text"]) is None

    @pytest.mark.asyncio
    async def test_routes_tweets_and_pages(self):
        with (
            patch.object(link_reader, "fetch_x_post_text", AsyncMock(return_value="Text: tweet body")),
            patch.object(link_reader, "fetch_url_text", AsyncMock(return_value="Title: Article")),
        ):
            message = await link_reader.linked_content_context(
                [
                    "https://fixupx.com/a/status/1 and https://news.example/story",
                ]
            )
        assert message["role"] == "system"
        assert "Text: tweet body" in message["content"]
        assert "Title: Article" in message["content"]

    @pytest.mark.asyncio
    async def test_failed_link_is_reported(self):
        with patch.object(link_reader, "fetch_url_text", AsyncMock(return_value=None)):
            message = await link_reader.linked_content_context(["https://news.example/story"])
        assert "could not be loaded" in message["content"]

    @pytest.mark.asyncio
    async def test_media_files_are_skipped(self):
        assert await link_reader.linked_content_context(["https://cdn.example/cat.jpg"]) is None

    @pytest.mark.asyncio
    async def test_results_are_cached(self):
        fetch = AsyncMock(return_value="Title: Article")
        with patch.object(link_reader, "fetch_url_text", fetch):
            await link_reader.read_link("https://news.example/story")
            await link_reader.read_link("https://news.example/story")
        assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_gpt_reads_link_from_replied_bot_message():
    """The chat case: '@bot нам пізда?' in reply to the bot's fixupx repost."""
    reply = SimpleNamespace(
        text="@vo1dee хотів відправити:\nhttps://fixupx.com/IntCyberDigest/status/2129580872013844522",
        caption=None,
        entities=None,
        caption_entities=None,
    )
    update = MagicMock()
    update.message = SimpleNamespace(
        text="@psychochauffeur_bot нам пізда?",
        caption=None,
        entities=None,
        caption_entities=None,
        reply_to_message=reply,
    )
    context_messages = [
        {"role": "system", "content": "Recent messages: https://unrelated.example/x"},
        {"role": "assistant", "content": reply.text},
        {"role": "user", "content": "Maksym: нам пізда?"},
    ]
    seen = []

    async def fake_read(url):
        seen.append(url)
        return "Text: tweet body"

    with patch.object(link_reader, "read_link", fake_read):
        message = await _link_context_message(update, "Maksym: нам пізда?", context_messages)

    assert seen == ["https://fixupx.com/IntCyberDigest/status/2129580872013844522"]
    assert "tweet body" in message["content"]


# --- Reddit -----------------------------------------------------------------------------

REDDIT_URL = "https://www.reddit.com/r/ArcRaiders/comments/1yfxlsi/some_title/"


def _reddit_listing(title="Post title here", selftext="Body text", comments=("first", "[deleted]", "second")):
    return [
        {"data": {"children": [{"data": {"title": title, "selftext": selftext}}]}},
        {"data": {"children": [{"data": {"body": c}} for c in comments]}},
    ]


def test_format_reddit_post():
    text = link_reader.format_reddit_post(_reddit_listing(), 6000)
    assert text.startswith("Post title here\n\nBody text")
    assert "- first\n- second" in text
    assert "[deleted]" not in text


def test_format_reddit_post_bad_shape():
    assert link_reader.format_reddit_post({"error": 403}, 6000) is None


@pytest.fixture
def reset_reddit_token():
    link_reader._reddit_token = None
    yield
    link_reader._reddit_token = None


@pytest.mark.asyncio
async def test_reddit_uses_oauth_api_when_configured(monkeypatch, reset_reddit_token):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "id")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "secret")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 86400})
        assert request.url.host == "oauth.reddit.com"
        assert request.url.path == "/comments/1yfxlsi"
        assert request.headers["authorization"] == "bearer tok"
        return httpx.Response(200, json=_reddit_listing())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
        with patch.object(link_reader, "get_http_client", return_value=fake_client):
            text = await link_reader._fetch_reddit_text(REDDIT_URL, 6000, 5.0)
            assert text.startswith("Post title here")
            # Token is cached: the second fetch makes no new token request
            await link_reader._fetch_reddit_text(REDDIT_URL, 6000, 5.0)
    assert [r.url.path for r in requests].count("/api/v1/access_token") == 1


@pytest.mark.asyncio
async def test_reddit_skipped_without_credentials(monkeypatch, reset_reddit_token):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    with (
        patch.object(link_reader, "get_http_client") as get_client,
        patch.object(link_reader, "fetch_html", new=AsyncMock()) as fetch_html,
        patch.object(link_reader.error_logger, "error") as log_error,
    ):
        assert await link_reader.fetch_url_text(REDDIT_URL) is None
        assert await link_reader.fetch_url_text("https://www.reddit.com/r/ArcRaiders/") is None
    get_client.assert_not_called()
    fetch_html.assert_not_called()
    log_error.assert_not_called()


@pytest.mark.asyncio
async def test_reddit_oauth_failure_returns_none(monkeypatch, reset_reddit_token):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "id")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "secret")
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(401, json={"error": "invalid_client"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake_client:
        with patch.object(link_reader, "get_http_client", return_value=fake_client):
            assert await link_reader._fetch_reddit_text(REDDIT_URL, 6000, 5.0) is None
    assert paths == ["/api/v1/access_token"]


# --- Path of Exile 2 community posts ---


def _text(value):
    return {"type": "text", "text": value}


def _paragraph(*children):
    return {"type": "paragraph", "attrs": {"textAlign": None}, "content": list(children)}


POE2_POST = {
    "data": {
        "title": "1.0.1 Patch Notes",
        "author": {"name": "Dev_GGG#0000"},
        "createTime": "2026-12-23T20:34:25+00:00",
        "content": {
            "type": "doc",
            "content": [
                {"type": "heading", "content": [_text("New Items")]},
                _paragraph(_text("Added "), _text("two amulets."), {"type": "hardBreak"}, _text("Enjoy.")),
                {
                    "type": "bulletList",
                    "content": [
                        {
                            "type": "listItem",
                            "content": [
                                _paragraph(_text("Cyclone buffed")),
                                {
                                    "type": "bulletList",
                                    "content": [{"type": "listItem", "content": [_paragraph(_text("by 28%"))]}],
                                },
                            ],
                        }
                    ],
                },
                {"type": "image", "attrs": {"src": "x.png"}},
            ],
        },
    }
}


def test_format_poe2_post():
    assert link_reader.format_poe2_post(POE2_POST, 6000) == (
        "Title: 1.0.1 Patch Notes\nAuthor: Dev_GGG#0000\nPosted: 2026-12-23T20:34:25+00:00\n"
        "New Items\nAdded two amulets.\nEnjoy.\n- Cyclone buffed\n  - by 28%"
    )
    assert link_reader.format_poe2_post(POE2_POST, 10) == "Title: 1.0…"


@pytest.mark.parametrize("data", [None, [], {}, {"error": {"code": 1}}, {"data": {"content": None}}])
def test_format_poe2_post_bad_shape(data):
    assert link_reader.format_poe2_post(data, 6000) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://pathofexile2.com/community/post/24252",
        "https://www.pathofexile2.com/ru/community/post/24252?page=2",
    ],
)
async def test_poe2_post_read_through_api(url):
    with (
        patch.object(link_reader, "_get_json", AsyncMock(return_value=POE2_POST)) as get_json,
        patch.object(link_reader, "fetch_html", AsyncMock()) as fetch_html,
    ):
        text = await link_reader.fetch_url_text(url)
    assert "Cyclone buffed" in text
    assert get_json.await_args.args == ("https://pathofexile2.com/internal-api/community/posts/24252",)
    fetch_html.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_poe2_pages_read_as_html():
    with (
        patch.object(link_reader, "_get_json", AsyncMock()) as get_json,
        patch.object(link_reader, "fetch_html", AsyncMock(return_value=None)) as fetch_html,
    ):
        assert await link_reader.fetch_url_text("https://pathofexile2.com/community") is None
    get_json.assert_not_awaited()
    fetch_html.assert_awaited_once()
