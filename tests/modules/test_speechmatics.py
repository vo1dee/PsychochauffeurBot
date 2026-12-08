"""
Tests for the speechmatics module.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from telegram import Bot

from modules.speechmatics import (
    SPEECHMATICS_API_URL,
    SpeechmaticsLanguageNotExpected,
    SpeechmaticsNoSpeechDetected,
    SpeechmaticsRussianDetected,
    transcribe_telegram_voice,
)


class TestSpeechmaticsExceptions:
    """Test speechmatics custom exceptions."""

    def test_speechmatics_language_not_expected_exception(self):
        """Test SpeechmaticsLanguageNotExpected exception."""
        with pytest.raises(SpeechmaticsLanguageNotExpected):
            raise SpeechmaticsLanguageNotExpected("Language not expected")

    def test_speechmatics_russian_detected_exception(self):
        """Test SpeechmaticsRussianDetected exception."""
        with pytest.raises(SpeechmaticsRussianDetected):
            raise SpeechmaticsRussianDetected("Russian detected")

    def test_speechmatics_no_speech_detected_exception(self):
        """Test SpeechmaticsNoSpeechDetected exception."""
        with pytest.raises(SpeechmaticsNoSpeechDetected):
            raise SpeechmaticsNoSpeechDetected("No speech detected")

    def test_exception_inheritance(self):
        """Test that custom exceptions inherit from Exception."""
        assert issubclass(SpeechmaticsLanguageNotExpected, Exception)
        assert issubclass(SpeechmaticsRussianDetected, Exception)
        assert issubclass(SpeechmaticsNoSpeechDetected, Exception)


class TestSpeechmaticsConstants:
    """Test speechmatics constants."""

    def test_speechmatics_api_url(self):
        """Test SPEECHMATICS_API_URL constant."""
        assert SPEECHMATICS_API_URL == "https://asr.api.speechmatics.com/v2/jobs/"
        assert isinstance(SPEECHMATICS_API_URL, str)
        assert SPEECHMATICS_API_URL.startswith("https://")


class TestTranscribeTelegramVoice:
    """Test transcribe_telegram_voice function."""

    @pytest.fixture
    def mock_bot(self):
        """Create a mock bot."""
        return Mock(spec=Bot)

    @pytest.mark.asyncio
    async def test_transcribe_telegram_voice_no_api_key(self, mock_bot):
        """Test transcribe_telegram_voice without API key."""
        with patch("modules.speechmatics.Config") as mock_config:
            mock_config.SPEECHMATICS_API_KEY = None

            with pytest.raises(RuntimeError) as exc_info:
                await transcribe_telegram_voice(mock_bot, "test_file_id")

            assert "Speechmatics API key is not set" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_transcribe_telegram_voice_with_api_key(self, mock_bot):
        """Test transcribe_telegram_voice uses the shared HTTP client with 30s timeout."""
        mock_file = Mock()
        mock_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"OggS-audio"))
        mock_bot.get_file = AsyncMock(return_value=mock_file)

        job_resp = Mock(status_code=201, text='{"id": "job-123"}')
        job_resp.json.return_value = {"id": "job-123"}

        status_resp = Mock(status_code=200, text='{"job": {"status": "done"}}')
        status_resp.json.return_value = {"job": {"status": "done"}}
        status_resp.raise_for_status = Mock()

        transcript_resp = Mock(status_code=200, text="  test transcript  ")
        transcript_resp.raise_for_status = Mock()

        mock_client = Mock()
        mock_client.post = AsyncMock(return_value=job_resp)
        mock_client.get = AsyncMock(side_effect=[status_resp, transcript_resp])

        with (
            patch("modules.speechmatics.Config") as mock_config,
            patch("modules.speechmatics.get_http_client", return_value=mock_client) as mock_get_client,
        ):
            mock_config.SPEECHMATICS_API_KEY = "test_api_key"
            result = await transcribe_telegram_voice(mock_bot, "test_file_id")

        assert result == "test transcript"
        mock_get_client.assert_called_once()
        assert mock_client.post.await_args.kwargs["timeout"] == 30.0
        for call in mock_client.get.await_args_list:
            assert call.kwargs["timeout"] == 30.0

    def test_transcribe_telegram_voice_default_language(self):
        """Test that transcribe_telegram_voice has correct default language."""
        import inspect

        sig = inspect.signature(transcribe_telegram_voice)
        assert sig.parameters["language"].default == "uk"

    def test_transcribe_telegram_voice_parameters(self):
        """Test transcribe_telegram_voice function parameters."""
        import inspect

        sig = inspect.signature(transcribe_telegram_voice)

        # Check required parameters
        assert "bot" in sig.parameters
        assert "file_id" in sig.parameters
        assert "language" in sig.parameters

        # Check parameter types
        assert sig.parameters["bot"].annotation is Bot
        assert sig.parameters["file_id"].annotation is str
        assert sig.parameters["language"].annotation is str


class TestSpeechmaticsIntegration:
    """Test speechmatics integration scenarios."""

    def test_module_imports(self):
        """Test that all required modules are imported correctly."""
        import modules.speechmatics as sm

        # Test that functions are available
        assert hasattr(sm, "transcribe_telegram_voice")
        assert callable(sm.transcribe_telegram_voice)

        # Test that exceptions are available
        assert hasattr(sm, "SpeechmaticsLanguageNotExpected")
        assert hasattr(sm, "SpeechmaticsRussianDetected")
        assert hasattr(sm, "SpeechmaticsNoSpeechDetected")

        # Test that constants are available
        assert hasattr(sm, "SPEECHMATICS_API_URL")

    def test_speechmatics_dependencies(self):
        """Test that speechmatics has all required dependencies."""
        import modules.speechmatics as sm

        # Should be able to import without errors
        assert hasattr(sm, "get_http_client")
        assert hasattr(sm, "asyncio")
        assert hasattr(sm, "pyjson")

    @pytest.mark.asyncio
    async def test_speechmatics_error_handling(self):
        """Test speechmatics error handling."""
        mock_bot = Mock(spec=Bot)

        # Test with no API key
        with patch("modules.speechmatics.Config") as mock_config:
            mock_config.SPEECHMATICS_API_KEY = ""

            with pytest.raises(RuntimeError):
                await transcribe_telegram_voice(mock_bot, "test_file_id")

    def test_speechmatics_exception_messages(self):
        """Test that speechmatics exceptions can carry messages."""
        # Test that exceptions can be raised with custom messages
        try:
            raise SpeechmaticsLanguageNotExpected("Custom language error")
        except SpeechmaticsLanguageNotExpected as e:
            assert str(e) == "Custom language error"

        try:
            raise SpeechmaticsRussianDetected("Custom Russian error")
        except SpeechmaticsRussianDetected as e:
            assert str(e) == "Custom Russian error"

        try:
            raise SpeechmaticsNoSpeechDetected("Custom no speech error")
        except SpeechmaticsNoSpeechDetected as e:
            assert str(e) == "Custom no speech error"
