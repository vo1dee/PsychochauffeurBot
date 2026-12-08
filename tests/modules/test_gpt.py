"""
Comprehensive tests for the GPT module focusing on API integration and response processing.
This module tests OpenAI API calls, response parsing, and prompt engineering functionality.
"""

import pytest
import asyncio
import json
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import Mock, AsyncMock, patch, MagicMock
from typing import Dict, Any, List, Optional

# Telegram imports
from telegram import Update, Message, User, Chat
from telegram.ext import CallbackContext

# Local imports
from modules import gpt
from modules.gpt import (
    OpenAIAsyncClient,
    gpt_response,
    get_system_prompt,
    get_context_messages,
    ask_gpt_command,
    verify_api_key,
    check_api_health
)
from tests.mocks.enhanced_mocks import EnhancedOpenAIMock, mock_registry
from tests.fixtures.shared_fixtures import (
    sample_user_data,
    sample_chat_data,
    sample_config_data,
    sample_api_response_data
)


@contextmanager
def patch_config_manager():
    """Patch the shared config manager modules.gpt reads its config from; yields the manager."""
    manager = MagicMock()
    with patch('modules.gpt.get_shared_config_manager', return_value=manager):
        yield manager


class TestOpenAIAsyncClient:
    """Test the custom OpenAI async client implementation."""
    
    @pytest.fixture
    def client(self):
        """Create a test client instance."""
        return OpenAIAsyncClient(
            api_key="test-api-key",
            base_url="https://api.openai.com/v1"
        )
    
    def test_client_initialization(self, client):
        """Test client initialization with proper configuration."""
        assert client.api_key == "test-api-key"
        assert client.base_url == "https://api.openai.com/v1"
        assert "Authorization" in client.headers
        assert client.headers["Authorization"] == "Bearer test-api-key"
        assert client.headers["Content-Type"] == "application/json"
    
    def test_client_base_url_normalization(self):
        """Test that base URL is properly normalized."""
        client = OpenAIAsyncClient(
            api_key="test-key",
            base_url="https://api.openai.com/v1/"
        )
        assert client.base_url == "https://api.openai.com/v1"
    
    @pytest.mark.asyncio
    async def test_chat_completions_create_success(self, client):
        """Test successful chat completion creation."""
        mock_response_data = {
            "choices": [
                {
                    "message": {
                        "content": "Test response",
                        "role": "assistant"
                    },
                    "finish_reason": "stop"
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15
            },
            "model": "gpt-4o-mini"
        }
        
        with patch.object(client._client, 'post') as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = mock_response_data
            mock_response.raise_for_status.return_value = None
            mock_post.return_value = mock_response
            
            result = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "Test message"}],
                max_tokens=100,
                temperature=0.7
            )
            
            assert result == mock_response_data
            mock_post.assert_called_once()
            
            # Verify the request payload
            call_args = mock_post.call_args
            assert call_args[1]["json"]["model"] == "gpt-4o-mini"
            assert call_args[1]["json"]["max_tokens"] == 100
            assert call_args[1]["json"]["temperature"] == 0.7
    
    @pytest.mark.asyncio
    async def test_chat_completions_create_http_error(self, client):
        """Test handling of HTTP errors in chat completion."""
        with patch.object(client._client, 'post') as mock_post:
            mock_response = Mock()
            mock_response.raise_for_status.side_effect = Exception("HTTP 429: Rate limit exceeded")
            mock_post.return_value = mock_response
            
            with pytest.raises(Exception, match="HTTP 429: Rate limit exceeded"):
                await client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": "Test"}],
                    max_tokens=100,
                    temperature=0.7
                )


class TestGPTResponse:
    """Test the main GPT response generation functionality."""
    
    @pytest.fixture
    def mock_update(self, sample_user_data, sample_chat_data):
        """Create a mock Telegram update."""
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.message.reply_to_message = None
        update.message.text = "Test message"
        update.message.from_user = Mock(spec=User)
        update.message.from_user.id = sample_user_data["user_id"]
        update.message.from_user.username = sample_user_data["username"]
        update.message.date = datetime.now(timezone.utc)
        update.message.reply_text = AsyncMock()
        
        update.effective_chat = Mock(spec=Chat)
        update.effective_chat.id = sample_chat_data["chat_id"]
        update.effective_chat.type = sample_chat_data["chat_type"]
        update.effective_chat.title = sample_chat_data["title"]
        
        update.effective_user = update.message.from_user
        
        return update
    
    @pytest.fixture
    def mock_context(self):
        """Create a mock Telegram callback context."""
        context = Mock(spec=CallbackContext)
        context.bot = Mock()
        context.bot.username = "TestBot"
        return context
    
    @pytest.mark.asyncio
    async def test_gpt_response_success(self, mock_update, mock_context, sample_config_data):
        """Test successful GPT response generation."""
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Test AI response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_history.add_message = Mock()
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result == "Test AI response"
            mock_client.chat.completions.create.assert_called_once()
            mock_update.message.reply_text.assert_not_called()  # return_text=True
    
    @pytest.mark.asyncio
    async def test_gpt_response_with_message_override(self, mock_update, mock_context, sample_config_data):
        """Test GPT response with message text override."""
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Override response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                message_text_override="Custom prompt",
                return_text=False
            )
            
            # Verify the custom prompt was used
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            user_message = next((msg for msg in messages if msg["role"] == "user"), None)
            assert user_message is not None
            assert user_message["content"] == "Custom prompt"
            
            mock_update.message.reply_text.assert_called_once_with("Override response", parse_mode="HTML")
    
    @pytest.mark.asyncio
    async def test_gpt_response_long_message_truncation(self, mock_update, mock_context, sample_config_data):
        """Test that long responses are properly truncated."""
        long_response = "A" * 5000  # Longer than MAX_TELEGRAM_MESSAGE_LENGTH
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": long_response,
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert len(result) <= 4096  # MAX_TELEGRAM_MESSAGE_LENGTH
            assert "[Message truncated due to length limit]" in result
    
    @pytest.mark.asyncio
    async def test_gpt_response_disabled_module(self, mock_update, mock_context):
        """Test GPT response when module is disabled."""
        disabled_config = {
            "config_modules": {
                "gpt": {
                    "enabled": False
                }
            }
        }
        
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value=disabled_config)
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
    
    @pytest.mark.asyncio
    async def test_gpt_response_mention_cleanup(self, mock_update, mock_context, sample_config_data):
        """Test that bot mentions are cleaned from mention responses."""
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Mention response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="mention",
                message_text_override="@TestBot hello there",
                return_text=False
            )
            
            # Verify the bot mention was removed
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            user_message = next((msg for msg in messages if msg["role"] == "user"), None)
            assert user_message is not None
            assert "@TestBot" not in user_message["content"]
            assert "hello there" in user_message["content"]




