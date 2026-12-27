"""Tests for private mode (/private): modules.privacy and where it is applied."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules import privacy


@pytest.fixture(autouse=True)
def _reset_privacy():
    privacy._reset_for_tests()
    yield
    privacy._reset_for_tests()


def _user(uid=1, username="vasya", first_name="Vasya"):
    return SimpleNamespace(id=uid, username=username, first_name=first_name)


# --- core helpers -----------------------------------------------------------


def test_defaults_are_public():
    assert not privacy.is_private(1, -100)
    assert privacy.user_name(_user(), -100, prefer="username") == "vasya"
    assert privacy.user_name(_user(), -100) == "Vasya"


def test_user_private_applies_in_every_chat():
    privacy._apply(privacy.SCOPE_USER, 1, True)
    assert privacy.is_private(1, -100)
    assert privacy.is_private(1, -200)
    assert privacy.is_private("1", None)
    assert not privacy.is_private(2, -100)
    assert privacy.user_name(_user(), -100) is None
    assert privacy.display_name(1, -100, "Vasya") == privacy.ANON_LABEL


def test_chat_private_applies_to_everybody_in_that_chat_only():
    privacy._apply(privacy.SCOPE_CHAT, -100, True)
    assert privacy.is_private(1, -100)
    assert privacy.is_private(2, -100)
    assert not privacy.is_private(1, -200)
    privacy._apply(privacy.SCOPE_CHAT, -100, False)
    assert not privacy.is_private(1, -100)


def test_user_name_handles_missing_user():
    assert privacy.user_name(None, -100) is None


def test_scrub_mentions():
    text = "привіт @Vasya і @vasya_2, @vasyaX"
    assert privacy.scrub_mentions(text, ["vasya"]) == (f"привіт {privacy.ANON_LABEL} і @vasya_2, @vasyaX")
    assert privacy.scrub_mentions(text, []) == text
    assert privacy.scrub_mentions("", ["vasya"]) == ""


@pytest.mark.asyncio
async def test_load_and_setters_use_database():
    rows = [
        {"scope": "user", "target_id": 5, "enabled": True},
        {"scope": "user", "target_id": 6, "enabled": False},
        {"scope": "chat", "target_id": -9, "enabled": True},
    ]
    with patch("modules.database.Database.get_privacy_settings", AsyncMock(return_value=rows)):
        assert await privacy.load_privacy_settings()
    assert privacy.is_loaded()
    assert privacy.is_user_private(5) and not privacy.is_user_private(6)
    assert privacy.is_chat_private(-9)

    upsert = AsyncMock()
    with patch("modules.database.Database.upsert_privacy_setting", upsert):
        await privacy.set_user_privacy(6, True)
        await privacy.set_chat_privacy(-9, False)
    upsert.assert_any_await("user", 6, True)
    upsert.assert_any_await("chat", -9, False)
    assert privacy.is_user_private(6)
    assert not privacy.is_chat_private(-9)


@pytest.mark.asyncio
async def test_load_failure_keeps_unloaded():
    with patch("modules.database.Database.get_privacy_settings", AsyncMock(side_effect=RuntimeError("db"))):
        assert not await privacy.load_privacy_settings()
    assert not privacy.is_loaded()


# --- /private command -------------------------------------------------------


def _update(chat_type="supergroup", chat_id=-100, user_id=1):
    message = MagicMock()
    message.reply_text = AsyncMock()
    return SimpleNamespace(
        message=message,
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=_user(user_id),
    )


@pytest.mark.asyncio
async def test_private_on_off_personal():
    from modules.handlers.privacy_commands import private_command

    update = _update()
    with patch("modules.database.Database.upsert_privacy_setting", AsyncMock()):
        await private_command(update, SimpleNamespace(args=["on"]))
        assert privacy.is_user_private(1)
        await private_command(update, SimpleNamespace(args=["off"]))
        assert not privacy.is_user_private(1)


@pytest.mark.asyncio
async def test_private_all_requires_admin():
    from modules.handlers.privacy_commands import private_command

    update = _update()
    with (
        patch("modules.handlers.privacy_commands.is_admin", AsyncMock(return_value=False)),
        patch("modules.database.Database.upsert_privacy_setting", AsyncMock()) as upsert,
    ):
        await private_command(update, SimpleNamespace(args=["all"]))
    upsert.assert_not_awaited()
    assert not privacy.is_chat_private(-100)

    with (
        patch("modules.handlers.privacy_commands.is_admin", AsyncMock(return_value=True)),
        patch("modules.database.Database.upsert_privacy_setting", AsyncMock()),
    ):
        await private_command(update, SimpleNamespace(args=["all"]))
        assert privacy.is_chat_private(-100)
        await private_command(update, SimpleNamespace(args=["all", "off"]))
        assert not privacy.is_chat_private(-100)


@pytest.mark.asyncio
async def test_private_status_without_args():
    from modules.handlers.privacy_commands import private_command

    update = _update()
    await private_command(update, SimpleNamespace(args=[]))
    text = update.message.reply_text.await_args.args[0]
    assert "Ваш приватний режим: вимкнено" in text
    assert "/private on" in text


@pytest.mark.asyncio
async def test_private_reports_save_failure():
    from modules.handlers.privacy_commands import private_command

    update = _update()
    with patch("modules.database.Database.upsert_privacy_setting", AsyncMock(side_effect=RuntimeError)):
        await private_command(update, SimpleNamespace(args=["on"]))
    assert "Не вдалося" in update.message.reply_text.await_args.args[0]
    assert not privacy.is_user_private(1)


# --- where private mode is applied -----------------------------------------


def test_shorts_caption_drops_from_line():
    from modules.handlers.song_command import build_shorts_caption

    assert "Від" in build_shorts_caption("T", "vasya", "https://youtu.be/x")
    caption = build_shorts_caption("T", None, "https://youtu.be/x")
    assert "Від" not in caption and "Посилання" in caption


def test_media_caption_hides_sender():
    from modules.video_downloader import VideoDownloader

    update = SimpleNamespace(effective_user=_user(), effective_chat=SimpleNamespace(id=-100))
    build = VideoDownloader._build_media_caption
    caption, _ = build(None, update, "Title", "https://x.com/a/status/1")
    assert caption.startswith("👤 Від: @vasya")

    privacy._apply(privacy.SCOPE_USER, 1, True)
    caption, entities = build(None, update, "Title", "https://x.com/a/status/1")
    assert "vasya" not in caption and "Від" not in caption
    assert caption.startswith("🔗 Посилання")
    link = entities[0]
    units = caption.encode("utf-16-le")  # entity offsets are UTF-16 code units
    linked = units[link.offset * 2 : (link.offset + link.length) * 2].decode("utf-16-le")
    assert linked == "Посилання"


def test_direct_chat_hides_sender_line():
    # A 1:1 chat with the bot has the same id as the user
    assert privacy.is_direct_chat(1, 1)
    assert privacy.is_direct_chat("1", 1)
    assert not privacy.is_direct_chat(1, -100)
    assert not privacy.is_direct_chat(None, None)
    assert privacy.hide_sender(1, 1)
    assert not privacy.hide_sender(1, -100)
    assert privacy.sender_name(_user(), 1) is None
    assert privacy.sender_name(_user(), -100) == "vasya"
    assert privacy.sender_name(None, -100) is None
    # Being in a 1:1 chat is not private mode: GPT etc. still see the name
    assert not privacy.is_private(1, 1)
    assert privacy.user_name(_user(), 1) == "Vasya"

    privacy._apply(privacy.SCOPE_USER, 1, True)
    assert privacy.hide_sender(1, -100)
    assert privacy.sender_name(_user(), -100) is None


def test_media_caption_has_no_sender_in_direct_chat():
    from modules.video_downloader import VideoDownloader

    update = SimpleNamespace(effective_user=_user(), effective_chat=SimpleNamespace(id=1))
    caption, _ = VideoDownloader._build_media_caption(None, update, "Title", "https://x.com/a/status/1")
    assert "Від" not in caption and caption.startswith("🔗 Посилання")


@pytest.mark.asyncio
async def test_translation_in_direct_chat_has_no_name_line():
    from modules.handlers import message_handlers

    update = MagicMock()
    update.message.from_user = _user()
    update.effective_chat = SimpleNamespace(id=1)
    update.message.reply_text = AsyncMock()
    with patch.object(message_handlers, "get_previous_message", return_value="ghbdsn"):
        await message_handlers._handle_translation_command(update, 1)
    text = update.message.reply_text.await_args.args[0]
    assert "хотів сказати" not in text and "vasya" not in text

    update.effective_chat = SimpleNamespace(id=-100)
    with patch.object(message_handlers, "get_previous_message", return_value="ghbdsn"):
        await message_handlers._handle_translation_command(update, 1)
    assert update.message.reply_text.await_args.args[0].startswith("@vasya хотів сказати:")


def test_gpt_history_author_is_anonymized():
    from modules.gpt import _format_history_entry

    entry = {"text": "hi", "is_user": True, "author": "Vasya", "user_id": 1}
    assert _format_history_entry(entry, None, -100)["content"] == "Vasya: hi"
    privacy._apply(privacy.SCOPE_CHAT, -100, True)
    assert _format_history_entry(entry, None, -100)["content"] == f"{privacy.ANON_LABEL}: hi"
    assert _format_history_entry(entry, None, -200)["content"] == "Vasya: hi"


def test_recap_sender_label_for_private_user():
    from modules.recap_moments import format_sender

    # chat_analysis passes (None, ANON_LABEL) for private senders
    assert format_sender(None, privacy.ANON_LABEL) == privacy.ANON_LABEL


@pytest.mark.asyncio
async def test_link_fix_message_hides_username():
    from modules.handlers import message_handlers

    update = MagicMock()
    update.message.reply_to_message = None
    update.message.reply_text = AsyncMock()
    with patch("modules.keyboards.create_link_keyboard", return_value=None):
        await message_handlers.construct_and_send_message(
            -100, None, "look", ["https://fixupx.com/a"], update, MagicMock()
        )
    text = update.message.reply_text.await_args.kwargs["text"]
    assert text == "look"  # just the message with fixed links, no name line
