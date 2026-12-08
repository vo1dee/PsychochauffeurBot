"""
Integration tests for AI service integration and response handling.
"""

import pytest
from unittest.mock import Mock, AsyncMock, patch
from telegram import Update, Message, Chat, User
from telegram.ext import CallbackContext

from modules.gpt import (
    gpt_response,
    get_context_messages,
    verify_api_key,
    OpenAIAsyncClient,
    ask_gpt_command,
)


class TestGPTIntegration:
    """Integration tests for GPT functionality."""

    @pytest.fixture
    def mock_update(self):
        user = User(id=123, first_name="Test", is_bot=False)
        chat = Chat(id=-1001234567890, type="supergroup")
        message = Mock(spec=Message)
        message.message_id = 1
        message.chat = chat
        message.from_user = user
        message.text = "/ask Hello, how are you?"
        message.reply_text = AsyncMock()
        update = Mock(spec=Update)
        update.message = message
        update.effective_user = user
        update.effective_chat = chat
        return update

    @pytest.fixture
    def mock_context(self):
        context = Mock(spec=CallbackContext)
        context.args = ["Hello,", "how", "are", "you?"]
        context.bot = Mock()
        context.bot.send_message = AsyncMock()
        return context

    @pytest.mark.asyncio
    async def test_ask_gpt_command_delegates_to_gpt_response(self, mock_update, mock_context) -> None:
        """Test /ask delegates to gpt_response with command response_type."""
        with patch("modules.gpt.gpt_response", new=AsyncMock(return_value="Hi!")) as mock_gpt:
            await ask_gpt_command(mock_update, mock_context)
            mock_gpt.assert_awaited_once()
            _, kwargs = mock_gpt.call_args
            assert kwargs.get("response_type") == "command"

    @pytest.mark.asyncio
    async def test_verify_api_key(self) -> None:
        """Test API key verification."""
        with patch("modules.gpt.Config") as mock_config:
            mock_config.OPENROUTER_API_KEY = "sk-test_key_123"
            result = await verify_api_key()
            assert result is True