class TestSystemPrompts:
    """Test system prompt management and retrieval."""
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_default(self):
        """Test getting default system prompt when no config exists."""
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value={})
            
            prompt = await get_system_prompt("command", {})
            
            assert prompt == gpt.DEFAULT_PROMPTS["command"]
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_custom_enabled(self, sample_config_data):
        """Test getting custom system prompt when custom config is enabled."""
        chat_config = sample_config_data.copy()
        chat_config["chat_metadata"]["custom_config_enabled"] = True
        chat_config["config_modules"]["gpt"]["overrides"]["command"]["system_prompt"] = "Custom prompt"
        
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value={})  # Global config
            
            prompt = await get_system_prompt("command", chat_config)
            
            assert prompt == "Custom prompt"
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_custom_disabled(self, sample_config_data):
        """Test getting default prompt when custom config is disabled."""
        chat_config = sample_config_data.copy()
        chat_config["chat_metadata"]["custom_config_enabled"] = False
        chat_config["config_modules"]["gpt"]["overrides"]["command"]["system_prompt"] = "Custom prompt"
        
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value={})
            
            prompt = await get_system_prompt("command", chat_config)
            
            assert prompt == gpt.DEFAULT_PROMPTS["command"]
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_validation_too_short(self, sample_config_data):
        """Test system prompt validation for too short prompts."""
        chat_config = sample_config_data.copy()
        chat_config["chat_metadata"]["custom_config_enabled"] = True
        chat_config["config_modules"]["gpt"]["overrides"]["command"]["system_prompt"] = "Hi"  # Too short
        
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value={})
            
            prompt = await get_system_prompt("command", chat_config)
            
            # Should fall back to default
            assert prompt == gpt.DEFAULT_PROMPTS["command"]
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_validation_invalid_type(self, sample_config_data):
        """Test system prompt validation for invalid types."""
        chat_config = sample_config_data.copy()
        chat_config["chat_metadata"]["custom_config_enabled"] = True
        chat_config["config_modules"]["gpt"]["overrides"]["command"]["system_prompt"] = 123  # Invalid type
        
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config = AsyncMock(return_value={})
            
            prompt = await get_system_prompt("command", chat_config)
            
            # Should fall back to default
            assert prompt == gpt.DEFAULT_PROMPTS["command"]


class TestContextMessages:
    """Test context message retrieval and processing."""
    
    @pytest.fixture
    def mock_update_with_history(self, sample_user_data, sample_chat_data):
        """Create a mock update with chat history."""
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.message.reply_to_message = None
        update.message.text = "Current message"
        update.message.from_user = Mock(spec=User)
        update.message.from_user.id = sample_user_data["user_id"]
        
        update.effective_chat = Mock(spec=Chat)
        update.effective_chat.id = sample_chat_data["chat_id"]
        update.effective_chat.type = sample_chat_data["chat_type"]
        
        return update
    
    @pytest.mark.asyncio
    async def test_get_context_messages_with_history(self, mock_update_with_history, sample_config_data):
        """Random replies get the latest chat messages as context."""
        mock_context = Mock(spec=CallbackContext)
        
        # Mock chat history
        chat_history = [
            {"text": "Previous message 1", "is_user": True},
            {"text": "Bot response 1", "is_user": False},
            {"text": "Previous message 2", "is_user": True},
        ]
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_history.get_history.return_value = chat_history
            
            messages = await get_context_messages(
                update=mock_update_with_history,
                context=mock_context,
                response_type="random"
            )
            
            assert len(messages) == 3
            assert messages[0]["role"] == "user"
            assert messages[0]["content"] == "Previous message 1"
            assert messages[1]["role"] == "assistant"
            assert messages[1]["content"] == "Bot response 1"
            assert messages[2]["role"] == "user"
            assert messages[2]["content"] == "Previous message 2"
    
    @pytest.mark.asyncio
    async def test_get_context_messages_random_response_config(self, mock_update_with_history):
        """Test context messages for random responses with specific config."""
        mock_context = Mock(spec=CallbackContext)
        
        config_with_random = {
            "config_modules": {
                "chat_behavior": {
                    "enabled": True,
                    "overrides": {
                        "random_response_settings": {
                            "context_messages_count": 5
                        }
                    }
                }
            }
        }
        
        chat_history = [
            {"text": f"Message {i}", "is_user": True} for i in range(10)
        ]
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=config_with_random)
            mock_history.get_history.return_value = chat_history
            
            messages = await get_context_messages(
                update=mock_update_with_history,
                context=mock_context,
                response_type="random"
            )
            
            # Should get 5 messages as configured
            assert len(messages) == 5
    
    @pytest.mark.asyncio
    async def test_get_context_messages_no_history(self, mock_update_with_history, sample_config_data):
        """Test getting context messages when no history exists."""
        mock_context = Mock(spec=CallbackContext)
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_history.get_history.return_value = []
            
            messages = await get_context_messages(
                update=mock_update_with_history,
                context=mock_context,
                response_type="command"
            )
            
            assert len(messages) == 0


