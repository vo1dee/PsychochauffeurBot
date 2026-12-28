"""
Tests for the user management module.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from telegram import Chat, ChatPermissions, Message, Update
from telegram.error import TelegramError
from telegram.ext import CallbackContext

from config_v2.schema import ChatBehaviorConfig
from modules.handlers.admin_commands import mute_command, unmute_command
from modules.user_management import (
    RESTRICT_DURATION_RANGE,
    _unrestrict_user,
    handle_restriction_sticker,
    restrict_user,
)


class TestUserManagement:
    """Test user management functionality."""

    @pytest.fixture
    def mock_update(self):
        """Create a mock update."""
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.effective_chat = Mock(spec=Chat)
        update.effective_chat.id = 12345
        update.effective_chat.type = "group"
        return update

    @pytest.fixture
    def mock_context(self):
        """Create a mock context."""
        return Mock(spec=CallbackContext)

    def test_restrict_duration_range_constant(self):
        """Test that RESTRICT_DURATION_RANGE is properly configured."""
        assert RESTRICT_DURATION_RANGE == (1, 15)
        assert len(RESTRICT_DURATION_RANGE) == 2
        assert RESTRICT_DURATION_RANGE[0] < RESTRICT_DURATION_RANGE[1]

    @pytest.mark.asyncio
    async def test_restrict_user_no_message(self, mock_context):
        """Test restrict_user with no message in update."""
        update = Mock(spec=Update)
        update.message = None

        with patch("modules.user_management.error_logger") as mock_logger:
            await restrict_user(update, mock_context)
            mock_logger.error.assert_called_once_with("No message found in update")

    @pytest.mark.asyncio
    async def test_restrict_user_with_valid_update(self, mock_update, mock_context):
        """Test restrict_user with valid update."""
        with patch("modules.user_management.general_logger") as mock_logger:
            await restrict_user(mock_update, mock_context)
            assert mock_logger.info.call_count >= 1
            # Check that the function was called and logged appropriately
            call_args_list = [call[0][0] for call in mock_logger.info.call_args_list]
            log_messages = " ".join(call_args_list)
            assert "[restrict_user]" in log_messages
            assert "chat_id=12345" in log_messages
            assert "chat_type=group" in log_messages

    @pytest.mark.asyncio
    async def test_restrict_user_with_no_chat(self, mock_context):
        """Test restrict_user with no effective chat."""
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.effective_chat = None

        with patch("modules.user_management.general_logger") as mock_logger:
            await restrict_user(update, mock_context)
            assert mock_logger.info.call_count >= 2
            # Check that the function was called and logged appropriately
            call_args_list = [call[0][0] for call in mock_logger.info.call_args_list]
            log_messages = " ".join(call_args_list)
            assert "chat_id=None" in log_messages
            assert "chat_type=None" in log_messages


class TestUserManagementIntegration:
    """Test user management integration scenarios."""

    @pytest.mark.asyncio
    async def test_restrict_user_with_config_manager(self):
        """Test restrict_user with config manager integration."""
        update = Mock(spec=Update)
        update.message = Mock(spec=Message)
        update.effective_chat = Mock(spec=Chat)
        update.effective_chat.id = 12345
        update.effective_chat.type = "group"

        context = Mock(spec=CallbackContext)

        with patch("modules.user_management.get_config", new=AsyncMock(return_value=ChatBehaviorConfig())):
            with patch("modules.user_management.general_logger"):
                await restrict_user(update, context)
                # Should not raise any errors
                assert True

    def test_module_imports(self):
        """Test that all required modules are imported correctly."""
        import modules.user_management as um

        # Test that constants are available
        assert hasattr(um, "RESTRICT_DURATION_RANGE")

        # Test that functions are available
        assert hasattr(um, "restrict_user")
        assert callable(um.restrict_user)


class TestAutoUnrestrict:
    """The timeout ends with a notice in the chat."""

    @staticmethod
    def _context() -> Mock:
        context = Mock()
        context.bot = AsyncMock()
        context.bot.get_chat_member.return_value = Mock(status="member")
        context.job_queue.get_jobs_by_name.return_value = []
        return context

    @pytest.mark.asyncio
    @pytest.mark.parametrize("handler", [restrict_user, handle_restriction_sticker])
    async def test_notice_sent_when_timeout_ends(self, handler):
        message = Mock(reply_text=AsyncMock())
        message.from_user = Mock(id=7, first_name="Daria")
        message.sticker.file_unique_id = "trigger"
        update = Mock(message=message, effective_message=message)
        update.effective_chat = Mock(id=-100, type="supergroup")
        context = self._context()
        config = ChatBehaviorConfig(restrictions_enabled=True, restriction_sticker_unique_id="trigger")

        with (
            patch("modules.user_management.get_config", new=AsyncMock(return_value=config)),
            patch("modules.user_management.time.time", return_value=1000),
        ):
            await handler(update, context)

        until_date = context.bot.restrict_chat_member.call_args.kwargs["until_date"]
        job = context.job_queue.run_once.call_args
        # Telegram must still hold the restriction when the job fires, or the notice is skipped
        still_restricted = 1000 + job.kwargs["when"] < until_date
        assert still_restricted

        context.job = Mock(data=job.kwargs["data"])
        context.bot.get_chat_member.return_value = Mock(status="restricted", can_send_messages=False)
        with patch("modules.user_management.privacy.is_private", return_value=False):
            await job.args[0](context)
        notice = context.bot.send_message.call_args.kwargs
        assert '<a href="tg://user?id=7">Daria</a>, вас розпсихопаркували' in notice["text"]
        assert notice["parse_mode"] == "HTML"
        # Anything less than every permission leaves the user partly restricted for good
        permissions = context.bot.restrict_chat_member.call_args.kwargs["permissions"]
        assert permissions == ChatPermissions.all_permissions()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("private", [False, True])
    async def test_notice_escapes_name_and_hides_private_user(self, private):
        context = self._context()
        context.job = Mock(data={"chat_id": -100, "user_id": 7, "user_name": "<Daria>"})
        context.bot.get_chat_member.return_value = Mock(status="restricted", can_send_messages=False)
        with patch("modules.user_management.privacy.is_private", return_value=private):
            await _unrestrict_user(context)
        text = context.bot.send_message.call_args.kwargs["text"]
        assert ("tg://user?id=7" in text) is not private
        assert ("&lt;Daria&gt;" in text) is not private
        assert "<Daria>" not in text

    @pytest.mark.asyncio
    async def test_no_notice_when_already_unrestricted(self):
        context = self._context()
        context.job = Mock(data={"chat_id": -100, "user_id": 7, "user_name": "Daria"})
        await _unrestrict_user(context)
        context.bot.send_message.assert_not_called()


class TestMuteCommands:
    """/mute and /unmute manage the restriction together with its auto-unmute job."""

    @staticmethod
    def _setup(args: list[str]) -> tuple[Mock, Mock, Mock]:
        update = Mock(message=Mock(reply_text=AsyncMock(), reply_to_message=None))
        update.effective_chat = Mock(id=-100, type="supergroup")
        update.effective_user = Mock(id=1)
        target = Mock(status="member", user=Mock(id=7, first_name="Daria", username=None))
        context = Mock(args=args, bot=AsyncMock())
        context.bot.get_chat_member.side_effect = [Mock(status="administrator"), target]
        old_job = Mock()
        context.job_queue.get_jobs_by_name.side_effect = lambda name: [old_job] if name == "unrestrict_-100_7" else []
        return update, context, old_job

    @pytest.mark.asyncio
    async def test_mute_again_replaces_previous_job(self):
        update, context, old_job = self._setup(["7", "60"])
        await mute_command(update, context)

        old_job.schedule_removal.assert_called_once()
        context.job_queue.run_once.assert_called_once()
        job = context.job_queue.run_once.call_args.kwargs
        assert job["when"] == 3600
        assert job["name"] == "unrestrict_-100_7"
        permissions = context.bot.restrict_chat_member.call_args.kwargs["permissions"]
        assert permissions == ChatPermissions.no_permissions()

    @pytest.mark.asyncio
    async def test_failed_mute_keeps_previous_job(self):
        update, context, old_job = self._setup(["7", "60"])
        context.bot.restrict_chat_member.side_effect = TelegramError("no rights")
        await mute_command(update, context)

        old_job.schedule_removal.assert_not_called()
        context.job_queue.run_once.assert_not_called()

    @pytest.mark.asyncio
    async def test_unmute_restores_all_permissions_and_cancels_job(self):
        update, context, old_job = self._setup(["7"])
        await unmute_command(update, context)

        permissions = context.bot.restrict_chat_member.call_args.kwargs["permissions"]
        assert permissions == ChatPermissions.all_permissions()
        old_job.schedule_removal.assert_called_once()
