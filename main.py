"""
Main entry point for the PsychoChauffeur Telegram bot.
"""

import asyncio
import logging
import sys
from collections.abc import Callable

from modules.application_bootstrapper import ApplicationBootstrapper
from modules.const import Config
from modules.logger import error_logger, general_logger
from modules.version import build_label

logger = logging.getLogger(__name__)


async def main() -> None:
    """Initialize and run the bot application using ApplicationBootstrapper."""
    if not Config.TELEGRAM_BOT_TOKEN:
        error_logger.critical("TELEGRAM_BOT_TOKEN is not set. The bot cannot start.")
        return

    general_logger.info(f"Starting PsychoChauffeur {build_label()}")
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


def _get_loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    """Return uvloop's event loop factory on POSIX when available, else None."""
    if sys.platform == "win32":
        return None
    try:
        import uvloop
    except ImportError:
        return None
    return uvloop.new_event_loop


def run_bot() -> None:
    """Run the bot with uvloop on POSIX when available, else standard asyncio."""
    try:
        loop_factory = _get_loop_factory()
        if loop_factory is not None:
            with asyncio.Runner(loop_factory=loop_factory) as runner:
                runner.run(main())
        else:
            asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user interrupt")
    except Exception as e:
        error_logger.error(f"Bot stopped due to an unhandled exception: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    run_bot()
