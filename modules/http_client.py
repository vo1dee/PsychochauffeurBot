"""Shared HTTP/2 AsyncClient pool for the bot runtime."""

from __future__ import annotations

import asyncio

import httpx

_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return a shared HTTP/2-capable httpx.AsyncClient bound to the current loop."""
    global _client, _client_loop

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _client is None or _client.is_closed or (current_loop is not None and _client_loop is not current_loop):
        _client = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15, keepalive_expiry=30.0),
            follow_redirects=True,
        )
        _client_loop = current_loop

    return _client


async def close_http_client() -> None:
    """Close and reset the shared AsyncClient cleanly on shutdown."""
    global _client, _client_loop

    client = _client
    _client = None
    _client_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()