class TestCommandHandlers:
    """Test command handler functions."""
    
    @pytest.mark.asyncio
    async def test_ask_gpt_command_with_prompt(self, sample_config_data):
        """Test ask GPT command with provided prompt."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "/ask What is the weather like?"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "The weather is sunny today.",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_history.add_message = Mock()
            
            await ask_gpt_command(mock_update, mock_context)
            
            mock_update.message.reply_text.assert_called_once_with("The weather is sunny today.", parse_mode="HTML")
    
    @pytest.mark.asyncio
    async def test_ask_gpt_command_no_prompt(self, sample_config_data):
        """Test ask GPT command without prompt (uses default)."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "/ask"  # No prompt provided
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Привіт! Як я можу вам допомогти?",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_history.add_message = Mock()
            
            await ask_gpt_command(mock_update, mock_context)
            
            # Verify the default prompt was used
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            user_message = next((msg for msg in messages if msg["role"] == "user"), None)
            assert user_message is not None
            assert user_message["content"] == "Привіт! Як я можу вам допомогти?"
    
    


class TestConnectivityAndDiagnostics:
    """Test connectivity verification and diagnostic functions."""
    
    @pytest.mark.asyncio
    async def test_verify_api_key_valid(self):
        """Test API key verification with valid key."""
        with patch('modules.gpt.Config') as mock_config:
            mock_config.OPENROUTER_API_KEY = "sk-test-key-123"
            
            result = await verify_api_key()
            
            assert result is True
    
    @pytest.mark.asyncio
    async def test_verify_api_key_invalid(self):
        """Test API key verification with invalid key."""
        with patch('modules.gpt.Config') as mock_config:
            mock_config.OPENROUTER_API_KEY = "invalid-key"
            
            result = await verify_api_key()
            
            assert result is False
    
    @pytest.mark.asyncio
    async def test_verify_api_key_missing(self):
        """Test API key verification with missing key."""
        with patch('modules.gpt.Config') as mock_config:
            mock_config.OPENROUTER_API_KEY = None
            
            result = await verify_api_key()
            
            assert result is False
    
    
    
    @pytest.mark.asyncio
    async def test_check_api_health_success(self):
        """Test successful API health check."""
        with patch('httpx.AsyncClient') as mock_client_class:
            mock_client = AsyncMock()
            mock_response = Mock()
            mock_response.status_code = 200
            mock_client.get.return_value = mock_response
            mock_client_class.return_value.__aenter__.return_value = mock_client
            
            result = await check_api_health()
            
            assert result is True
    
    @pytest.mark.asyncio
    async def test_check_api_health_failure(self):
        """Test API health check failure."""
        with patch('httpx.AsyncClient') as mock_client_class:
            mock_client = AsyncMock()
            mock_response = Mock()
            mock_response.status_code = 500
            mock_client.get.return_value = mock_response
            mock_client_class.return_value.__aenter__.return_value = mock_client
            
            result = await check_api_health()
            
            assert result is False
    
    @pytest.mark.asyncio
    async def test_check_api_health_exception(self):
        """Test API health check with exception."""
        with patch('httpx.AsyncClient') as mock_client_class:
            mock_client = AsyncMock()
            mock_client.get.side_effect = Exception("Connection timeout")
            mock_client_class.return_value.__aenter__.return_value = mock_client
            
            result = await check_api_health()
            
            assert result is False
    
    


