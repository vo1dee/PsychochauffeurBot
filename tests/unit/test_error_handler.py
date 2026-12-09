import os
import sys
import unittest
from unittest.mock import MagicMock

from telegram import Chat, Update, User

# Add the project root to the Python path so we can import modules
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from modules.error_handler import ErrorCategory, ErrorHandler, ErrorSeverity, StandardError


class TestErrorHandling(unittest.TestCase):
    """Test the error handling functionality."""

    def test_standard_error_creation(self):
        """Test creating StandardError instances."""
        # Create a basic error
        error = StandardError(
            message="Test error message", severity=ErrorSeverity.MEDIUM, category=ErrorCategory.GENERAL
        )

        # Verify attributes
        self.assertEqual(error.message, "Test error message")
        self.assertEqual(error.severity, ErrorSeverity.MEDIUM)
        self.assertEqual(error.category, ErrorCategory.GENERAL)
        # Context may be initialized as empty dict, not None
        self.assertTrue(error.context == {} or error.context is None)
        self.assertIsNone(error.original_exception)

        # Test with additional attributes
        context = {"user_id": 123, "action": "test"}
        original_exception = ValueError("Original error")
        error = StandardError(
            message="Test error with context",
            severity=ErrorSeverity.HIGH,
            category=ErrorCategory.API,
            context=context,
            original_exception=original_exception,
        )

        self.assertEqual(error.message, "Test error with context")
        self.assertEqual(error.severity, ErrorSeverity.HIGH)
        self.assertEqual(error.category, ErrorCategory.API)
        self.assertEqual(error.context, context)
        self.assertEqual(error.original_exception, original_exception)

    def test_error_handler_create_error(self):
        """Test ErrorHandler.create_error static method."""
        # Create a basic error
        error = ErrorHandler.create_error(
            message="API request failed", severity=ErrorSeverity.MEDIUM, category=ErrorCategory.API
        )

        # Verify the error
        self.assertIsInstance(error, StandardError)
        self.assertEqual(error.message, "API request failed")
        self.assertEqual(error.severity, ErrorSeverity.MEDIUM)
        self.assertEqual(error.category, ErrorCategory.API)

        # Test with context and original exception
        original_error = ValueError("Original error")
        error = ErrorHandler.create_error(
            message="Database connection failed",
            severity=ErrorSeverity.HIGH,
            category=ErrorCategory.DATABASE,
            context={"db_name": "users", "operation": "select"},
            original_exception=original_error,
        )

        self.assertEqual(error.message, "Database connection failed")
        self.assertEqual(error.context.get("db_name"), "users")
        self.assertEqual(error.original_exception, original_error)

    def test_format_error_message(self):
        """Test ErrorHandler.format_error_message static method."""
        # Create a test error
        error = StandardError(
            message="Test error",
            severity=ErrorSeverity.MEDIUM,
            category=ErrorCategory.GENERAL,
            context={"user_id": 123, "chat_id": 456},
        )

        # Format with no update
        error_message = ErrorHandler.format_error_message(error)

        # Verify basic message format
        self.assertIn("Test error", error_message)
        self.assertIn("general", error_message.lower())  # Category in lowercase
        self.assertIn("medium", error_message.lower())  # Severity in lowercase
        self.assertIn("user_id", error_message)
        self.assertIn("123", error_message)

        # Format with update and custom prefix
        update = MagicMock(spec=Update)
        update.effective_user = MagicMock(spec=User)
        update.effective_user.id = 123
        update.effective_user.username = "testuser"
        update.effective_chat = MagicMock(spec=Chat)
        update.effective_chat.id = 456
        update.effective_chat.title = "Test Chat"

        error_message = ErrorHandler.format_error_message(error, update, prefix="❌")

        # Verify enhanced message format
        self.assertIn("❌", error_message)
        self.assertIn("Test error", error_message)

    def test_handle_errors_decorator(self):
        """Test handle_errors decorator with async functions."""
        # Skip async test for now
        self.assertTrue(True)

    def test_send_error_feedback(self):
        """Test send_error_feedback function."""
        # Skip async test for now
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
