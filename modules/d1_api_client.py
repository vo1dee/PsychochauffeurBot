"""Authenticated client for the Psychochauffeur D1 Worker API.

This module intentionally exposes named application operations rather than SQL.
It allows the Python polling bot to dual-write to D1 without granting it a
Cloudflare account token or a database-wide administrative API.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any

import httpx
import orjson

logger = logging.getLogger(__name__)


class D1ApiError(RuntimeError):
    """Raised when the D1 Worker rejects or cannot process a request."""


class D1ApiClient:
    """Small async client for the typed D1 Worker API."""

    def __init__(self, base_url: str, token: str, timeout: float = 10.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            http2=True,
        )

    @classmethod
    def from_environment(cls) -> D1ApiClient | None:
        """Create a client only when the D1 Worker has been configured."""
        base_url = os.getenv("D1_API_URL")
        token = os.getenv("D1_API_TOKEN")
        if not base_url and not token:
            return None
        if not base_url or not token:
            raise D1ApiError("D1_API_URL and D1_API_TOKEN must be configured together")
        return cls(base_url, token, float(os.getenv("D1_API_TIMEOUT_SECONDS", "10")))

    async def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._client.aclose()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.post(
                path,
                content=orjson.dumps(payload),
                headers={"Content-Type": "application/json"},
            )
            data = orjson.loads(response.content)
        except (httpx.HTTPError, ValueError) as error:
            raise D1ApiError(f"D1 API request failed ({path}): {_describe_error(error)}") from error
        if response.is_error:
            detail = data.get("error", response.text) if isinstance(data, dict) else response.text
            raise D1ApiError(f"D1 API returned {response.status_code}: {detail}")
        if not isinstance(data, dict):
            raise D1ApiError("D1 API returned a non-object response")
        return data

    async def save_chat(self, chat_id: int, chat_type: str, title: str | None) -> None:
        """Upsert chat metadata."""
        await self._post(
            "/v1/data/chat",
            {"chat_id": chat_id, "chat_type": chat_type, "title": title},
        )

    async def save_user(
        self,
        user_id: int,
        first_name: str,
        last_name: str | None,
        username: str | None,
        is_bot: bool,
    ) -> None:
        """Upsert user metadata."""
        await self._post(
            "/v1/data/user",
            {
                "user_id": user_id,
                "first_name": first_name,
                "last_name": last_name,
                "username": username,
                "is_bot": is_bot,
            },
        )

    async def save_message(self, payload: dict[str, Any]) -> None:
        """Store one message payload."""
        await self._post("/v1/data/message", payload)

    async def set_analysis_cache(self, chat_id: int, time_period: str, message_hash: str, result: str) -> None:
        """Upsert an analysis-cache result."""
        await self._post(
            "/v1/data/cache/set",
            {
                "chat_id": chat_id,
                "time_period": time_period,
                "message_content_hash": message_hash,
                "result": result,
            },
        )

    async def get_analysis_cache(self, chat_id: int, time_period: str, message_hash: str) -> dict[str, Any] | None:
        """Read an analysis-cache row."""
        data = await self._post(
            "/v1/data/cache/get",
            {
                "chat_id": chat_id,
                "time_period": time_period,
                "message_content_hash": message_hash,
            },
        )
        row = data.get("row")
        return row if isinstance(row, dict) else None

    async def invalidate_analysis_cache(self, chat_id: int, time_period: str | None) -> None:
        """Delete cache entries for a chat or one period."""
        await self._post("/v1/data/cache/delete", {"chat_id": chat_id, "time_period": time_period})

    async def save_recap_settings(self, row: dict[str, Any]) -> None:
        """Overwrite a chat's recap settings with the current PostgreSQL row."""
        last_sent = row.get("last_sent_date")
        updated_at = row.get("updated_at")
        await self._post(
            "/v1/data/recap/upsert",
            {
                "chat_id": row["chat_id"],
                "enabled": bool(row["enabled"]),
                "send_time": row["send_time"],
                "last_sent_date": last_sent.isoformat() if last_sent is not None else None,
                "last_pinned_message_id": row.get("last_pinned_message_id"),
                "updated_at": serialize_datetime(updated_at) if updated_at is not None else None,
            },
        )

    async def save_privacy_setting(self, row: dict[str, Any]) -> None:
        """Mirror one private mode setting (scope 'user' or 'chat')."""
        updated_at = row.get("updated_at")
        await self._post(
            "/v1/data/privacy/upsert",
            {
                "scope": row["scope"],
                "target_id": row["target_id"],
                "enabled": bool(row["enabled"]),
                "updated_at": serialize_datetime(updated_at) if updated_at is not None else None,
            },
        )

    async def set_user_location(
        self,
        user_id: int,
        city: str,
        chat_id: int = 0,
        updated_at: datetime | None = None,
    ) -> None:
        """Save a /weather city; chat_id 0 is the user's home city.

        An older updated_at never overwrites a newer saved value.
        """
        await self._post(
            "/v1/data/location/set",
            {
                "user_id": user_id,
                "chat_id": chat_id,
                "city": city,
                "updated_at": serialize_datetime(updated_at) if updated_at is not None else None,
            },
        )

    async def get_user_location(self, user_id: int, chat_id: int | None = None) -> str | None:
        """Return the chat override, else the home city, else None."""
        data = await self._post("/v1/data/location/get", {"user_id": user_id, "chat_id": chat_id})
        city = data.get("city")
        return city if isinstance(city, str) else None

    async def create_chess_game(
        self,
        *,
        chat_id: int,
        card_message_id: int,
        app_link: str,
        white_id: int,
        black_id: int,
        white_name: str,
        black_name: str,
        per_move_secs: int | None = None,
        chat_title: str | None = None,
        rated: bool = True,
    ) -> dict[str, Any]:
        """Start a chess game; the worker also edits the card message into the game card.

        per_move_secs None = no time limit.

        Returns {"id", "card_updated", "card_error"}.
        """
        return await self._post(
            "/v1/chess/create",
            {
                "chat_id": chat_id,
                "card_message_id": card_message_id,
                "app_link": app_link,
                "white_id": white_id,
                "black_id": black_id,
                "white_name": white_name,
                "black_name": black_name,
                "per_move_secs": per_move_secs,
                "chat_title": chat_title,
                "rated": rated,
            },
        )

    async def list_chess_games(self, user_id: int, chat_id: int | None = None) -> dict[str, Any]:
        """A player's games: {"active": [...], "finished": [...]}, optionally only in one chat."""
        return await self._post("/v1/chess/games", {"user_id": user_id, "chat_id": chat_id})

    async def chess_stats(self, user_id: int) -> dict[str, Any]:
        """A player's chess profile: rating, record, streak, opponents."""
        return await self._post("/v1/chess/stats", {"user_id": user_id})

    async def chess_top(self, chat_id: int) -> dict[str, Any]:
        """Best-rated players who finished a rated game in this chat: {"players": [...]}."""
        return await self._post("/v1/chess/top", {"chat_id": chat_id})

    async def chess_seek(self, user_id: int, name: str) -> dict[str, Any]:
        """Find a random opponent from any chat: {"status": "matched", "game": {...}} or {"status": "waiting", ...}."""
        return await self._post("/v1/chess/seek", {"user_id": user_id, "name": name})

    async def chess_cancel_seek(self, user_id: int) -> dict[str, Any]:
        """Leave the random-opponent queue: {"cancelled": bool}."""
        return await self._post("/v1/chess/seek/cancel", {"user_id": user_id})

    async def run_chess_clock(self) -> dict[str, Any]:
        """End chess games whose time ran out and send reminders. Returns {"timeouts", "reminders"}."""
        return await self._post("/v1/chess/clock", {})

    async def record_event(self, event_type: str, chat_id: int, user_id: int | None) -> None:
        """Append an event record."""
        await self._post(
            "/v1/data/event",
            {"event_type": event_type, "chat_id": chat_id, "user_id": user_id},
        )


_client: D1ApiClient | None = None
_client_lock = asyncio.Lock()


async def get_d1_api_client(require_dual_write: bool = True) -> D1ApiClient | None:
    """Return the configured shared D1 client.

    By default only when dual-write is enabled; data that lives only in D1
    (e.g. saved locations) passes require_dual_write=False.
    """
    global _client
    if require_dual_write and os.getenv("D1_DUAL_WRITE", "false").lower() not in {"1", "true", "yes"}:
        return None
    if _client is None:
        async with _client_lock:
            if _client is None:
                _client = D1ApiClient.from_environment()
    return _client


async def close_d1_api_client() -> None:
    """Close and clear the shared D1 client."""
    global _client
    if _client is not None:
        await _client.close()
        _client = None


def _describe_error(error: BaseException) -> str:
    """Name the exception type, since httpx timeouts have an empty message."""
    detail = str(error).strip()
    name = type(error).__name__
    return f"{name}: {detail}" if detail else name


def serialize_datetime(value: datetime) -> str:
    """Return a UTC-compatible ISO timestamp accepted by the Worker."""
    return value.isoformat()
