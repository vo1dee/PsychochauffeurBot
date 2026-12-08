"""
Unit tests for ScreenshotManager functionality.
"""

import asyncio
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from unittest.mock import Mock, patch

import pytest

from modules.const import KYIV_TZ, Config
from modules.utils import ScreenshotManager


@pytest.fixture
def screenshot_manager():
    temp_dir = tempfile.mkdtemp()
    original_dir = Config.SCREENSHOT_DIR
    Config.SCREENSHOT_DIR = os.path.join(temp_dir, "screenshots")
    ScreenshotManager._instance = None
    manager = ScreenshotManager()
    try:
        yield manager
    finally:
        Config.SCREENSHOT_DIR = original_dir
        shutil.rmtree(temp_dir, ignore_errors=True)
        ScreenshotManager._instance = None


class TestScreenshotManager:
    """Test cases for ScreenshotManager class."""

    def test_singleton(self, screenshot_manager):
        assert ScreenshotManager() is screenshot_manager

    def test_initialization(self, screenshot_manager):
        assert screenshot_manager.timezone is not None
        assert screenshot_manager.schedule_time is not None
        assert screenshot_manager.FRESHNESS_THRESHOLD_HOURS == 6

    def test_check_wkhtmltoimage_availability_success(self, screenshot_manager):
        with (
            patch("os.path.exists", return_value=True),
            patch("os.access", return_value=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "wkhtmltoimage 0.12.6"
            assert screenshot_manager._check_wkhtmltoimage_availability() is True
            mock_run.assert_called_once()

    def test_check_wkhtmltoimage_availability_failure(self, screenshot_manager):
        with patch("os.path.exists", return_value=False):
            assert screenshot_manager._check_wkhtmltoimage_availability() is False

        with patch("os.path.exists", return_value=True), patch("os.access", return_value=False):
            assert screenshot_manager._check_wkhtmltoimage_availability() is False

        for exc in (
            FileNotFoundError(),
            subprocess.CalledProcessError(1, "cmd", stderr="error"),
            subprocess.TimeoutExpired("cmd", 10),
        ):
            with (
                patch("os.path.exists", return_value=True),
                patch("os.access", return_value=True),
                patch("subprocess.run", side_effect=exc),
            ):
                assert screenshot_manager._check_wkhtmltoimage_availability() is False

    @pytest.mark.asyncio
    async def test_ensure_screenshot_directory_success(self, screenshot_manager):
        if os.path.exists(Config.SCREENSHOT_DIR):
            shutil.rmtree(Config.SCREENSHOT_DIR)
        assert await screenshot_manager.ensure_screenshot_directory() is True
        assert os.path.isdir(Config.SCREENSHOT_DIR)

    @pytest.mark.asyncio
    async def test_ensure_screenshot_directory_already_exists(self, screenshot_manager):
        os.makedirs(Config.SCREENSHOT_DIR, exist_ok=True)
        assert await screenshot_manager.ensure_screenshot_directory() is True

    @pytest.mark.asyncio
    async def test_ensure_screenshot_directory_permission_error(self, screenshot_manager):
        with patch("os.makedirs", side_effect=PermissionError("Permission denied")):
            assert await screenshot_manager.ensure_screenshot_directory() is False

    @pytest.mark.asyncio
    async def test_ensure_screenshot_directory_file_exists_as_directory(self, screenshot_manager):
        os.makedirs(os.path.dirname(Config.SCREENSHOT_DIR), exist_ok=True)
        with open(Config.SCREENSHOT_DIR, "w") as f:
            f.write("test")
        assert await screenshot_manager.ensure_screenshot_directory() is False

    def test_get_screenshot_path(self, screenshot_manager):
        path = screenshot_manager.get_screenshot_path()
        assert path.startswith(Config.SCREENSHOT_DIR)
        assert path.endswith("_kyiv.png")
        assert "flares_" in path
        assert datetime.now(KYIV_TZ).strftime("%Y-%m-%d") in path

    @pytest.mark.asyncio
    async def test_take_screenshot_simple_success(self, screenshot_manager):
        output_path = os.path.join(Config.SCREENSHOT_DIR, "test_screenshot.png")
        screenshot_manager.config = Mock()
        with (
            patch("imgkit.from_url") as mock_imgkit,
            patch("os.path.exists", return_value=True),
            patch("os.path.getsize", return_value=5000),
            patch("os.rename"),
            patch("modules.utils.asyncio.sleep", return_value=None),
        ):
            result = await screenshot_manager.take_screenshot_simple("https://example.com", output_path)
            assert result == output_path
            mock_imgkit.assert_called_once()

    @pytest.mark.asyncio
    async def test_take_screenshot_simple_no_config(self, screenshot_manager):
        screenshot_manager.config = None
        result = await screenshot_manager.take_screenshot_simple("https://example.com", "out.png")
        assert result is None

    @pytest.mark.asyncio
    async def test_take_screenshot_simple_imgkit_error(self, screenshot_manager):
        screenshot_manager.config = Mock()
        with patch("imgkit.from_url", side_effect=Exception("imgkit error")):
            result = await screenshot_manager.take_screenshot_simple("https://example.com", "out.png")
            assert result is None

    @pytest.mark.asyncio
    async def test_take_screenshot_success(self, screenshot_manager):
        output_path = os.path.join(Config.SCREENSHOT_DIR, "test_screenshot.png")
        with (
            patch.object(screenshot_manager, "_check_wkhtmltoimage_availability", return_value=True),
            patch.object(screenshot_manager, "ensure_screenshot_directory", return_value=True),
            patch.object(screenshot_manager, "take_screenshot_simple", return_value=output_path),
            patch.object(screenshot_manager, "_validate_screenshot_content", return_value=True),
        ):
            assert await screenshot_manager.take_screenshot("https://example.com", output_path) == output_path

    @pytest.mark.asyncio
    async def test_take_screenshot_tool_unavailable(self, screenshot_manager):
        with patch.object(screenshot_manager, "_check_wkhtmltoimage_availability", return_value=False):
            assert await screenshot_manager.take_screenshot("https://example.com", "out.png") is None

    @pytest.mark.asyncio
    async def test_take_screenshot_invalid_inputs(self, screenshot_manager):
        assert await screenshot_manager.take_screenshot("", "output.png") is None
        assert await screenshot_manager.take_screenshot("https://example.com", "") is None
        assert await screenshot_manager.take_screenshot(None, "output.png") is None
        assert await screenshot_manager.take_screenshot("https://example.com", None) is None

    @pytest.mark.asyncio
    async def test_take_screenshot_directory_creation_fails(self, screenshot_manager):
        with (
            patch.object(screenshot_manager, "_check_wkhtmltoimage_availability", return_value=True),
            patch.object(screenshot_manager, "ensure_screenshot_directory", return_value=False),
        ):
            assert await screenshot_manager.take_screenshot("https://example.com", "out.png") is None

    def test_validate_screenshot_content_rejects_corrupted_and_small(self, screenshot_manager):
        os.makedirs(Config.SCREENSHOT_DIR, exist_ok=True)
        corrupted = os.path.join(Config.SCREENSHOT_DIR, "corrupted.png")
        with open(corrupted, "wb") as f:
            f.write(b"corrupted data")
        assert screenshot_manager._validate_screenshot_content(corrupted) is False

        valid_png = os.path.join(Config.SCREENSHOT_DIR, "valid.png")
        with open(valid_png, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 60000)
        assert screenshot_manager._validate_screenshot_content(valid_png) is True

    @pytest.mark.asyncio
    async def test_concurrent_directory_creation(self, screenshot_manager):
        results = await asyncio.gather(*(screenshot_manager.ensure_screenshot_directory() for _ in range(5)))
        assert all(results)
