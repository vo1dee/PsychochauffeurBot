import typing
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.schema import ChatBehaviorConfig
from modules.handlers import message_handlers


def test_private_auto_download_url_only_matches_reels() -> None:
    assert message_handlers.is_private_auto_download_url("https://www.instagram.com/reel/example/")
    # Shorts go through the global video handler instead (no double download)
    assert not message_handlers.is_private_auto_download_url("https://youtube.com/shorts/example")


def test_youtube_shorts_match_video_handler_pattern() -> None:
    import re

    from modules.const import VideoPlatforms

    pattern = "|".join(VideoPlatforms.SUPPORTED_PLATFORMS)
    for url in (
        "https://youtube.com/shorts/abc",
        "https://www.youtube.com/shorts/abc?si=x",
        "https://m.youtube.com/shorts/abc",
        "https://youtu.be/shorts/abc",
    ):
        assert re.search(pattern, url)
    assert not re.search(pattern, "https://www.youtube.com/watch?v=abc")
    assert not message_handlers.is_private_auto_download_url("https://www.instagram.com/p/example/")
    assert not message_handlers.is_private_auto_download_url("https://youtube.com/watch?v=example")


@pytest.mark.asyncio
async def test_handle_message_command_ignored() -> None:
    update = MagicMock()
    update.message.text = "/start"
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator
    await message_handlers.handle_message(update, context)  # Should return early, nothing called


@pytest.mark.asyncio
async def test_handle_message_translation_command(mock_update: typing.Any, mock_context: typing.Any) -> None:
    update = MagicMock()
    update.message.text = "бля!"
    update.message.from_user.id = 1
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator

    # Mock the service registry in context
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = MagicMock()
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.message_handlers._handle_translation_command", new=AsyncMock()) as mock_trans:
        await message_handlers.handle_message(update, context)
        mock_trans.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_restriction(mock_update: typing.Any, mock_context: typing.Any) -> None:
    update = MagicMock()
    update.message.text = "Ы forbidden"
    update.message.from_user.id = 1
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator

    # Mock the service registry in context
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = MagicMock()
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.message_handlers.restrict_user", new=AsyncMock()) as mock_restrict:
        await message_handlers.handle_message(update, context)
        mock_restrict.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_gpt_response(mock_update: typing.Any, mock_context: typing.Any) -> None:
    update = MagicMock()
    update.message.text = "hello bot"
    update.message.from_user.id = 1
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator

    # Mock the service registry in context
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = MagicMock()
    context.application.bot_data = {"service_registry": mock_service_registry}

    with (
        patch("modules.handlers.message_handlers.needs_gpt_response", return_value=(True, "mention")),
        patch("modules.handlers.message_handlers.gpt_response", new=AsyncMock()) as mock_gpt,
    ):
        await message_handlers.handle_message(update, context)
        mock_gpt.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_random_gpt(mock_update: typing.Any, mock_context: typing.Any) -> None:
    update = MagicMock()
    update.message.text = "random text"
    update.message.from_user.id = 1
    update.effective_chat.type = "group"  # Set chat type to group
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator

    # Mock the service registry in context
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = MagicMock()
    context.application.bot_data = {"service_registry": mock_service_registry}

    with (
        patch("modules.handlers.message_handlers.needs_gpt_response", return_value=(False, "")),
        patch("modules.handlers.message_handlers.process_message_content", return_value=("cleaned", [])),
        patch("modules.handlers.message_handlers.handle_random_gpt_response", new=AsyncMock()) as mock_rand,
    ):
        await message_handlers.handle_message(update, context)
        mock_rand.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_modified_links(mock_update: typing.Any, mock_context: typing.Any) -> None:
    update = MagicMock()
    update.message.text = "check this link"
    update.message.from_user.id = 1
    update.effective_chat.type = "private"
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator

    # Mock the service registry in context
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = MagicMock()
    context.application.bot_data = {"service_registry": mock_service_registry}

    with (
        patch("modules.handlers.message_handlers.needs_gpt_response", return_value=(False, "")),
        patch(
            "modules.handlers.message_handlers.process_message_content",
            return_value=("cleaned", ["http://example.com"]),
        ),
        patch("modules.handlers.message_handlers.process_urls", new=AsyncMock()) as mock_urls,
    ):
        await message_handlers.handle_message(update, context)
        mock_urls.assert_awaited_once()


@pytest.mark.asyncio
async def test__handle_translation_command_no_previous() -> None:
    update = MagicMock()
    update.message.from_user.username = "user"
    update.message.reply_text = AsyncMock()
    user_id = 1
    with patch("modules.handlers.message_handlers.get_previous_message", return_value=None):
        await message_handlers._handle_translation_command(update, user_id)
        update.message.reply_text.assert_awaited_with("Немає попереднього повідомлення для перекладу.")


@pytest.mark.asyncio
async def test__handle_translation_command_success() -> None:
    update = MagicMock()
    update.message.from_user.username = "user"
    update.message.reply_text = AsyncMock()
    user_id = 1
    with (
        patch("modules.handlers.message_handlers.get_previous_message", return_value="prev"),
        patch("modules.keyboard_translator.auto_translate_text", return_value="translated"),
    ):
        await message_handlers._handle_translation_command(update, user_id)
        update.message.reply_text.assert_awaited()


@pytest.mark.asyncio
async def test_process_urls_calls_construct_and_send_message() -> None:
    update = MagicMock()
    update.effective_chat.id = 1
    update.message.from_user.username = "user"
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()  # typing indicator
    with patch("modules.handlers.message_handlers.construct_and_send_message", new=AsyncMock()) as mock_send:
        await message_handlers.process_urls(update, context, ["http://example.com"], "msg")
        mock_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_fetches_chat_behavior_once() -> None:
    """handle_message fetches typed ChatBehaviorConfig once and passes it to handle_random_gpt_response."""
    update = MagicMock()
    update.message.text = "hello world from a group message with enough words"
    update.message.from_user.id = 1
    update.message.from_user.first_name = "Alice"
    update.message.from_user.username = "alice"
    update.message.message_id = 10
    update.message.reply_to_message = None
    update.effective_chat.id = -100123
    update.effective_chat.type = "supergroup"
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()

    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=ChatBehaviorConfig())
    message_counter = MagicMock()
    chat_history_manager = MagicMock()

    services = {
        "config_manager": config_manager,
        "message_counter": message_counter,
        "chat_history_manager": chat_history_manager,
    }
    mock_service_registry = MagicMock()
    mock_service_registry.get_service.side_effect = services.__getitem__
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.message_handlers.needs_gpt_response", return_value=(False, "")):
        await message_handlers.handle_message(update, context)

    config_manager.get_typed_config.assert_awaited_once_with("-100123", ChatBehaviorConfig)
