"""
Main entry point for the PsychoChauffeur Telegram bot.
"""

import asyncio
import logging
import sys

from modules.application_bootstrapper import ApplicationBootstrapper
from modules.logger import error_logger
from modules.const import Config

logger = logging.getLogger(__name__)


async def main() -> None:
    """Initialize and run the bot application using ApplicationBootstrapper."""
    if not Config.TELEGRAM_BOT_TOKEN:
        error_logger.critical("TELEGRAM_BOT_TOKEN is not set. The bot cannot start.")
        return

    app_bootstrapper = ApplicationBootstrapper()

    try:
        await app_bootstrapper.start_application()
        logger.info("Bot started successfully. Press Ctrl+C to stop.")
        await app_bootstrapper.wait_for_shutdown()
        logger.info("Shutdown signal received, stopping bot...")
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Bot stopped by user interrupt")
    except Exception as e:
        error_logger.error(f"Bot stopped due to an unhandled exception: {e}", exc_info=True)
        raise
    finally:
        try:
            if app_bootstrapper.is_running:
                logger.info("Performing graceful shutdown...")
                await app_bootstrapper.shutdown_application()
                logger.info("Bot shutdown completed successfully")
        except Exception as shutdown_error:
            logger.error(f"Error during shutdown: {shutdown_error}", exc_info=True)


def run_bot() -> None:
    """Run the bot with standard asyncio event loop lifecycle."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user interrupt")
    except Exception as e:
        error_logger.error(f"Bot stopped due to an unhandled exception: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    run_bot()
