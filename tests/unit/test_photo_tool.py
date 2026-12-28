import io
import json
import random
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from telegram.error import TimedOut

from modules import photo_tool
from modules.photo_tool import Candidate, make_send_photos_handler, page_photos, send_photos

PAGE = "https://news.example/world/strike"


def picture(seed=1, size=(800, 600)):
    """A JPEG with a random coarse pattern: different seeds give clearly different pictures."""
    rng = random.Random(seed)
    small = Image.frombytes("L", (9, 8), bytes(rng.randrange(256) for _ in range(72)))
    out = io.BytesIO()
    small.resize(size, Image.Resampling.BICUBIC).save(out, format="JPEG")
    return out.getvalue()


def answer(content):
    return {"choices": [{"message": {"content": content}}]}


def choice(*numbers):
    return answer(json.dumps({"photos": [{"number": n, "shows": f"фото {n}"} for n in numbers]}))


# --- Pictures of a page ---


def test_page_photos_takes_preview_and_article_pictures_with_captions():
    html = """
    <head><meta property="og:title" content="Strike on Havana"><meta property="og:image" content="/img/lead.jpg"></head>
    <article>
      <header><img src="/img/lead.jpg?width=600" alt="same as the preview"></header>
      <figure><img src="data:image/gif;base64,R0" data-src="/img/smoke.jpg" alt="alt">
        <figcaption>Smoke over <b>the port</b></figcaption></figure>
      <img srcset="/img/s,1.jpg 400w, /img/s,2.jpg 1200w" src="/img/s,0.jpg" alt="Warehouse">
    </article>"""

    found = page_photos(html, PAGE)

    assert [(c.url, c.caption) for c in found] == [
        ("https://news.example/img/lead.jpg", ""),
        ("https://news.example/img/smoke.jpg", "Smoke over the port"),
        ("https://news.example/img/s,2.jpg", "Warehouse"),
    ]
    assert found[0].page_title == "Strike on Havana"


def test_page_photos_skips_icons_portraits_and_other_stories():
    html = """
    <article>
      <img src="/static/logo.png"><img src="/people/headshot-anna.jpg"><img src="/img/tiny.jpg" width="96">
      <aside><img src="/img/ad.jpg"></aside>
      <a href="/world/other-story"><img src="/img/other.jpg"></a>
      <a href="/img/full.jpg"><img src="/img/own.jpg"></a>
    </article>"""

    assert [c.url for c in page_photos(html, PAGE)] == ["https://news.example/img/own.jpg"]


# --- Downloading ---


def test_prepare_drops_thumbnails_and_banners_and_shrinks_the_preview():
    source = Candidate("u", PAGE, "", "")

    assert photo_tool._prepare(source, picture(size=(300, 200))) is None
    assert photo_tool._prepare(source, picture(size=(2000, 300))) is None
    photo = photo_tool._prepare(source, picture(size=(1600, 1200)))
    assert photo is not None
    assert max(Image.open(io.BytesIO(photo.preview)).size) == photo_tool.CHECK_SIDE


def test_copies_are_merged_and_the_captioned_one_is_kept():
    preview = photo_tool._prepare(Candidate("a", PAGE, "", ""), picture(1, (1200, 900)))
    other = photo_tool._prepare(Candidate("b", PAGE, "", ""), picture(2))
    captioned = photo_tool._prepare(Candidate("c", PAGE, "", "Smoke"), picture(1, (640, 480)))

    assert [p.source.url for p in photo_tool._without_copies([preview, other, captioned])] == ["c", "b"]


