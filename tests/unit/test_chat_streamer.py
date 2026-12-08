import logging
import unittest
from unittest.mock import MagicMock

from modules.chat_streamer import ChatStreamer


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class TestChatStreamer(unittest.IsolatedAsyncioTestCase):
    """Test the ChatStreamer functionality."""

    async def asyncSetUp(self):
        self.streamer = ChatStreamer()
        self.handler = _ListHandler()
        self.streamer._chat_logger.addHandler(self.handler)
        self.streamer._chat_logger.setLevel(logging.INFO)

    async def asyncTearDown(self):
        await self.streamer.close()

    async def test_stream_message(self):
        """Test streaming a text message to the chat logger."""
        update = MagicMock()
        update.message = MagicMock()
        update.message.text = "Test message"
        update.effective_chat = MagicMock()
        update.effective_chat.id = "123456789"
        update.effective_chat.type = "group"
        update.effective_chat.title = "Test Group"
        update.effective_user = MagicMock()
        update.effective_user.username = "testuser"

        await self.streamer.stream_message(update, MagicMock())

        self.assertEqual(len(self.handler.records), 1)
        rec = self.handler.records[0]
        self.assertEqual(rec.getMessage(), "Test message")
        self.assertEqual(rec.username, "testuser")
        self.assertEqual(rec.chattitle, "Test Group")
        self.assertEqual(rec.chat_type, "group")
        self.assertEqual(rec.chat_id, "123456789")

    async def test_stream_message_no_text(self):
        """Test streaming a message with no text and no known media type."""
        update = MagicMock()
        update.message = MagicMock()
        update.message.text = None
        update.message.sticker = None
        update.message.photo = None
        update.message.video = None
        update.message.voice = None
        update.message.audio = None
        update.message.document = None
        update.message.animation = None
        update.effective_chat = MagicMock()
        update.effective_chat.id = "123456789"
        update.effective_chat.type = "group"
        update.effective_chat.title = "Test Group"
        update.effective_user = MagicMock()
        update.effective_user.username = "testuser"

        await self.streamer.stream_message(update, MagicMock())

        self.assertEqual(len(self.handler.records), 1)
        rec = self.handler.records[0]
        self.assertEqual(rec.getMessage(), "[OTHER MEDIA]")
        self.assertEqual(rec.username, "testuser")
        self.assertEqual(rec.chattitle, "Test Group")
        self.assertEqual(rec.chat_type, "group")

    async def test_close(self):
        """Test closing the streamer restores original handlers."""
        original_handlers_count = len(self.streamer._original_handlers)

        await self.streamer.close()

        self.assertIsNotNone(self.streamer._chat_logger)
        self.assertEqual(len(self.streamer._chat_logger.handlers), original_handlers_count)
