from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.handlers import gpt_commands


@pytest.mark.asyncio
async def test_ask_gpt_command_calls_ask_gpt() -> None:
    update = MagicMock()
    context = MagicMock()
    with patch("modules.handlers.gpt_commands._ask_gpt", new=AsyncMock()) as mock_ask_gpt:
        await gpt_commands.ask_gpt_command(update, context)
        mock_ask_gpt.assert_awaited_once_with(update, context)


@pytest.mark.asyncio
async def test_analyze_command_calls_analyze() -> None:
    update = MagicMock()
    context = MagicMock()
    with patch("modules.handlers.gpt_commands._analyze", new=AsyncMock()) as mock_analyze:
        await gpt_commands.analyze_command(update, context)
        mock_analyze.assert_awaited_once_with(update, context)