class TestResponseTypeHandling:
    """Test different response type handling and processing."""
    
    @pytest.mark.asyncio
    async def test_analyze_response_type_mapping(self, sample_config_data):
        """Test that 'analyze' response type maps to 'summary' system prompt."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Analyze this text"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Analysis complete",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        # Add summary prompt to config
        config_with_summary = sample_config_data.copy()
        config_with_summary["config_modules"]["gpt"]["overrides"]["summary"] = {
            "system_prompt": "You are an analysis assistant."
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.get_system_prompt') as mock_get_prompt:
            
            mock_config_manager.get_config = AsyncMock(return_value=config_with_summary)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_get_prompt.return_value = "You are an analysis assistant."
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="analyze",  # Should map to "summary"
                return_text=False
            )
            
            # Verify get_system_prompt was called with "summary" not "analyze"
            mock_get_prompt.assert_called_once_with("summary", config_with_summary)
    
    @pytest.mark.asyncio
    async def test_different_response_types_use_correct_prompts(self, sample_config_data):
        """Test that different response types use their specific prompts."""
        response_types = ["command", "mention", "private", "random", "weather"]
        
        for response_type in response_types:
            prompt = await get_system_prompt(response_type, sample_config_data)
            
            # Each response type should return a non-empty prompt
            assert prompt is not None
            assert len(prompt) > 0
            assert isinstance(prompt, str)


class TestPromptEngineering:
    """Test prompt engineering and context management."""
    
    @pytest.mark.asyncio
    async def test_system_prompt_with_context_injection(self, sample_config_data):
        """Test that system prompts are properly injected into message context."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Response with context",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        custom_system_prompt = "You are a specialized assistant for testing."
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.get_system_prompt') as mock_get_prompt:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_get_prompt.return_value = custom_system_prompt
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=False
            )
            
            # Verify the system prompt was included in the messages
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            
            system_message = messages[0]
            assert system_message["role"] == "system"
            assert system_message["content"].startswith(custom_system_prompt)
            assert gpt.LANGUAGE_RULE in system_message["content"]
    
    @pytest.mark.asyncio
    async def test_context_message_ordering(self, sample_config_data):
        """Test that context messages are properly ordered in the conversation."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Current message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock conversation history
        chat_history = [
            {"text": "First user message", "is_user": True},
            {"text": "First bot response", "is_user": False},
            {"text": "Second user message", "is_user": True},
            {"text": "Second bot response", "is_user": False},
        ]
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Response with ordered context",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = chat_history
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="random",
                return_text=False
            )
            
            # Verify message ordering: system, context history (last 3 messages), current message
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            
            assert messages[0]["role"] == "system"
            # The context should include the last 3 messages from history
            assert messages[1]["role"] == "assistant"
            assert messages[1]["content"] == "First bot response"
            assert messages[2]["role"] == "user"
            assert messages[2]["content"] == "Second user message"
            assert messages[3]["role"] == "assistant"
            assert messages[3]["content"] == "Second bot response"
            assert messages[4]["role"] == "user"
            assert messages[4]["content"] == "Current message"
    
    @pytest.mark.asyncio
    async def test_temperature_and_max_tokens_configuration(self, sample_config_data):
        """Test that temperature and max_tokens are properly configured."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Configure custom temperature and max_tokens
        custom_config = sample_config_data.copy()
        custom_config["config_modules"]["gpt"]["overrides"]["command"]["temperature"] = 0.9
        custom_config["config_modules"]["gpt"]["overrides"]["command"]["max_tokens"] = 2000
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Configured response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=custom_config)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=False
            )
            
            # Verify the custom parameters were used
            call_args = mock_client.chat.completions.create.call_args
            assert call_args[1]["temperature"] == 0.9
            assert call_args[1]["max_tokens"] == 2000
    
    @pytest.mark.asyncio
    async def test_override_parameters_in_function_call(self, sample_config_data):
        """Test that function parameters override config parameters."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Override response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            
            # Call with override parameters
            await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                max_tokens=500,  # Override config value
                temperature=0.1,  # Override config value
                return_text=False
            )
            
            # Verify the override parameters were used
            call_args = mock_client.chat.completions.create.call_args
            assert call_args[1]["temperature"] == 0.1
            assert call_args[1]["max_tokens"] == 500




class TestErrorScenarios:
    """Test various error scenarios and edge cases."""
    
    @pytest.mark.asyncio
    async def test_gpt_response_no_message_text(self, sample_config_data):
        """Test GPT response when update has no message text."""
        mock_update = Mock(spec=Update)
        mock_update.message = None  # No message
        
        mock_context = Mock()
        
        result = await gpt_response(
            update=mock_update,
            context=mock_context,
            response_type="command",
            return_text=True
        )
        
        assert result is None
    
    @pytest.mark.asyncio
    async def test_gpt_response_empty_message_text(self, sample_config_data):
        """Test GPT response when message text is empty."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = ""  # Empty text
        
        mock_context = Mock()
        
        result = await gpt_response(
            update=mock_update,
            context=mock_context,
            response_type="command",
            return_text=True
        )
        
        assert result is None
    
    
    @pytest.mark.asyncio
    async def test_context_messages_error_handling(self, sample_config_data):
        """Test context message retrieval error handling."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config.side_effect = Exception("Config error")
            mock_history.get_history.return_value = []
            
            # Should not raise exception, should return empty list
            messages = await get_context_messages(
                update=mock_update,
                context=mock_context,
                response_type="command"
            )
            
            assert messages == []
    
    @pytest.mark.asyncio
    async def test_system_prompt_error_fallback(self):
        """Test system prompt fallback when config fails."""
        with patch_config_manager() as mock_config_manager:
            mock_config_manager.get_config.side_effect = Exception("Config error")
            
            prompt = await get_system_prompt("command", {})
            
            # Should fall back to default prompt
            assert prompt == gpt.DEFAULT_PROMPTS["command"]


# Integration test for the complete flow
class TestGPTIntegration:
    """Integration tests for complete GPT workflows."""
    
    @pytest.mark.asyncio
    async def test_complete_gpt_workflow(self, sample_user_data, sample_chat_data, sample_config_data):
        """Test complete GPT workflow from command to response."""
        # Create comprehensive mock update
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "/ask What is artificial intelligence?"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = sample_user_data["user_id"]
        mock_update.message.from_user.username = sample_user_data["username"]
        mock_update.message.date = datetime.now(timezone.utc)
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = sample_chat_data["chat_id"]
        mock_update.effective_chat.type = sample_chat_data["chat_type"]
        mock_update.effective_chat.title = sample_chat_data["title"]
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock API response
        mock_api_response = {
            "choices": [
                {
                    "message": {
                        "content": "Artificial intelligence (AI) is a branch of computer science that aims to create machines capable of intelligent behavior.",
                        "role": "assistant"
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 15,
                "completion_tokens": 25,
                "total_tokens": 40
            },
            "model": "gpt-4o-mini"
        }
        
        # Mock chat history
        chat_history = [
            {"text": "Previous question about technology", "is_user": True},
            {"text": "Previous AI response about technology", "is_user": False}
        ]
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.chat_logger') as mock_chat_logger:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_api_response)
            mock_history.get_history.return_value = chat_history
            mock_history.add_message = Mock()
            
            # Execute the complete workflow
            await ask_gpt_command(mock_update, mock_context)
            
            # Verify all components were called correctly
            mock_config_manager.get_config.assert_called()
            mock_client.chat.completions.create.assert_called_once()
            # /ask with a question stores the question and the answer
            assert mock_history.add_message.call_count == 2
            mock_chat_logger.info.assert_called_once()
            mock_update.message.reply_text.assert_called_once()
            
            # Verify the response was sent
            sent_response = mock_update.message.reply_text.call_args[0][0]
            assert "Artificial intelligence" in sent_response
            
            # Verify the API call structure
            api_call_args = mock_client.chat.completions.create.call_args
            messages = api_call_args[1]["messages"]
            
            # /ask with a question: system prompt and the question, no chat history
            assert [msg["role"] for msg in messages] == ["system", "user"]
            assert messages[1]["content"] == "What is artificial intelligence?"

# ============================================================================
# Error Handling and Retry Logic Tests (Task 8.2)
# ============================================================================

class TestAPIErrorHandling:
    """Test API error handling scenarios including rate limits, timeouts, and invalid responses."""
    
    @pytest.mark.asyncio
    async def test_gpt_response_api_rate_limit_error(self, sample_config_data):
        """Test handling of API rate limit errors."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.from_user.username = "testuser"
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        mock_update.effective_chat.title = None
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock rate limit error
        rate_limit_error = Exception("HTTP 429: Rate limit exceeded")
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.handle_error') as mock_handle_error:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(side_effect=rate_limit_error)
            mock_history.get_history.return_value = []
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
            mock_handle_error.assert_called_once_with(rate_limit_error, mock_update, return_text=True)
    
    @pytest.mark.asyncio
    async def test_gpt_response_api_timeout_error(self, sample_config_data):
        """Test handling of API timeout errors."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.from_user.username = "testuser"
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock timeout error
        timeout_error = Exception("Request timeout")
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.handle_error') as mock_handle_error:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(side_effect=timeout_error)
            mock_history.get_history.return_value = []
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
            mock_handle_error.assert_called_once_with(timeout_error, mock_update, return_text=True)
    
    @pytest.mark.asyncio
    async def test_gpt_response_invalid_api_response(self, sample_config_data):
        """Test handling of invalid API responses."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.from_user.username = "testuser"
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock invalid response (missing required fields)
        invalid_response = {"error": "Invalid request"}
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.handle_error') as mock_handle_error:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=invalid_response)
            mock_history.get_history.return_value = []
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
            mock_handle_error.assert_called_once()
    
    @pytest.mark.asyncio
    async def test_gpt_response_network_connection_error(self, sample_config_data):
        """Test handling of network connection errors."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.from_user.username = "testuser"
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        # Mock network connection error
        connection_error = ConnectionError("Network connection failed")
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.gpt.handle_error') as mock_handle_error:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(side_effect=connection_error)
            mock_history.get_history.return_value = []
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
            mock_handle_error.assert_called_once_with(connection_error, mock_update, return_text=True)


class TestErrorDiagnostics:
    """Test GPT error handling and feedback messages."""

    @pytest.mark.asyncio
    async def test_handle_error_delegates_to_error_handler(self):
        """Test that handle_error delegates to ErrorHandler with feedback message."""
        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=12345)
        mock_update.message = Mock()
        mock_update.message.reply_text = AsyncMock()

        test_error = Exception("Test error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()

            await gpt.handle_error(test_error, mock_update, return_text=False)

            mock_error_handler.handle_error.assert_called_once()

    @pytest.mark.asyncio
    async def test_handle_error_different_error_messages(self):
        """Test different exception types map to distinct user-facing feedback."""
        import httpx

        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=12345)

        scenarios = [
            (httpx.ConnectError("refused"), "Вибачте, сервіс GPT тимчасово недоступний. Спробуйте пізніше."),
            (httpx.ReadTimeout("timed out"), "Вибачте, сервіс GPT не відповів вчасно. Спробуйте пізніше."),
            (RuntimeError("boom"), "Вибачте, помилка з'єднання з сервісом GPT. Спробуйте пізніше."),
        ]

        for err, expected_message in scenarios:
            with patch('modules.gpt.ErrorHandler') as mock_error_handler:
                mock_error_handler.handle_error = AsyncMock()
                await gpt.handle_error(err, mock_update, return_text=False)
                feedback_message = mock_error_handler.handle_error.call_args[1]["feedback_message"]
                assert feedback_message == expected_message

    @pytest.mark.asyncio
    async def test_handle_error_return_text_mode(self):
        """Test error handling in return_text mode."""
        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=12345)
        test_error = Exception("Test error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()
            await gpt.handle_error(test_error, mock_update, return_text=True)
            call_args = mock_error_handler.handle_error.call_args
            assert call_args[1]["error"] == test_error
            assert call_args[1]["update"] == mock_update

    @pytest.mark.asyncio
    async def test_handle_error_telegram_send_error_message(self):
        """A failed Telegram send reports a send failure, not a GPT outage."""
        from telegram.error import BadRequest

        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=12345)

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()

            await gpt.handle_error(
                BadRequest("Can't parse entities: can't find end of the entity"), mock_update, return_text=False
            )

            feedback_message = mock_error_handler.handle_error.call_args[1]["feedback_message"]
            assert feedback_message == "Вибачте, не вдалося надіслати відповідь. Спробуйте ще раз."
            assert "GPT" not in feedback_message

    @pytest.mark.asyncio
    async def test_handle_error_no_update_object(self):
        """Test error handling when no update object is provided."""
        test_error = Exception("Test error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()
            await gpt.handle_error(test_error, None, return_text=True)
            call_args = mock_error_handler.handle_error.call_args
            assert call_args[1]["error"] == test_error
            assert call_args[1]["update"] is None






class TestFallbackAndGracefulDegradation:
    """Test fallback strategies and graceful degradation scenarios."""
    
    @pytest.mark.asyncio
    async def test_gpt_response_config_loading_failure(self):
        """Test GPT response when configuration loading fails."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.from_user.username = "testuser"
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_update.effective_user = mock_update.message.from_user
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        config_error = Exception("Config loading failed")
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.handle_error') as mock_handle_error:
            
            mock_config_manager.get_config = AsyncMock(side_effect=config_error)
            
            result = await gpt_response(
                update=mock_update,
                context=mock_context,
                response_type="command",
                return_text=True
            )
            
            assert result is None
            mock_handle_error.assert_called_once_with(config_error, mock_update, return_text=True)
    
    @pytest.mark.asyncio
    async def test_get_system_prompt_fallback_on_error(self):
        """Test system prompt fallback when configuration access fails."""
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.error_logger') as mock_error_logger:
            
            mock_config_manager.get_config = AsyncMock(side_effect=Exception("Config error"))
            
            prompt = await get_system_prompt("command", {})
            
            # Should fall back to default prompt
            assert prompt == gpt.DEFAULT_PROMPTS["command"]
            mock_error_logger.error.assert_called()
    
    @pytest.mark.asyncio
    async def test_get_context_messages_error_recovery(self, sample_config_data):
        """Test context message retrieval error recovery."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "Test message"
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.utils.chat_history_manager') as mock_history, \
             patch('modules.logger.error_logger') as mock_error_logger:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_history.get_history.side_effect = Exception("History access failed")
            
            # Should not raise exception, should return empty list
            messages = await get_context_messages(
                update=mock_update,
                context=mock_context,
                response_type="random"
            )
            
            assert messages == []
            mock_error_logger.error.assert_called()
    
    
    @pytest.mark.asyncio
    async def test_ask_gpt_command_empty_message_fallback(self, sample_config_data):
        """Test ask GPT command fallback when message is empty."""
        mock_update = Mock(spec=Update)
        mock_update.message = Mock(spec=Message)
        mock_update.message.reply_to_message = None
        mock_update.message.text = "/ask"  # No prompt provided
        mock_update.message.from_user = Mock(spec=User)
        mock_update.message.from_user.id = 12345
        mock_update.message.reply_text = AsyncMock()
        
        mock_update.effective_chat = Mock(spec=Chat)
        mock_update.effective_chat.id = 12345
        mock_update.effective_chat.type = "private"
        
        mock_context = Mock()
        mock_context.bot = Mock()
        mock_context.bot.username = "TestBot"
        
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": "Default response",
                        "role": "assistant"
                    }
                }
            ]
        }
        
        with patch_config_manager() as mock_config_manager, \
             patch('modules.gpt.client') as mock_client, \
             patch('modules.utils.chat_history_manager') as mock_history:
            
            mock_config_manager.get_config = AsyncMock(return_value=sample_config_data)
            mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
            mock_history.get_history.return_value = []
            mock_history.add_message = Mock()
            
            await ask_gpt_command(mock_update, mock_context)
            
            # Verify the default prompt was used
            call_args = mock_client.chat.completions.create.call_args
            messages = call_args[1]["messages"]
            user_message = next((msg for msg in messages if msg["role"] == "user"), None)
            assert user_message is not None
            assert user_message["content"] == "Привіт! Як я можу вам допомогти?"


class TestRetryMechanisms:
    """Test retry mechanisms and exponential backoff (if implemented)."""
    
    @pytest.mark.asyncio
    async def test_openai_client_retry_on_failure(self):
        """Test that OpenAI client handles retries appropriately."""
        client = OpenAIAsyncClient(
            api_key="test-key",
            base_url="https://api.openai.com/v1"
        )
        
        # Mock first call fails, second succeeds
        mock_response_success = Mock()
        mock_response_success.json.return_value = {
            "choices": [{"message": {"content": "Success", "role": "assistant"}}]
        }
        mock_response_success.raise_for_status.return_value = None
        
        mock_response_failure = Mock()
        mock_response_failure.raise_for_status.side_effect = Exception("Temporary failure")
        
        with patch.object(client._client, 'post') as mock_post:
            # First call fails, second succeeds
            mock_post.side_effect = [mock_response_failure, mock_response_success]
            
            # The first call should raise an exception (no built-in retry in current implementation)
            with pytest.raises(Exception, match="Temporary failure"):
                await client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": "Test"}],
                    max_tokens=100,
                    temperature=0.7
                )
    
    @pytest.mark.asyncio
    async def test_api_health_check_retry_behavior(self):
        """Test API health check behavior on failures."""
        with patch('httpx.AsyncClient') as mock_client_class:
            mock_client = AsyncMock()
            
            # First call fails, second succeeds
            mock_response_fail = Mock()
            mock_response_fail.status_code = 500
            mock_response_success = Mock()
            mock_response_success.status_code = 200
            
            mock_client.get.side_effect = [mock_response_fail, mock_response_success]
            mock_client_class.return_value.__aenter__.return_value = mock_client
            
            # First call should return False
            result1 = await check_api_health()
            assert result1 is False
            
            # Second call should return True
            result2 = await check_api_health()
            assert result2 is True
    


class TestErrorContextAndLogging:
    """Test error context creation and logging functionality."""

    @pytest.mark.asyncio
    async def test_handle_error_context_creation(self):
        """Test that handle_error creates proper error context."""
        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=-1001234567890)
        mock_update.message = Mock()
        mock_update.message.reply_text = AsyncMock()

        test_error = Exception("Test error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()

            await gpt.handle_error(test_error, mock_update, return_text=True)

            call_args = mock_error_handler.handle_error.call_args
            assert call_args[1]["error"] == test_error
            assert call_args[1]["update"] == mock_update
            assert call_args[1]["context"] is None

    @pytest.mark.asyncio
    async def test_handle_error_with_partial_update_info(self):
        """Test error handling with partial update information."""
        mock_update = Mock(spec=Update)
        mock_update.effective_user = None
        mock_update.effective_chat = Mock(id=12345)
        mock_update.message = Mock()
        mock_update.message.reply_text = AsyncMock()

        test_error = Exception("Test error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()

            await gpt.handle_error(test_error, mock_update, return_text=False)

            call_args = mock_error_handler.handle_error.call_args
            assert call_args[1]["error"] == test_error
            assert call_args[1]["update"] == mock_update

    @pytest.mark.asyncio
    async def test_error_logging_integration(self):
        """Test that errors are properly logged through the error handling system."""
        mock_update = Mock(spec=Update)
        mock_update.effective_user = Mock(id=12345)
        mock_update.effective_chat = Mock(id=12345)
        mock_update.message = Mock()
        mock_update.message.reply_text = AsyncMock()

        test_error = ValueError("Test validation error")

        with patch('modules.gpt.ErrorHandler') as mock_error_handler:
            mock_error_handler.handle_error = AsyncMock()

            await gpt.handle_error(test_error, mock_update, return_text=False)

            call_args = mock_error_handler.handle_error.call_args
            assert call_args[1]["error"] == test_error
            assert call_args[1]["update"] == mock_update
            assert call_args[1]["propagate"] is True

class TestSanitizeResponseText:
    """Tests for stripping stray characters from model replies."""

    def test_removes_cjk_leaked_into_ukrainian(self):
        text = "Перевіряйте попередження KNMI для актуальних штормових警告."
        assert gpt.sanitize_response_text(text) == "Перевіряйте попередження KNMI для актуальних штормових."

    def test_collapses_spaces_around_removed_cjk(self):
        assert gpt.sanitize_response_text("сильний 警告 вітер") == "сильний вітер"

    def test_keeps_reply_written_in_cjk(self):
        text = "今天天气很好，风很大。"
        assert gpt.sanitize_response_text(text) == text

    def test_removes_invisible_and_control_characters(self):
        assert gpt.sanitize_response_text("a​b⁨c\x07d﻿") == "abcd"

    def test_keeps_emoji_and_formatting(self):
        text = "- 🌡️ Температура: 11.8°C\n- 👨‍👩‍👧 *жирний*\n\tвідступ"
        assert gpt.sanitize_response_text(text) == text

    def test_keeps_cjk_when_requested(self):
        text = "Китайською це 鸡巴 (jība)."
        assert gpt.sanitize_response_text(text, keep_cjk=True) == text


class TestAsksForCjk:
    """Tests for detecting that the user wants a CJK-language answer."""

    def test_detects_language_name_in_replied_message(self):
        messages = [
            {"role": "system", "content": "Відповідай китайською, якщо треба."},
            {"role": "user", "content": "The question refers to this message:\nЦікаво як китайською хуй"},
            {"role": "user", "content": "Дай відповідь на це повідомлення."},
        ]
        assert gpt._asks_for_cjk(messages)

    def test_detects_cjk_text_from_user(self):
        assert gpt._asks_for_cjk([{"role": "user", "content": "що означає 警告?"}])

    def test_ignores_system_and_unrelated_messages(self):
        messages = [
            {"role": "system", "content": "Chinese characters must not leak."},
            {"role": "user", "content": "яка погода в Києві?"},
        ]
        assert not gpt._asks_for_cjk(messages)


class TestSplitReaction:
    """Tests for reading the reaction a model reply asks for."""

    def test_marker_with_text(self):
        assert gpt._split_reaction("[react:🔥] Круто, вітаю!") == ("🔥", "Круто, вітаю!")

    def test_marker_alone(self):
        assert gpt._split_reaction("[react:👍]") == ("👍", "")

    def test_lone_emoji_is_a_reaction(self):
        assert gpt._split_reaction(" 👍 ") == ("👍", "")

    def test_variation_selector_is_ignored(self):
        assert gpt._split_reaction("[react:❤️] дякую") == ("❤", "дякую")
        assert gpt._split_reaction("❤️") == ("❤", "")

    def test_marker_at_the_end(self):
        assert gpt._split_reaction("Ну це сильно [react:🤯]") == ("🤯", "Ну це сильно")

    def test_unsupported_emoji_is_dropped_from_text(self):
        assert gpt._split_reaction("[react:🦖] Ого") == (None, "Ого")

    def test_unsupported_emoji_alone_is_kept_as_text(self):
        assert gpt._split_reaction("[react:🦖]") == (None, "🦖")

    def test_plain_text_and_emoji_inside_text(self):
        assert gpt._split_reaction("Ок 👍") == (None, "Ок 👍")
        assert gpt._split_reaction("🤔🤔") == (None, "🤔🤔")


class TestReactionReplies:
    """gpt_response puts the requested reaction on the message it answers."""

    @staticmethod
    def _update(chat_type: str = "private"):
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.message.reply_to_message = None
        update.message.text = "ага, поняв"
        update.message.message_id = 7
        update.message.date = datetime.now(timezone.utc)
        update.message.reply_text = AsyncMock()
        update.message.set_reaction = AsyncMock(return_value=True)
        update.effective_chat = Mock(spec=Chat)
        update.effective_chat.id = 1
        update.effective_chat.type = chat_type
        update.effective_chat.title = None
        update.effective_user = Mock(spec=User)
        update.effective_user.id = 2
        update.effective_user.first_name = "Max"
        update.effective_user.username = "max"
        return update

    async def _run(self, update, model_reply: str, response_type: str = "private"):
        context = Mock(spec=CallbackContext)
        context.bot = Mock()
        context.bot.username = "TestBot"
        context.bot_data = {}
        config = Mock()
        config.get_config = AsyncMock(return_value={})
        with patch("modules.gpt.get_shared_config_manager", return_value=config), \
             patch("modules.gpt.get_context_messages", AsyncMock(return_value=[])), \
             patch("modules.gpt._link_context_message", AsyncMock(return_value=None)), \
             patch("modules.gpt._complete_with_tools", AsyncMock(return_value=model_reply)) as complete, \
             patch("modules.gpt.send_aliexpress_sticker_if_needed", AsyncMock()), \
             patch("modules.utils.chat_history_manager") as history:
            await gpt_response(update, context, response_type=response_type)
        return complete.call_args[0][1][0]["content"], history.add_message.call_args[0][1]

    @pytest.mark.asyncio
    async def test_reaction_only_reply_sends_no_text(self):
        update = self._update()
        system_prompt, stored = await self._run(update, "[react:👍]")
        assert gpt.REACTION_RULE in system_prompt
        update.message.set_reaction.assert_awaited_once()
        assert update.message.set_reaction.call_args[0][0].emoji == "👍"
        update.message.reply_text.assert_not_called()
        assert stored["text"] == "[react:👍]"

    @pytest.mark.asyncio
    async def test_reaction_with_text(self):
        update = self._update()
        _, stored = await self._run(update, "[react:🔥] Вітаю!")
        assert update.message.set_reaction.call_args[0][0].emoji == "🔥"
        assert update.message.reply_text.call_args[0][0] == "Вітаю!"
        assert stored["text"] == "[react:🔥] Вітаю!"

    @pytest.mark.asyncio
    async def test_refused_reaction_falls_back_to_text(self):
        from telegram.error import BadRequest
        update = self._update()
        update.message.set_reaction = AsyncMock(side_effect=BadRequest("Reaction_invalid"))
        _, stored = await self._run(update, "👍")
        assert update.message.reply_text.call_args[0][0] == "👍"
        assert stored["text"] == "👍"

    @pytest.mark.asyncio
    async def test_random_replies_can_react(self):
        update = self._update("group")
        system_prompt, _ = await self._run(update, "[react:🤣]", response_type="random")
        assert gpt.RANDOM_REACTION_RULE in system_prompt
        assert update.message.set_reaction.call_args[0][0].emoji == "🤣"
        update.message.reply_text.assert_not_called()

    @pytest.mark.asyncio
    async def test_commands_do_not_react(self):
        update = self._update()
        system_prompt, _ = await self._run(update, "👍", response_type="command")
        assert gpt.REACTION_RULE not in system_prompt
        update.message.set_reaction.assert_not_called()
        assert update.message.reply_text.call_args[0][0] == "👍"
