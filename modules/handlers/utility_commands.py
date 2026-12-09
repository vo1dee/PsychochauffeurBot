"""
Utility command handlers.

Contains handlers for utility commands like cat, screenshot, count, etc.
"""

import logging

from telegram import Update
from telegram.ext import ContextTypes

from modules.count_command import count_command as _count
from modules.count_command import missing_command as _missing
from modules.nasa_command import nasa_command as _nasa
from modules.report_command import report_command as _report
from modules.stats_command import stats_command as _stats

# Import existing utility functions
from modules.utils import cat_command as _cat
from modules.utils import screenshot_command as _screenshot

logger = logging.getLogger(__name__)


async def cat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /cat command for random cat photos."""
    await _cat(update, context)


async def screenshot_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /flares command for solar flares screenshot."""
    await _screenshot(update, context)


async def count_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /count command for message counting."""
    await _count(update, context)


async def missing_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /missing command for missing features."""
    await _missing(update, context)


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /report command for usage analytics."""
    await _report(update, context)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /stats command for chat statistics."""
    await _stats(update, context)


async def nasa_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /nasa command for NASA Astronomy Picture of the Day."""
    await _nasa(update, context)
