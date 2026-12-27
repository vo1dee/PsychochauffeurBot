"""Tests for selective picture recognition: which pictures are looked at, and what the bot does with it."""

import base64
import io
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from config_v2.schema import GPTConfig
from modules import gpt, privacy
from modules import image_recognition as ir
from modules import recap_moments as rm
from modules.database import Database
from modules.handlers import message_handlers
from modules.utils import ChatHistoryManager

BOT_ID = 999
CHAT_ID = -100
IMAGE = ir.ImageRef("file", "unique")


def _size(name: str, width: int, height: int) -> SimpleNamespace:
    return SimpleNamespace(file_id=name, file_unique_id=f"u-{name}", width=width, height=height)


def _message(message_id: int, text: str | None = None, caption: str | None = None, photo: bool = False, **extra: Any):
    fields = {
        "message_id": message_id,
        "text": text,
        "caption": caption,
        "photo": (SimpleNamespace(file_id="file", file_unique_id="unique", width=800, height=600),) if photo else (),
        "document": None,
        "audio": None,
        "quote": None,
        "entities": (),
        "caption_entities": (),
        "media_group_id": None,
        "reply_to_message": None,
        "from_user": SimpleNamespace(id=7, first_name="Olena", username="olena", is_bot=False),
        "date": datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
        "chat": SimpleNamespace(id=CHAT_ID, type="supergroup"),
        "set_reaction": AsyncMock(),
        "reply_text": AsyncMock(return_value=SimpleNamespace(message_id=message_id + 1)),
    }
    return SimpleNamespace(**(fields | extra))


def _update(message: Any, chat_type: str = "supergroup") -> Any:
    chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Chat")
    return SimpleNamespace(message=message, effective_chat=chat, effective_user=message.from_user)


@pytest.fixture
def context() -> Any:
    context = MagicMock(bot_data={})
    context.bot.id = BOT_ID
    context.bot.username = "TestBot"
    context.bot.send_chat_action = AsyncMock()
    return context


@pytest.fixture(autouse=True)
def reset_privacy() -> Iterator[None]:
    privacy._reset_for_tests()
    yield
    privacy._reset_for_tests()


@pytest.fixture
def history() -> Iterator[ChatHistoryManager]:
    manager = ChatHistoryManager()
    with patch("modules.utils.chat_history_manager", manager):
        yield manager


