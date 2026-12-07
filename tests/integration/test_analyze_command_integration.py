"""Integration tests for the analyze command."""
import pytest
from datetime import datetime, date
from unittest.mock import AsyncMock, MagicMock, patch

from modules.gpt import analyze_command


@pytest.fixture
def update_fixture():
    """A /analyze date message in a group."""
    update = MagicMock()
    update.effective_chat.id = -10012345678
    update.effective_user.id = 12345
    update.effective_user.username = "testuser"
    update.message.text = "/analyze date 2025-08-20"
    update.message.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock()))
    return update


@pytest.fixture
def context_fixture():
    context = MagicMock()
    context.args = ["date", "2025-08-20"]
    return context


@pytest.mark.asyncio
async def test_analyze_command_date(update_fixture, context_fixture):
    """/analyze date <date> reads that day's messages, analyzes them and replies with the result."""
    mock_messages = [
        (datetime(2025, 8, 20, 10, 30, 0), "testuser", "Test message 1"),
        (datetime(2025, 8, 20, 11, 30, 0), "testuser", "Test message 2"),
    ]
    config_manager = MagicMock()
    config_manager.get_analysis_cache_config.return_value = {"enabled": False, "ttl": 0}

    with patch("modules.gpt.Database.health_check", new=AsyncMock(return_value=True)), \
            patch("modules.gpt.get_shared_config_manager", return_value=config_manager), \
            patch("modules.gpt.get_messages_for_chat_single_date",
                  new=AsyncMock(return_value=mock_messages)) as mock_get_messages, \
            patch("modules.gpt.gpt_response",
                  new=AsyncMock(return_value="Test analysis result")) as mock_analyze, \
            patch("modules.gpt._reply_markdown_or_plain", new=AsyncMock()) as mock_reply:

        await analyze_command(update_fixture, context_fixture)

        mock_get_messages.assert_awaited_once_with(-10012345678, date(2025, 8, 20))

        mock_analyze.assert_awaited_once()
        analysis_kwargs = mock_analyze.call_args.kwargs
        assert analysis_kwargs["response_type"] == "analyze"
        assert "[10:30] testuser: Test message 1" in analysis_kwargs["message_text_override"]
        assert "[11:30] testuser: Test message 2" in analysis_kwargs["message_text_override"]

        mock_reply.assert_awaited_once_with(update_fixture.message, "Test analysis result")
