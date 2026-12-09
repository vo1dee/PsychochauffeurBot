from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.schema import SpeechmaticsConfig
from modules.handlers import speech_commands


@pytest.mark.asyncio
async def test_speech_command_admin_on() -> None:
    update = MagicMock()
    update.effective_chat.id = 1
    update.effective_chat.type = "group"
    update.effective_user.id = 2
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = ["on"]

    # Mock the service registry in context
    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=SpeechmaticsConfig(allow_all_users=False))
    config_manager.set_leaf = AsyncMock()

    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = config_manager
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.speech_commands.is_admin", new=AsyncMock(return_value=True)):
        await speech_commands.speech_command(update, context)
        config_manager.set_leaf.assert_awaited_once()
        update.message.reply_text.assert_awaited_with("Speech recognition enabled.")


@pytest.mark.asyncio
async def test_speech_command_non_admin() -> None:
    update = MagicMock()
    update.effective_chat.id = 1
    update.effective_chat.type = "group"
    update.effective_user.id = 2
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = ["on"]

    # Mock the service registry in context
    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=SpeechmaticsConfig(allow_all_users=False))

    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = config_manager
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.speech_commands.is_admin", new=AsyncMock(return_value=False)):
        await speech_commands.speech_command(update, context)
        update.message.reply_text.assert_awaited_with("❌ Only admins can use this command.")


@pytest.mark.asyncio
async def test_speech_command_invalid_args() -> None:
    update = MagicMock()
    update.effective_chat.id = 1
    update.effective_chat.type = "group"
    update.effective_user.id = 2
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = ["maybe"]

    # Mock the service registry in context
    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=SpeechmaticsConfig(allow_all_users=True))

    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = config_manager
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.speech_commands.is_admin", new=AsyncMock(return_value=True)):
        await speech_commands.speech_command(update, context)
        update.message.reply_text.assert_awaited_with("Usage: /speech on|off")


@pytest.mark.asyncio
async def test_speech_command_config_update() -> None:
    update = MagicMock()
    update.effective_chat.id = 1
    update.effective_chat.type = "group"
    update.effective_user.id = 2
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.args = ["off"]

    # Mock the service registry in context
    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=SpeechmaticsConfig())
    config_manager.set_leaf = AsyncMock()

    mock_service_registry = MagicMock()
    mock_service_registry.get_service.return_value = config_manager
    context.application.bot_data = {"service_registry": mock_service_registry}

    with patch("modules.handlers.speech_commands.is_admin", new=AsyncMock(return_value=True)):
        await speech_commands.speech_command(update, context)
        config_manager.set_leaf.assert_awaited_once()
        update.message.reply_text.assert_awaited_with("Speech recognition disabled.")


@pytest.mark.asyncio
async def test_get_speech_config() -> None:
    expected = SpeechmaticsConfig(enabled=True, allow_all_users=True)
    config_manager = AsyncMock()
    config_manager.get_typed_config = AsyncMock(return_value=expected)
    result = await speech_commands.get_speech_config("1", config_manager)
    assert result == expected
    config_manager.get_typed_config.assert_awaited_once_with("1", SpeechmaticsConfig)


@pytest.mark.asyncio
async def test_is_admin_private() -> None:
    update = MagicMock()
    update.effective_chat.type = "private"
    context = MagicMock()
    result = await speech_commands.is_admin(update, context)
    assert result is True


@pytest.mark.asyncio
async def test_is_admin_group_admin() -> None:
    update = MagicMock()
    update.effective_chat.type = "group"
    update.effective_chat.id = 1
    update.effective_user.id = 2
    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    result = await speech_commands.is_admin(update, context)
    assert result is True


@pytest.mark.asyncio
async def test_is_admin_group_non_admin() -> None:
    update = MagicMock()
    update.effective_chat.type = "group"
    update.effective_chat.id = 1
    update.effective_user.id = 2
    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="member"))
    result = await speech_commands.is_admin(update, context)
    assert result is False


@pytest.mark.asyncio
async def test_is_admin_group_exception() -> None:
    update = MagicMock()
    update.effective_chat.type = "group"
    update.effective_chat.id = 1
    update.effective_user.id = 2
    context = MagicMock()
    context.bot.get_chat_member = AsyncMock(side_effect=Exception("fail"))
    result = await speech_commands.is_admin(update, context)
    assert result is False
