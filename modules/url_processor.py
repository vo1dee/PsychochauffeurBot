"""
URL processing module for handling URL extraction, AliExpress detection, and domain rewriting.
"""

import re
from typing import Any
from urllib.parse import urlparse, urlunparse

from modules.const import LinkModification, Stickers
from modules.logger import error_logger, general_logger

_URL_PATTERN = re.compile(r"https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+(?::\d+)?(?:/[^\s]*)?")

# Any subdomain counts: www., m., a., and language versions such as ja., de., es.
ALIEXPRESS_DOMAINS = ("aliexpress.com", "aliexpress.ru", "aliexpress.us")


def extract_urls(text: str) -> list[str]:
    """Extract URLs from text."""
    return _URL_PATTERN.findall(text)


def is_aliexpress_url(url: str) -> bool:
    """Return True if the URL points to AliExpress (any subdomain)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in ALIEXPRESS_DOMAINS)


def contains_aliexpress_url(text: str | None) -> bool:
    """Return True if the text contains at least one AliExpress link."""
    if not text:
        return False
    return any(is_aliexpress_url(url) for url in extract_urls(text))


async def send_aliexpress_sticker_if_needed(message: Any, text: str | None) -> bool:
    """Reply to the message with the AliExpress sticker if the text has an AliExpress link.

    Returns True if the sticker was sent.
    """
    if message is None or not contains_aliexpress_url(text):
        return False
    try:
        await message.reply_sticker(sticker=Stickers.ALIEXPRESS)
        return True
    except Exception as e:
        error_logger.error(f"Failed to send AliExpress sticker: {e}")
        return False


def modify_url(url: str) -> str | None:
    """Modify URL domain for better Telegram previews if configured."""
    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        general_logger.info(f"Processing URL: {url}, domain: {domain}")

        # Special case for x.com/twitter.com (incl. www./mobile.): strip tracking query params
        # that break fixupx language suffixes and normalize to fixupx.com.
        if domain in (
            "x.com",
            "www.x.com",
            "mobile.x.com",
            "twitter.com",
            "www.twitter.com",
            "mobile.twitter.com",
        ):
            modified = urlunparse((parsed.scheme, "fixupx.com", parsed.path, "", "", ""))
            general_logger.info(f"Modified x.com/twitter.com URL: {modified}")
            return modified

        for original_domain, modified_domain in LinkModification.DOMAINS.items():
            if domain == original_domain or domain.endswith("." + original_domain):
                modified_url = url.replace(domain, modified_domain)
                if original_domain == "aliexpress.com":
                    modified_url = f"{modified_url} #aliexpress"
                general_logger.info(f"Modified URL: {modified_url}")
                return modified_url

        general_logger.info(f"No modification needed for URL: {url}")
        return None

    except Exception as e:
        error_logger.error(f"URL modification failed: {str(e)}", exc_info=True)
        return None