def _jpeg(width: int, height: int, fmt: str = "JPEG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(out, format=fmt)
    return out.getvalue()


class TestMessageImage:
    def test_largest_photo_within_limit(self) -> None:
        message = _message(1, photo=True)
        message.photo = (_size("s", 90, 60), _size("x", 1280, 800), _size("w", 2560, 1600))
        assert ir.message_image(message) == ir.ImageRef("x", "u-x")

    def test_image_files_but_not_other_files(self) -> None:
        def document(mime: str, size: int = 1000) -> Any:
            return _message(
                1, document=SimpleNamespace(mime_type=mime, file_size=size, file_id="d", file_unique_id="ud")
            )

        assert ir.message_image(document("image/png")) == ir.ImageRef("d", "ud")
        assert ir.message_image(document("application/pdf")) is None
        assert ir.message_image(document("image/png", ir.MAX_FILE_BYTES + 1)) is None
        assert ir.message_image(_message(1, text="hi")) is None
        assert ir.message_image(None) is None


class TestToJpeg:
    def test_small_jpeg_untouched_and_big_one_shrunk(self) -> None:
        small = _jpeg(100, 50)
        assert ir._to_jpeg(small) == small
        with Image.open(io.BytesIO(ir._to_jpeg(_jpeg(2600, 1300, "PNG")))) as img:
            assert (img.format, img.size) == ("JPEG", (1280, 640))

    def test_pixel_bomb_is_refused(self) -> None:
        with patch.object(ir, "MAX_IMAGE_PIXELS", 100), pytest.raises(ValueError):
            ir._to_jpeg(_jpeg(100, 50))


@pytest.mark.asyncio
class TestVisionCall:
    async def _run(self, create: AsyncMock) -> str | None:
        bot = MagicMock()
        bot.get_file = AsyncMock(
            return_value=MagicMock(download_as_bytearray=AsyncMock(return_value=bytearray(_jpeg(50, 50))))
        )
        with patch.object(gpt, "client", new=MagicMock()) as client:
            client.chat.completions.create = create
            return await ir.describe_image(bot, IMAGE)

    async def test_sends_picture_and_trims_description(self) -> None:
        create = AsyncMock(return_value={"choices": [{"message": {"content": "кіт\n\n" + "а" * 900}}]})
        text = await self._run(create)
        assert text is not None and text.startswith("кіт а") and len(text) == ir.MAX_DESCRIPTION_CHARS
        assert create.await_args is not None
        assert create.await_args.kwargs["model"] == ir.IMAGE_MODEL
        url = create.await_args.kwargs["messages"][0]["content"][1]["image_url"]["url"]
        assert base64.b64decode(url.removeprefix("data:image/jpeg;base64,")) == _jpeg(50, 50)

    async def test_failure_gives_none(self) -> None:
        assert await self._run(AsyncMock(side_effect=RuntimeError("boom"))) is None


@pytest.mark.asyncio
class TestGptResponse:
    """What the answering model gets, and when the vision model is called."""

    async def _ask(
        self, update: Any, context: Any, response_type: str, look: AsyncMock, cfg: GPTConfig | None = None
    ) -> tuple[str, list[str]]:
        complete = AsyncMock(return_value="Відповідь")
        with (
            patch.object(gpt, "get_config", new=AsyncMock(return_value=cfg or GPTConfig())),
            patch.object(gpt, "_ensure_chat_if_available", new=AsyncMock(return_value=str(CHAT_ID))),
            patch.object(gpt, "look_at_image", new=look),
            patch.object(gpt, "_complete_with_tools", new=complete),
        ):
            await gpt.gpt_response(update, context, response_type, message_text_override=update.message.text)
        assert complete.await_args is not None
        messages, tools = complete.await_args.args[1], complete.await_args.args[4]
        return "\n".join(str(m["content"]) for m in messages), list(tools)

    @pytest.mark.parametrize("response_type", ["command", "mention"])
    async def test_question_replying_to_picture(self, history: Any, context: Any, response_type: str) -> None:
        look = AsyncMock(return_value="графік цін")
        update = _update(_message(2, text="чому так?", reply_to_message=_message(1, photo=True)))
        prompt, tools = await self._ask(update, context, response_type, look)
        look.assert_awaited_once_with(context.bot, IMAGE, "чому так?")
        assert "графік цін" in prompt
        assert ir.LOOK_AT_IMAGE_TOOL_NAME not in tools

    async def test_unreadable_picture_is_admitted(self, history: Any, context: Any) -> None:
        update = _update(_message(2, text="чому?", reply_to_message=_message(1, photo=True)))
        prompt, _ = await self._ask(update, context, "mention", AsyncMock(return_value=None))
        assert "could not be loaded" in prompt

    async def test_nearby_picture_is_only_offered(self, history: Any, context: Any) -> None:
        history.add_message(
            CHAT_ID, {"text": ir.image_label(1, "дивіться"), "image": IMAGE, "is_user": True, "message_id": 1}
        )
        look = AsyncMock()
        prompt, tools = await self._ask(_update(_message(2, text="що думаєш?")), context, "mention", look)
        look.assert_not_awaited()
        assert "[фото #1] дивіться" in prompt
        assert ir.LOOK_AT_IMAGE_TOOL_NAME in tools

    async def test_turned_off_or_random(self, history: Any, context: Any) -> None:
        look = AsyncMock()
        update = _update(_message(2, text="чому так?", reply_to_message=_message(1, photo=True)))
        _, tools = await self._ask(update, context, "mention", look, GPTConfig(image_recognition=False))
        assert ir.LOOK_AT_IMAGE_TOOL_NAME not in tools
        await self._ask(update, context, "random", look)
        look.assert_not_awaited()


@pytest.mark.asyncio
async def test_look_tool_is_limited_to_known_pictures_and_budget() -> None:
    def call(image_id: Any) -> dict[str, Any]:
        return {"function": {"arguments": json.dumps({"image_id": image_id, "question": "що це?"})}}

    with patch.object(ir, "look_at_image", new=AsyncMock(return_value="кіт")) as look:
        handle = ir.make_look_at_image_handler(MagicMock(), {1: IMAGE}, max_calls=1)
        assert "error" in json.loads(await handle(call(5)))
        assert "error" in json.loads(await handle({"function": {"arguments": "[]"}}))
        assert json.loads(await handle(call(1))) == {"picture": "кіт"}
        assert "error" in json.loads(await handle(call(1)))
    look.assert_awaited_once()


@pytest.mark.asyncio
class TestHandleImage:
    async def _handle(self, update: Any, context: Any, cfg: GPTConfig | None = None) -> AsyncMock:
        with (
            patch.object(message_handlers, "gpt_response", new=AsyncMock()) as respond,
            patch.object(message_handlers, "get_config", new=AsyncMock(return_value=cfg or GPTConfig())),
        ):
            await message_handlers.handle_image(update, context)
        return respond

    async def test_plain_group_picture_is_only_remembered(self, history: Any, context: Any) -> None:
        respond = await self._handle(_update(_message(1, photo=True, caption="мій кіт")), context)
        respond.assert_not_awaited()
        entry = history.find_message(CHAT_ID, 1)
        assert (entry["text"], entry["image"]) == ("[фото #1] мій кіт", IMAGE)

    @pytest.mark.parametrize(
        ("caption", "question"), [("@TestBot що це?", "що це?"), ("@TestBot", ir.DEFAULT_IMAGE_QUESTION)]
    )
    async def test_mention_in_caption(self, history: Any, context: Any, caption: str, question: str) -> None:
        respond = await self._handle(_update(_message(1, photo=True, caption=caption)), context)
        assert respond.await_args is not None
        assert respond.await_args.kwargs == {"response_type": "mention", "message_text_override": question}

    async def test_private_album_is_answered_once(self, history: Any, context: Any) -> None:
        respond = await self._handle(_update(_message(1, photo=True, media_group_id="a"), "private"), context)
        respond.assert_not_awaited()
        respond = await self._handle(
            _update(_message(2, photo=True, media_group_id="a", caption="яке краще?"), "private"), context
        )
        respond.assert_awaited_once()

    async def test_setting_off(self, history: Any, context: Any) -> None:
        update = _update(_message(1, photo=True), "private")
        (await self._handle(update, context, GPTConfig(image_recognition=False))).assert_not_awaited()
        (await self._handle(update, context)).assert_awaited_once()


@pytest.mark.asyncio
class TestRecording:
    async def test_group_picture_without_caption_is_recorded(self) -> None:
        message = _message(5, photo=True)
        with (
            patch.object(Database, "save_user_info", new=AsyncMock()) as save_user,
            patch.object(Database, "save_message_image", new=AsyncMock()) as save,
        ):
            await ir.record_message_image(message)
            await ir.record_message_image(_message(6, text="hi"))
            await ir.record_message_image(_message(7, photo=True, chat=SimpleNamespace(id=7, type="private")))
        save_user.assert_awaited_once_with(message.from_user)
        save.assert_awaited_once_with(CHAT_ID, 5, 7, "file", "unique", None, message.date)


def _row(message_id: int, **extra: Any) -> dict[str, Any]:
    row = {
        "message_id": message_id,
        "user_id": 7,
        "username": "olena",
        "first_name": "Olena",
        "file_id": f"f{message_id}",
        "file_unique_id": f"u{message_id}",
        "caption": None,
        "sent_at": datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
        "description": None,
    }
    return row | extra


@pytest.mark.asyncio
class TestRecapImages:
    async def _describe(self, engagement: rm.Engagement, rows: list, describe: AsyncMock) -> tuple[list, Any, Any]:
        with (
            patch.object(Database, "get_message_images", new=AsyncMock(return_value=rows)) as get,
            patch.object(Database, "set_image_description", new=AsyncMock()) as store,
            patch.object(rm, "describe_image", new=describe),
        ):
            return await rm.describe_popular_images(engagement, CHAT_ID, MagicMock()), get, store

    async def test_only_popular_ones_and_stored_text_is_reused(self) -> None:
        engagement = rm.Engagement(reactions={1: 3, 2: 1, 3: 1}, replies={3: 1}, top_reacted=rm.Moment(1, None, ""))
        describe = AsyncMock(return_value="мем про каву")
        rows = [_row(1, caption="оце так"), _row(3, description="уже описано")]
        result, get, store = await self._describe(engagement, rows, describe)

        get.assert_awaited_once()
        assert sorted(get.await_args.args[1]) == [1, 3]  # a single reaction (2) is not enough
        describe.assert_awaited_once()
        store.assert_awaited_once_with(CHAT_ID, 1, "мем про каву")
        assert [r[1:] for r in result] == [
            (1, "olena", "Olena", "[фото: мем про каву] оце так"),
            (3, "olena", "Olena", "[фото: уже описано]"),
        ]
        assert engagement.top_reacted == rm.Moment(1, "@olena", "[фото: мем про каву] оце так")

    async def test_limit_keeps_most_popular(self) -> None:
        engagement = rm.Engagement(reactions={1: 2, 2: 9, 3: 5})
        with patch.object(rm, "MAX_RECAP_IMAGES", 2):
            result, _, _ = await self._describe(engagement, [_row(1), _row(2), _row(3)], AsyncMock(return_value="опис"))
        assert [r[1] for r in result] == [2, 3]

    async def test_failure_still_names_the_author(self) -> None:
        engagement = rm.Engagement(reactions={1: 2}, top_reacted=rm.Moment(1, None, ""))
        result, _, store = await self._describe(engagement, [_row(1)], AsyncMock(return_value=None))
        assert result == []
        store.assert_not_awaited()
        assert engagement.top_reacted == rm.Moment(1, "@olena", "[фото]")

    async def test_private_author_and_mentions_are_hidden(self) -> None:
        privacy._apply(privacy.SCOPE_USER, 7, True)
        engagement = rm.Engagement(reactions={1: 2}, private_usernames={"secret"})
        result, _, _ = await self._describe(engagement, [_row(1)], AsyncMock(return_value="чат з @secret"))
        assert result[0][2:] == (None, privacy.ANON_LABEL, f"[фото: чат з {privacy.ANON_LABEL}]")