@pytest.mark.asyncio
async def test_download_refuses_private_addresses(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(photo_tool, "get_http_client", lambda: client)

    assert await photo_tool._download("http://127.0.0.1/secret.jpg") is None
    client.stream.assert_not_called()


# --- The whole request ---


@pytest.fixture
def setup(monkeypatch):
    """Two pages with two pictures each; the vision model likes the first one."""
    from modules import gpt
    from modules.utils import chat_history_manager

    pages = {
        f"https://{site}.example/story": f'<article><img src="/{site}1.jpg"><img src="/{site}2.jpg"></article>'
        for site in ("given", "found")
    }
    files = {
        f"https://{site}.example/{site}{n}.jpg": picture(seed)
        for seed, (site, n) in enumerate([("given", 1), ("given", 2), ("found", 1), ("found", 2)])
    }
    monkeypatch.setattr(photo_tool, "fetch_html", AsyncMock(side_effect=lambda url, timeout: pages.get(url)))
    monkeypatch.setattr(photo_tool, "_download", AsyncMock(side_effect=files.get))
    monkeypatch.setattr(photo_tool, "_search_pages", AsyncMock(return_value=["https://found.example/story"]))
    create = AsyncMock(return_value=choice(1))
    monkeypatch.setattr(gpt.client.chat.completions.__class__, "create", create)

    def sent_message(message_id):
        return MagicMock(message_id=message_id, photo=[MagicMock(width=800, height=600, file_id=f"F{message_id}")])

    update = MagicMock()
    update.effective_chat.id = -4242
    update.message.message_id = 7
    update.message.reply_photo = AsyncMock(return_value=sent_message(8))
    update.message.reply_media_group = AsyncMock(return_value=[sent_message(8), sent_message(9)])
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    chat_history_manager.chat_histories.pop(-4242, None)
    yield update, context, create
    chat_history_manager.chat_histories.pop(-4242, None)


GIVEN = ["https://given.example/story"]


@pytest.mark.asyncio
async def test_sends_one_photo_with_its_source_and_remembers_it(setup):
    from modules.utils import chat_history_manager

    update, context, _ = setup
    result = await send_photos(update, context, "strike photos", "smoke", GIVEN)

    assert result == {"sent": 1, "photos": [{"shows": "фото 1", "page": GIVEN[0]}]}
    assert update.message.reply_photo.await_args.kwargs["caption"] == (
        '📷 <a href="https://given.example/story">given.example</a>'
    )
    # People can reply to the photo and ask about it
    stored = chat_history_manager.find_message(-4242, 8)
    assert stored["is_gpt"] and stored["image"].file_id == "F8"
    assert stored["text"] == "[фото #8] фото 1"


@pytest.mark.asyncio
async def test_sends_an_album_from_several_pages(setup):
    update, context, create = setup
    create.return_value = choice(2, 1, 99, 2)

    result = await send_photos(update, context, "strike photos", "smoke", GIVEN)

    assert result["sent"] == 2
    call = update.message.reply_media_group.await_args
    assert len(call.args[0]) == 2
    assert "found.example" in call.kwargs["caption"] and "given.example" in call.kwargs["caption"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [choice(), answer("no idea"), answer(None), RuntimeError("model is down")], ids=str)
async def test_nothing_is_sent_without_a_successful_check(setup, reply):
    update, context, create = setup
    create.side_effect = [reply]

    result = await send_photos(update, context, "strike photos", "smoke", GIVEN)

    assert "error" in result and result["pages"][0] == GIVEN[0]
    update.message.reply_photo.assert_not_awaited()
    update.message.reply_media_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_while_sending_counts_as_sent(setup):
    update, context, _ = setup
    update.message.reply_photo.side_effect = TimedOut()

    assert (await send_photos(update, context, "strike photos", "smoke", GIVEN))["sent"] == 1
    update.message.reply_photo.assert_awaited_once()


@pytest.mark.asyncio
async def test_handler_survives_bad_arguments_and_runs_once(setup, monkeypatch):
    update, context, _ = setup
    send = AsyncMock(return_value={"sent": 1})
    monkeypatch.setattr(photo_tool, "send_photos", send)
    handle = make_send_photos_handler(update, context)
    arguments = json.dumps({"query": "q", "page_urls": "not a list", "count": "many"})

    first = json.loads(await handle({"function": {"arguments": arguments}}))
    second = json.loads(await handle({"function": {"arguments": arguments}}))

    assert first == {"sent": 1}
    assert send.await_args.kwargs == {"query": "q", "wanted": "", "page_urls": [], "count": photo_tool.DEFAULT_PHOTOS}
    assert "error" in second
    send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_type,offered", [("command", True), ("mention", True), ("random", False)])
async def test_model_gets_the_tool_only_when_asked_something(setup, monkeypatch, response_type, offered):
    from modules import gpt

    update, context, _ = setup
    update.message.text = "покажи фото капібари"
    update.message.reply_to_message = None
    update.message.reply_text = AsyncMock()
    context.bot_data = {}
    context.bot.username = "testbot"
    complete = AsyncMock(return_value="Ок")
    monkeypatch.setattr(gpt, "_ensure_chat_if_available", AsyncMock(return_value="-4242"))
    monkeypatch.setattr(gpt, "get_system_prompt", AsyncMock(return_value="You are a helpful assistant."))
    monkeypatch.setattr(gpt, "get_context_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(gpt, "_complete_with_tools", complete)
    monkeypatch.setattr(gpt, "get_config", AsyncMock(return_value=gpt.GPTConfig()))

    await gpt.gpt_response(update, context, response_type=response_type, message_text_override="покажи фото капібари")

    complete.assert_awaited_once()
    assert (photo_tool.SEND_PHOTOS_TOOL_NAME in complete.call_args.args[4]) is offered
    assert (gpt.SEND_PHOTOS_TOOL_RULES in complete.call_args.args[1][0]["content"]) is offered
