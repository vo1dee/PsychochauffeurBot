#!/usr/bin/env python3
"""
Test for random response context messages count functionality.
"""

import typing
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config_v2.schema import ChatBehaviorConfig, RandomResponseSettings
from modules.gpt import get_context_messages


@pytest.fixture
def mock_get_config() -> typing.Generator[AsyncMock, None, None]:
    """Mock typed get_config for testing."""
    default_cb = ChatBehaviorConfig(
        enabled=True,
        random_response_settings=RandomResponseSettings(enabled=True, context_messages_count=5),
    )
    mock_fn = AsyncMock(return_value=default_cb)
    with patch("modules.gpt.get_config", new=mock_fn):
        yield mock_fn


@pytest.fixture
def mock_update() -> typing.Generator[typing.Any, None, None]:
    """Mock Telegram update object."""
    update = MagicMock()
    update.effective_chat.id = -100123456789
    update.effective_chat.type = "supergroup"
    update.message.text = "Test message"
    return update


@pytest.fixture
def mock_context() -> typing.Generator[typing.Any, None, None]:
    """Mock Telegram context object."""
    context = MagicMock()
    return context


@pytest.fixture
def mock_chat_history_manager() -> typing.Generator[typing.Any, None, None]:
    """Mock chat history manager with test messages."""
    with patch("modules.utils.chat_history_manager") as mock_chm:
        # Create test message history
        test_history = [
            {"text": "Message 1", "is_user": True},
            {"text": "Message 2", "is_user": False},
            {"text": "Message 3", "is_user": True},
            {"text": "Message 4", "is_user": False},
            {"text": "Message 5", "is_user": True},
            {"text": "Message 6", "is_user": False},
        ]
        mock_chm.get_history.return_value = test_history
        yield mock_chm


@pytest.mark.asyncio
async def test_random_response_context_count(
    mock_get_config: AsyncMock,
    mock_update: typing.Any,
    mock_context: typing.Any,
    mock_chat_history_manager: typing.Any,
) -> None:
    """Test that random responses use the correct context messages count."""
    mock_get_config.return_value = ChatBehaviorConfig(
        enabled=True,
        random_response_settings=RandomResponseSettings(enabled=True, context_messages_count=3),
    )

    # Get context messages for random response
    messages = await get_context_messages(mock_update, mock_context, "random")

    # Should include 3 previous messages (current message is added later in gpt_response)
    assert len(messages) == 3

    # Check that we got the most recent messages
    assert messages[0]["content"] == "Message 4"  # Oldest
    assert messages[1]["content"] == "Message 5"  # Middle
    assert messages[2]["content"] == "Message 6"  # Newest previous


@pytest.mark.asyncio
async def test_command_response_context_count(
    mock_get_config: AsyncMock,
    mock_update: typing.Any,
    mock_context: typing.Any,
    mock_chat_history_manager: typing.Any,
) -> None:
    """Commands (/ask) don't use chat history as context, whatever the configured count."""
    mock_update.message.reply_to_message = None

    messages = await get_context_messages(mock_update, mock_context, "command")

    assert messages == []


@pytest.mark.asyncio
async def test_fallback_to_global_config(
    mock_get_config: AsyncMock,
    mock_update: typing.Any,
    mock_context: typing.Any,
    mock_chat_history_manager: typing.Any,
) -> None:
    """Test fallback to global config when chat_behavior is disabled."""
    chat_cfg = ChatBehaviorConfig(
        enabled=False,
        random_response_settings=RandomResponseSettings(enabled=True, context_messages_count=1),
    )
    global_cfg = ChatBehaviorConfig(
        enabled=True,
        random_response_settings=RandomResponseSettings(enabled=True, context_messages_count=5),
    )

    def get_config_side_effect(chat_id: Any, model_class: Any) -> Any:
        if chat_id == "global":
            return global_cfg
        return chat_cfg

    mock_get_config.side_effect = get_config_side_effect

    # Get context messages for random response
    messages = await get_context_messages(mock_update, mock_context, "random")

    # Should fallback to global config (5 messages, current message is added later in gpt_response)
    assert len(messages) == 5


if __name__ == "__main__":
    pytest.main([__file__])
