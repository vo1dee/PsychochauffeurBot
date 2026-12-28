import asyncio
import functools
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg
import orjson
from dotenv import load_dotenv
from telegram import Chat, Message, User

from modules.d1_api_client import close_d1_api_client, get_d1_api_client, serialize_datetime

load_dotenv()

logger = logging.getLogger(__name__)

DATABASE_RETRY_ATTEMPTS = 3
DEFAULT_CACHE_TTL = 300
DEFAULT_CACHE_MAXSIZE = 1024


class _BoundedTTLCache:
    """Bounded LRU cache with per-entry TTL so cached DB metadata cannot leak RAM."""

    def __init__(self, default_ttl: int = DEFAULT_CACHE_TTL, maxsize: int = DEFAULT_CACHE_MAXSIZE) -> None:
        self.default_ttl = default_ttl
        self._maxsize = max(1, maxsize)
        self._cache: OrderedDict[str, tuple[Any, float | None]] = OrderedDict()

    def get(self, key: str) -> Any:
        entry = self._cache.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.monotonic() > expires_at:
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return value

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        effective_ttl = self.default_ttl if ttl is None else ttl
        expires_at = time.monotonic() + effective_ttl if effective_ttl > 0 else None
        self._cache[key] = (value, expires_at)
        self._cache.move_to_end(key)
        while len(self._cache) > self._maxsize:
            self._cache.popitem(last=False)

    def delete(self, key: str) -> bool:
        return self._cache.pop(key, None) is not None

    def clear(self) -> None:
        self._cache.clear()

    def cleanup_expired(self) -> int:
        now = time.monotonic()
        expired = [k for k, (_, exp) in self._cache.items() if exp is not None and now > exp]
        for k in expired:
            del self._cache[k]
        return len(expired)


def database_operation(
    operation_name: str,
    raise_exception: bool = False,
    retry_count: int = 2,
    fallback_value: Any = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Retry transient DB failures and log errors cleanly."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            for attempt in range(retry_count + 1):
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    is_transient = isinstance(e, (ConnectionError, TimeoutError, asyncio.TimeoutError))
                    if is_transient and attempt < retry_count:
                        logger.warning(
                            "Database %s failed (attempt %d/%d), retrying: %s",
                            operation_name,
                            attempt + 1,
                            retry_count + 1,
                            e,
                        )
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    logger.error(
                        "Database %s failed in %s (attempt %d): %s",
                        operation_name,
                        getattr(func, "__name__", repr(func)),
                        attempt + 1,
                        e,
                        exc_info=True,
                    )
                    if raise_exception:
                        raise
                    return fallback_value
            return fallback_value

        return wrapper

    return decorator


class _D1MirrorState:
    """Circuit breaker for the D1 dual-write so one outage does not spam errors.

    * Quota errors ("exceeded ... daily ... limit") pause mirroring until the
      next midnight UTC, when Cloudflare resets the free-tier counters.
    * Transient failures (network errors, 5xx) are retried once; repeated
      failures pause mirroring for a few minutes and are reported once.
    """

    FAILURE_THRESHOLD = 5
    FAILURE_PAUSE = timedelta(minutes=5)

    def __init__(self) -> None:
        self.paused_until: datetime | None = None
        self.pause_reason: str = ""
        self.consecutive_failures = 0
        self.skipped = 0

    def is_paused(self) -> bool:
        if self.paused_until is None:
            return False
        if datetime.now(UTC) >= self.paused_until:
            logger.info(
                "D1 dual-write resuming after pause (%s); %d writes were skipped",
                self.pause_reason,
                self.skipped,
            )
            self.paused_until = None
            self.skipped = 0
            self.consecutive_failures = 0
            return False
        self.skipped += 1
        return True

    def pause(self, until: datetime, reason: str) -> None:
        self.paused_until = until
        self.pause_reason = reason
        self.skipped = 0


_d1_state = _D1MirrorState()
_D1_MAX_INFLIGHT = 32
_d1_mirror_tasks: set[asyncio.Task[None]] = set()


def _schedule_d1_mirror(operation: str, action: Callable[[], Awaitable[None]]) -> asyncio.Task[None] | None:
    """Dispatch a best-effort D1 mirror onto a bounded background task so hot writes never block.

    If D1_DUAL_WRITE_REQUIRED is enabled, callers should await `_mirror_d1` directly instead.
    """
    if len(_d1_mirror_tasks) >= _D1_MAX_INFLIGHT:
        logger.warning("D1 dual-write backlog full (%d in-flight); dropping %s mirror", _D1_MAX_INFLIGHT, operation)
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(_mirror_d1(operation, action))
    _d1_mirror_tasks.add(task)
    task.add_done_callback(_d1_mirror_tasks.discard)
    return task


async def _dispatch_d1_mirror(operation: str, action: Callable[[], Awaitable[None]]) -> None:
    """Await D1 mirror when required, else dispatch it onto a bounded background task."""
    required = os.getenv("D1_DUAL_WRITE_REQUIRED", "false").lower() in {"1", "true", "yes"}
    if required:
        await _mirror_d1(operation, action)
    else:
        _schedule_d1_mirror(operation, action)


async def flush_d1_mirrors(timeout: float = 5.0) -> None:
    """Wait for any in-flight background D1 mirror tasks to finish before closing the client."""
    if not _d1_mirror_tasks:
        return
    pending = list(_d1_mirror_tasks)
    try:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
    except TimeoutError:
        logger.warning("Timed out waiting for %d D1 mirror tasks during shutdown", len(pending))


def _is_d1_quota_error(error: Exception) -> bool:
    text = str(error).lower()
    return "exceeded" in text and "limit" in text


def _is_d1_transient_error(error: Exception) -> bool:
    text = str(error)
    return (
        isinstance(error.__cause__, Exception)
        or "request failed" in text
        or any(f"returned {code}" in text for code in (500, 502, 503, 504, 520, 522, 524))
    )


async def _mirror_d1(operation: str, action: Callable[[], Awaitable[None]]) -> None:
    """Mirror a successful PostgreSQL write to D1 during the migration window.

    PostgreSQL stays the source of truth, so D1 failures never fail the caller
    unless D1_DUAL_WRITE_REQUIRED is set.
    """
    if not await get_d1_api_client():
        return
    required = os.getenv("D1_DUAL_WRITE_REQUIRED", "false").lower() in {"1", "true", "yes"}
    if _d1_state.is_paused() and not required:
        return

    for attempt in range(2):
        try:
            await action()
            _d1_state.consecutive_failures = 0
            return
        except Exception as error:
            if _is_d1_quota_error(error):
                now = datetime.now(UTC)
                reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                _d1_state.pause(reset, "D1 quota exhausted")
                logger.error(
                    "D1 quota exhausted (%s); pausing dual-write until %s UTC. Postgres writes continue. %s",
                    operation,
                    reset.strftime("%Y-%m-%d %H:%M"),
                    error,
                )
                if required:
                    raise
                return
            if attempt == 0 and _is_d1_transient_error(error):
                await asyncio.sleep(0.5)
                continue
            _d1_state.consecutive_failures += 1
            if _d1_state.consecutive_failures >= _D1MirrorState.FAILURE_THRESHOLD:
                until = datetime.now(UTC) + _D1MirrorState.FAILURE_PAUSE
                _d1_state.pause(until, f"{_d1_state.consecutive_failures} consecutive failures")
                logger.error(
                    "D1 dual-write failing repeatedly (last: %s: %s); pausing for %d minutes",
                    operation,
                    error,
                    int(_D1MirrorState.FAILURE_PAUSE.total_seconds() // 60),
                    exc_info=not _is_d1_transient_error(error),
                )
            else:
                logger.warning("D1 dual-write failed for %s: %s", operation, error)
            if required:
                raise
            return


# Database connection parameters
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "telegram_bot")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")  # This should be set in production

# Log the database connection details (without password)
logger.info(f"Connecting to database: postgresql://{DB_USER}@{DB_HOST}:{DB_PORT}/{DB_NAME}")

# Check for required environment variables
if not DB_PASSWORD and not os.getenv("DATABASE_URL"):
    logger.warning("DB_PASSWORD environment variable is not set. This may cause connection issues.")

# Connection pool configuration (sized for 1 GB VM defaults)
POOL_MIN_SIZE: int = int(os.getenv("DB_POOL_MIN_SIZE", "2"))
POOL_MAX_SIZE: int = int(os.getenv("DB_POOL_MAX_SIZE", "8"))
CONNECTION_TIMEOUT: int = int(os.getenv("DB_CONNECTION_TIMEOUT", "30"))
QUERY_TIMEOUT: int = int(os.getenv("DB_QUERY_TIMEOUT", "30"))

# SQL for creating tables
CREATE_TABLES_SQL = """
-- Create extensions (required for text search and composite GIN indexes)
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS btree_gin;

-- Create chats table
CREATE TABLE IF NOT EXISTS chats (
    chat_id BIGINT PRIMARY KEY,
    chat_type VARCHAR(50) NOT NULL,
    title TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Create users table
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    first_name TEXT NOT NULL,
    last_name TEXT,
    username TEXT,
    is_bot BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Create messages table
CREATE TABLE IF NOT EXISTS messages (
    internal_message_id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL REFERENCES chats(chat_id),
    user_id BIGINT REFERENCES users(user_id),
    timestamp TIMESTAMP WITH TIME ZONE NOT NULL,
    text TEXT,
    is_command BOOLEAN DEFAULT FALSE,
    command_name VARCHAR(255),
    is_gpt_reply BOOLEAN DEFAULT FALSE,
    replied_to_message_id BIGINT,
    gpt_context_message_ids JSONB,
    raw_telegram_message JSONB,
    UNIQUE(chat_id, message_id)
);

-- Create analysis_cache table
CREATE TABLE IF NOT EXISTS analysis_cache (
    chat_id BIGINT NOT NULL,
    time_period TEXT NOT NULL,
    message_content_hash TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (chat_id, time_period, message_content_hash)
);

-- Create chat_recap_settings table (per-chat daily recap toggle/schedule)
CREATE TABLE IF NOT EXISTS chat_recap_settings (
    chat_id BIGINT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    send_time VARCHAR(5) NOT NULL DEFAULT '09:30',
    last_sent_date DATE,
    last_pinned_message_id BIGINT,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
-- Safe to re-run against a table created before this column existed.
ALTER TABLE chat_recap_settings ADD COLUMN IF NOT EXISTS last_pinned_message_id BIGINT;

-- Private mode (/private): scope 'user' = a user in every chat, 'chat' = everybody in a chat
CREATE TABLE IF NOT EXISTS privacy_settings (
    scope VARCHAR(10) NOT NULL CHECK (scope IN ('user', 'chat')),
    target_id BIGINT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (scope, target_id)
);

-- Create indexes
CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id);
CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages(user_id);
CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_is_command ON messages(is_command);
CREATE INDEX IF NOT EXISTS idx_messages_is_gpt_reply ON messages(is_gpt_reply);

-- Composite trigram GIN index for fast chat-scoped /count regex searches
CREATE INDEX IF NOT EXISTS idx_messages_chat_text_trgm
    ON messages USING GIN(chat_id, text gin_trgm_ops)
    WHERE text IS NOT NULL;
DROP INDEX IF EXISTS idx_messages_text_gin;
DROP INDEX IF EXISTS idx_messages_text_search;

-- Composite indexes for chat timeline, per-user stats, and text queries
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_user_ts ON messages(chat_id, user_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_text ON messages(chat_id) WHERE text IS NOT NULL;

-- Bot events tracking (url_modification, video_download)
CREATE TABLE IF NOT EXISTS bot_events (
    id BIGSERIAL PRIMARY KEY,
    event_type VARCHAR(50) NOT NULL,
    chat_id BIGINT NOT NULL,
    user_id BIGINT,
    timestamp TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_bot_events_type_chat_ts ON bot_events(event_type, chat_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_bot_events_user_chat ON bot_events(user_id, chat_id);

-- Current reactions of each user (or anonymous chat) on each message; 0 once all are removed.
-- Recap highlights only, not mirrored to D1.
CREATE TABLE IF NOT EXISTS message_reactions (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    reaction_count SMALLINT NOT NULL,
    emojis TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (chat_id, message_id, user_id)
);

-- Pictures posted in groups. description is filled in only for the few the recap looks at.
-- Recap only, not mirrored to D1.
CREATE TABLE IF NOT EXISTS message_images (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    file_id TEXT NOT NULL,
    file_unique_id TEXT NOT NULL,
    caption TEXT,
    sent_at TIMESTAMP WITH TIME ZONE NOT NULL,
    description TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_message_images_described
    ON message_images(file_unique_id) WHERE description IS NOT NULL;

-- Topics the bot follows for a chat (modules/follow.py). known_facts is what the chat has already
-- been told, so that a check reports only what is new. Not mirrored to D1.
CREATE TABLE IF NOT EXISTS follows (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    thread_id BIGINT,
    kind VARCHAR(10) NOT NULL CHECK (kind IN ('news', 'event')),
    topic TEXT NOT NULL,
    query TEXT NOT NULL,
    known_facts TEXT NOT NULL DEFAULT '',
    duration_minutes INTEGER NOT NULL,
    fixed_term BOOLEAN NOT NULL DEFAULT FALSE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    failures SMALLINT NOT NULL DEFAULT 0,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    next_check_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_update_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_follows_due ON follows(next_check_at) WHERE active;
"""


class DatabaseConnectionManager:
    """Enhanced database connection manager with optimized pooling."""

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None
        self._pool_lock: asyncio.Lock = asyncio.Lock()
        self._cache_manager: _BoundedTTLCache = _BoundedTTLCache(
            default_ttl=DEFAULT_CACHE_TTL, maxsize=DEFAULT_CACHE_MAXSIZE
        )
        self._connection_stats: dict[str, int] = {
            "total_connections": 0,
            "active_connections": 0,
            "failed_connections": 0,
            "queries_executed": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "connection_retries": 0,
            "health_checks": 0,
            "health_check_failures": 0,
        }
        self._last_health_check: datetime | None = None
        self._last_health_check_mono: float | None = None
        self._health_check_result: bool = False

    async def get_pool(self) -> asyncpg.Pool:
        """Get database connection pool with enhanced configuration and retry logic."""
        if self._pool is None:
            async with self._pool_lock:
                if self._pool is None:
                    await self._create_pool_with_retry()
        if self._pool is None:
            raise RuntimeError("Database pool could not be initialized")
        return self._pool

    async def _create_pool_with_retry(self) -> None:
        """Create database pool with retry logic and exponential backoff."""
        server_settings = {
            "application_name": "PsychochauffeurBot",
            "search_path": "public",
        }
        last_error: Exception | None = None

        for attempt in range(DATABASE_RETRY_ATTEMPTS + 1):
            try:
                logger.info(f"Attempting to create database pool (host={DB_HOST}, port={DB_PORT}, db={DB_NAME})")

                self._pool = await asyncpg.create_pool(
                    host=DB_HOST,
                    port=int(DB_PORT),
                    database=DB_NAME,
                    user=DB_USER,
                    password=DB_PASSWORD,
                    min_size=POOL_MIN_SIZE,
                    max_size=POOL_MAX_SIZE,
                    max_inactive_connection_lifetime=300.0,
                    command_timeout=QUERY_TIMEOUT,
                    server_settings=server_settings,
                    init=self._init_connection,
                )

                self._connection_stats["total_connections"] += 1
                logger.info(f"Database pool created successfully with {POOL_MIN_SIZE}-{POOL_MAX_SIZE} connections")

                # Perform initial health check
                await self._perform_health_check()
                return

            except Exception as e:
                last_error = e
                self._connection_stats["failed_connections"] += 1
                logger.error(f"Failed to create database pool: {e}")
                logger.error(
                    f"Connection details - Host: {DB_HOST}, Port: {DB_PORT}, Database: {DB_NAME}, User: {DB_USER}"
                )
                if attempt < DATABASE_RETRY_ATTEMPTS:
                    delay = min(1.0 * (2.0**attempt), 60.0)
                    logger.warning(f"Attempt {attempt + 1} failed, retrying in {delay}s: {e}")
                    await asyncio.sleep(delay)

        logger.critical(f"Failed to create database pool after {DATABASE_RETRY_ATTEMPTS} attempts: {last_error}")
        assert last_error is not None
        raise last_error

    async def _init_connection(self, conn: asyncpg.Connection) -> None:
        """Initialize connection with optimizations."""
        # Set connection-level optimizations
        await conn.execute("SET synchronous_commit = off")  # Faster writes for non-critical data

    @asynccontextmanager
    async def get_connection(self) -> Any:
        """Context manager for database connections with slow-query logging and error handling."""
        start_time = time.monotonic()
        connection_acquired = False

        try:
            pool = await self.get_pool()

            async with pool.acquire() as conn:
                connection_acquired = True
                self._connection_stats["active_connections"] += 1
                logger.debug("Database connection acquired (active: %d)", self._connection_stats["active_connections"])
                yield conn

        except asyncpg.PostgresError as e:
            self._connection_stats["failed_connections"] += 1
            logger.error(f"PostgreSQL error in connection context: {e}")
            logger.error(
                f"Error code: {getattr(e, 'sqlstate', 'unknown')}, Severity: {getattr(e, 'severity', 'unknown')}"
            )
            raise
        except TimeoutError as e:
            self._connection_stats["failed_connections"] += 1
            logger.error(f"Database connection timeout: {e}")
            raise
        except Exception as e:
            self._connection_stats["failed_connections"] += 1
            logger.error(f"Unexpected error in database connection context: {e}")
            raise
        finally:
            if connection_acquired:
                self._connection_stats["active_connections"] -= 1
                logger.debug("Database connection released (active: %d)", self._connection_stats["active_connections"])

            duration = time.monotonic() - start_time
            if duration > 1.0:
                logger.warning("Slow database connection: %.3fs", duration)

    def get_stats(self) -> dict[str, Any]:
        """Get connection statistics."""
        return {
            **self._connection_stats,
            "pool_size": self._pool.get_size() if self._pool else 0,
            "pool_free_size": self._pool.get_idle_size() if self._pool else 0,
            "cache_size": len(self._cache_manager._cache),
        }

    async def _perform_health_check(self) -> bool:
        """Perform database health check."""
        if not self._pool:
            return False

        try:
            async with self._pool.acquire() as conn:
                # Simple query to test connection
                await conn.fetchval("SELECT 1")
                self._health_check_result = True
                self._last_health_check = datetime.now(UTC)
                self._last_health_check_mono = time.monotonic()
                self._connection_stats["health_checks"] += 1
                logger.debug("Database health check passed")
                return True
        except Exception as e:
            self._health_check_result = False
            self._connection_stats["health_check_failures"] += 1
            logger.warning(f"Database health check failed: {e}")
            return False

    async def health_check(self) -> bool:
        """Check database connectivity with caching."""
        # Return cached result if recent (within 30 seconds)
        if self._last_health_check_mono is not None and (time.monotonic() - self._last_health_check_mono) < 30.0:
            return self._health_check_result

        return await self._perform_health_check()

    async def get_pool_with_retry(self, max_retries: int = 3) -> asyncpg.Pool:
        """Get database pool with retry logic for connection failures."""
        last_error: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                pool = await self.get_pool()

                # Verify pool health (cached for 30s)
                if not await self.health_check():
                    self._connection_stats["connection_retries"] += 1
                    logger.warning("Database pool health check failed, attempting recovery")

                    if self._pool:
                        try:
                            await self._pool.close()
                        except Exception as e:
                            logger.warning(f"Error closing unhealthy pool: {e}")
                        finally:
                            self._pool = None

                    await self._create_pool_with_retry()
                    pool = self._pool
                    if not pool:
                        raise RuntimeError("Failed to recreate database pool")

                return pool
            except Exception as e:
                last_error = e
                if attempt < max_retries:
                    delay = min(1.0 * (2.0**attempt), 10.0)
                    logger.warning(f"Pool acquisition attempt {attempt + 1} failed, retrying in {delay}s: {e}")
                    await asyncio.sleep(delay)

        logger.error(f"Failed to get healthy database pool after {max_retries} retries: {last_error}")
        assert last_error is not None
        raise last_error

    def get_detailed_stats(self) -> dict[str, Any]:
        """Get detailed connection statistics and diagnostics."""
        pool_stats = {}
        if self._pool:
            pool_stats = {
                "pool_size": self._pool.get_size(),
                "pool_free_size": self._pool.get_idle_size(),
                "pool_max_size": POOL_MAX_SIZE,
                "pool_min_size": POOL_MIN_SIZE,
            }

        return {
            **self._connection_stats,
            **pool_stats,
            "cache_size": len(self._cache_manager._cache),
            "last_health_check": self._last_health_check.isoformat() if self._last_health_check else None,
            "health_check_result": self._health_check_result,
            "connection_config": {
                "host": DB_HOST,
                "port": DB_PORT,
                "database": DB_NAME,
                "user": DB_USER,
                "connection_timeout": CONNECTION_TIMEOUT,
                "query_timeout": QUERY_TIMEOUT,
            },
        }

    async def close(self) -> None:
        """Close the database connection pool."""
        if self._pool:
            try:
                await self._pool.close()
                logger.info("Database pool closed successfully")
            except Exception as e:
                logger.error(f"Error closing database pool: {e}")
            finally:
                self._pool = None
                self._health_check_result = False
                self._last_health_check = None
                self._last_health_check_mono = None


class Database:
    """Enhanced database class with optimizations and caching."""

    _connection_manager: DatabaseConnectionManager | None = None
    _privacy_table_ensured: bool = False
    _reactions_table_ensured: bool = False
    _images_table_ensured: bool = False
    _follows_table_ensured: bool = False

    @classmethod
    def get_connection_manager(cls) -> DatabaseConnectionManager:
        """Get the database connection manager singleton."""
        if cls._connection_manager is None:
            cls._connection_manager = DatabaseConnectionManager()
        return cls._connection_manager

    @classmethod
    async def get_pool(cls) -> asyncpg.Pool:
        """Get database connection pool."""
        manager = cls.get_connection_manager()
        return await manager.get_pool()

    @classmethod
    async def health_check(cls) -> bool:
        """Check database connectivity."""
        try:
            manager = cls.get_connection_manager()
            return await manager.health_check()
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False

    @classmethod
    async def get_pool_with_retry(cls, max_retries: int = 3) -> asyncpg.Pool:
        """Get database pool with retry logic for connection failures."""
        manager = cls.get_connection_manager()
        return await manager.get_pool_with_retry(max_retries)

    @classmethod
    @database_operation("initialize_database")
    async def initialize(cls) -> None:
        """Initialize the database by creating tables if they don't exist."""
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await conn.execute(CREATE_TABLES_SQL)
            cls._privacy_table_ensured = True
            cls._reactions_table_ensured = True
            cls._images_table_ensured = True
            cls._follows_table_ensured = True
            logger.info("Database tables initialized successfully")

    @classmethod
    @database_operation("save_chat_info", raise_exception=True)
    async def save_chat_info(cls, chat: Chat) -> None:
        """Save or update chat information with caching."""
        manager = cls.get_connection_manager()
        cache_key = f"chat:{chat.id}"

        # Check cache first
        cached_chat = manager._cache_manager.get(cache_key)
        # Unchanged chats were already written to Postgres (and mirrored to D1) within
        # the cache TTL; re-upserting on every message wasted D1 row reads/writes.
        if cached_chat and cached_chat.get("title") == chat.title:
            manager._connection_stats["cache_hits"] += 1
            return

        manager._connection_stats["cache_misses"] += 1
        async with manager.get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO chats (chat_id, chat_type, title)
                VALUES ($1, $2, $3)
                ON CONFLICT (chat_id) DO UPDATE
                SET chat_type = $2, title = $3
            """,
                chat.id,
                chat.type,
                chat.title,
            )

            # Cache the chat info
            manager._cache_manager.set(
                cache_key, {"id": chat.id, "type": chat.type, "title": chat.title}, ttl=3600
            )  # Cache for 1 hour

            manager._connection_stats["queries_executed"] += 1
        d1_client = await get_d1_api_client()
        if d1_client:
            await _dispatch_d1_mirror("save_chat_info", lambda: d1_client.save_chat(chat.id, chat.type, chat.title))

    @classmethod
    @database_operation("save_user_info")
    async def save_user_info(cls, user: User) -> None:
        """Save or update user information with caching."""
        manager = cls.get_connection_manager()
        cache_key = f"user:{user.id}"

        # Check cache first
        cached_user = manager._cache_manager.get(cache_key)
        if (
            cached_user
            and cached_user.get("username") == user.username
            and cached_user.get("first_name") == user.first_name
        ):
            manager._connection_stats["cache_hits"] += 1
            return

        manager._connection_stats["cache_misses"] += 1
        async with manager.get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO users (user_id, first_name, last_name, username, is_bot)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (user_id) DO UPDATE
                SET first_name = $2, last_name = $3, username = $4, is_bot = $5
            """,
                user.id,
                user.first_name,
                user.last_name,
                user.username,
                user.is_bot,
            )

            # Cache the user info
            manager._cache_manager.set(
                cache_key,
                {
                    "id": user.id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "username": user.username,
                    "is_bot": user.is_bot,
                },
                ttl=3600,
            )  # Cache for 1 hour

            manager._connection_stats["queries_executed"] += 1
        d1_client = await get_d1_api_client()
        if d1_client:
            await _dispatch_d1_mirror(
                "save_user_info",
                lambda: d1_client.save_user(user.id, user.first_name, user.last_name, user.username, user.is_bot),
            )

    @classmethod
    @database_operation("save_message")
    async def save_message(
        cls, message: Message, is_gpt_reply: bool = False, gpt_context_message_ids: list[int] | None = None
    ) -> None:
        """Save a message and its associated chat and user information with optimizations."""
        manager = cls.get_connection_manager()

        try:
            # First save chat and user info (these methods now have caching)
            await cls.save_chat_info(message.chat)
            if message.from_user:
                await cls.save_user_info(message.from_user)

            # Extract command information
            is_command: bool = bool(message.text and message.text.startswith("/"))
            command_name: str | None = (
                message.text.split()[0][1:] if (message.text and message.text.startswith("/")) else None
            )

            # Get reply information
            replied_to_message_id: int | None = (
                message.reply_to_message.message_id if (message.reply_to_message is not None) else None
            )

            # Serialize JSON payloads once via orjson (reused for Postgres and D1 mirror)
            raw_message: dict[str, Any] = message.to_dict()
            gpt_context_json: str | None = (
                orjson.dumps(gpt_context_message_ids).decode() if gpt_context_message_ids else None
            )
            raw_message_json: str = orjson.dumps(raw_message).decode()

            async with manager.get_connection() as conn:
                await conn.execute(
                    """
                    INSERT INTO messages (
                        message_id, chat_id, user_id, timestamp, text,
                        is_command, command_name, is_gpt_reply,
                        replied_to_message_id, gpt_context_message_ids,
                        raw_telegram_message
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    ON CONFLICT (chat_id, message_id) DO NOTHING
                """,
                    message.message_id,
                    message.chat.id,
                    message.from_user.id if message.from_user else None,
                    message.date,
                    message.text,
                    is_command,
                    command_name,
                    is_gpt_reply,
                    replied_to_message_id,
                    gpt_context_json,
                    raw_message_json,
                )
                manager._connection_stats["queries_executed"] += 1
                logger.debug(f"Message saved successfully: chat_id={message.chat.id}, message_id={message.message_id}")
            d1_client = await get_d1_api_client()
            if d1_client:
                d1_payload = {
                    "message_id": message.message_id,
                    "chat_id": message.chat.id,
                    "user_id": message.from_user.id if message.from_user else None,
                    "timestamp": serialize_datetime(message.date),
                    "text": message.text,
                    "is_command": is_command,
                    "command_name": command_name,
                    "is_gpt_reply": is_gpt_reply,
                    "replied_to_message_id": replied_to_message_id,
                    "gpt_context_message_ids": gpt_context_json,
                    "raw_telegram_message": raw_message_json,
                }
                await _dispatch_d1_mirror("save_message", lambda: d1_client.save_message(d1_payload))

        except Exception as e:
            logger.error(
                f"Failed to save message: chat_id={message.chat.id}, message_id={message.message_id}, error={e}"
            )
            raise

    @classmethod
    @database_operation("get_analysis_cache")
    async def get_analysis_cache(
        cls, chat_id: int, time_period: str, message_content_hash: str, ttl_seconds: int
    ) -> str | None:
        """Fetch cached analysis result if not expired with enhanced caching."""
        manager = cls.get_connection_manager()

        # Check in-memory cache first
        cache_key = f"analysis:{chat_id}:{time_period}:{message_content_hash}"
        cached_result = manager._cache_manager.get(cache_key)
        if cached_result is not None:
            manager._connection_stats["cache_hits"] += 1
            return str(cached_result)

        manager._connection_stats["cache_misses"] += 1
        async with manager.get_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT result, created_at FROM analysis_cache
                WHERE chat_id = $1 AND time_period = $2 AND message_content_hash = $3
                """,
                chat_id,
                time_period,
                message_content_hash,
            )
            if row:
                now = datetime.now(UTC)
                if (now - row["created_at"]).total_seconds() < ttl_seconds:
                    remaining_ttl = ttl_seconds - int((now - row["created_at"]).total_seconds())
                    manager._cache_manager.set(cache_key, row["result"], ttl=remaining_ttl)
                    manager._connection_stats["queries_executed"] += 1
                    return str(row["result"])
        return None

    @classmethod
    @database_operation("set_analysis_cache")
    async def set_analysis_cache(cls, chat_id: int, time_period: str, message_content_hash: str, result: str) -> None:
        """Store analysis result in cache with dual-layer caching."""
        manager = cls.get_connection_manager()

        async with manager.get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO analysis_cache (chat_id, time_period, message_content_hash, result, created_at)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (chat_id, time_period, message_content_hash)
                DO UPDATE SET result = EXCLUDED.result, created_at = EXCLUDED.created_at
                """,
                chat_id,
                time_period,
                message_content_hash,
                result,
            )

            # Also cache in memory
            cache_key = f"analysis:{chat_id}:{time_period}:{message_content_hash}"
            manager._cache_manager.set(cache_key, result, ttl=DEFAULT_CACHE_TTL)
            manager._connection_stats["queries_executed"] += 1

        d1_client = await get_d1_api_client()
        if d1_client:
            await _mirror_d1(
                "set_analysis_cache",
                lambda: d1_client.set_analysis_cache(chat_id, time_period, message_content_hash, result),
            )

    @classmethod
    @database_operation("record_bot_event")
    async def record_bot_event(cls, event_type: str, chat_id: int, user_id: int | None = None) -> None:
        """Record an event and mirror it to D1 during the migration window."""
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await conn.execute(
                "INSERT INTO bot_events (event_type, chat_id, user_id) VALUES ($1, $2, $3)",
                event_type,
                chat_id,
                user_id,
            )
            manager._connection_stats["queries_executed"] += 1

        d1_client = await get_d1_api_client()
        if d1_client:
            await _mirror_d1("record_bot_event", lambda: d1_client.record_event(event_type, chat_id, user_id))

    REACTIONS_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS message_reactions (
            chat_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            reaction_count SMALLINT NOT NULL,
            emojis TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
            PRIMARY KEY (chat_id, message_id, user_id)
        )
    """

    @classmethod
    async def ensure_reactions_table(cls, conn: asyncpg.Connection) -> None:
        """Create message_reactions once per process if initialize() hasn't run."""
        if not cls._reactions_table_ensured:
            await conn.execute(cls.REACTIONS_TABLE_SQL)
            cls._reactions_table_ensured = True

    @classmethod
    @database_operation("save_message_reactions")
    async def save_message_reactions(
        cls, chat_id: int, message_id: int, user_id: int, reaction_count: int, emojis: str, updated_at: datetime
    ) -> None:
        """
        Store the full set of reactions a user currently has on a message.
        Updates are handled concurrently, so an older one never overwrites a newer one.
        """
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await cls.ensure_reactions_table(conn)
            await conn.execute(
                """
                INSERT INTO message_reactions (chat_id, message_id, user_id, reaction_count, emojis, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (chat_id, message_id, user_id) DO UPDATE SET
                    reaction_count = EXCLUDED.reaction_count,
                    emojis = EXCLUDED.emojis,
                    updated_at = EXCLUDED.updated_at
                WHERE message_reactions.updated_at <= EXCLUDED.updated_at
                """,
                chat_id,
                message_id,
                user_id,
                reaction_count,
                emojis,
                updated_at,
            )
            manager._connection_stats["queries_executed"] += 1

    IMAGES_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS message_images (
            chat_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            user_id BIGINT,
            file_id TEXT NOT NULL,
            file_unique_id TEXT NOT NULL,
            caption TEXT,
            sent_at TIMESTAMP WITH TIME ZONE NOT NULL,
            description TEXT,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_message_images_described
            ON message_images(file_unique_id) WHERE description IS NOT NULL;
    """

    @classmethod
    async def ensure_images_table(cls, conn: asyncpg.Connection) -> None:
        """Create message_images once per process if initialize() hasn't run."""
        if not cls._images_table_ensured:
            await conn.execute(cls.IMAGES_TABLE_SQL)
            cls._images_table_ensured = True

    @classmethod
    @database_operation("save_message_image")
    async def save_message_image(
        cls,
        chat_id: int,
        message_id: int,
        user_id: int | None,
        file_id: str,
        file_unique_id: str,
        caption: str | None,
        sent_at: datetime,
    ) -> None:
        """Remember a picture posted in a chat, not described yet."""
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await cls.ensure_images_table(conn)
            await conn.execute(
                """
                INSERT INTO message_images (chat_id, message_id, user_id, file_id, file_unique_id, caption, sent_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (chat_id, message_id) DO NOTHING
                """,
                chat_id,
                message_id,
                user_id,
                file_id,
                file_unique_id,
                caption,
                sent_at,
            )
            manager._connection_stats["queries_executed"] += 1

    @classmethod
    @database_operation("get_message_images", raise_exception=True)
    async def get_message_images(cls, chat_id: int, message_ids: list[int]) -> list[dict[str, Any]]:
        """
        Pictures among the given messages, with their authors. A picture described
        before under another message (e.g. a reposted meme) comes with that description.
        """
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await cls.ensure_images_table(conn)
            rows = await conn.fetch(
                """
                SELECT i.message_id, i.user_id, u.username, u.first_name, i.file_id, i.file_unique_id,
                       i.caption, i.sent_at,
                       COALESCE(i.description, (
                           SELECT d.description FROM message_images d
                           WHERE d.file_unique_id = i.file_unique_id AND d.description IS NOT NULL
                           LIMIT 1
                       )) AS description
                FROM message_images i
                LEFT JOIN users u ON u.user_id = i.user_id
                WHERE i.chat_id = $1 AND i.message_id = ANY($2::bigint[])
                """,
                chat_id,
                message_ids,
            )
            manager._connection_stats["queries_executed"] += 1
        return [dict(row) for row in rows]

    @classmethod
    @database_operation("set_image_description")
    async def set_image_description(cls, chat_id: int, message_id: int, description: str) -> None:
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            await conn.execute(
                "UPDATE message_images SET description = $3 WHERE chat_id = $1 AND message_id = $2",
                chat_id,
                message_id,
                description,
            )
            manager._connection_stats["queries_executed"] += 1

    @classmethod
    @database_operation("invalidate_analysis_cache")
    async def invalidate_analysis_cache(cls, chat_id: int, time_period: str | None = None) -> None:
        """Invalidate cache for a chat (optionally for a specific period)."""
        manager = cls.get_connection_manager()

        async with manager.get_connection() as conn:
            if time_period:
                await conn.execute(
                    "DELETE FROM analysis_cache WHERE chat_id = $1 AND time_period = $2", chat_id, time_period
                )
                # Clear specific in-memory cache entries
                cache_pattern = f"analysis:{chat_id}:{time_period}:"
                keys_to_delete = [k for k in manager._cache_manager._cache.keys() if k.startswith(cache_pattern)]
                for key in keys_to_delete:
                    manager._cache_manager.delete(key)
            else:
                await conn.execute("DELETE FROM analysis_cache WHERE chat_id = $1", chat_id)
                # Clear all analysis cache entries for this chat
                cache_pattern = f"analysis:{chat_id}:"
                keys_to_delete = [k for k in manager._cache_manager._cache.keys() if k.startswith(cache_pattern)]
                for key in keys_to_delete:
                    manager._cache_manager.delete(key)

            manager._connection_stats["queries_executed"] += 1

        d1_client = await get_d1_api_client()
        if d1_client:
            await _mirror_d1(
                "invalidate_analysis_cache", lambda: d1_client.invalidate_analysis_cache(chat_id, time_period)
            )

    # --- Daily chat recap settings ---

    @classmethod
    @database_operation("get_recap_settings")
    async def get_recap_settings(cls, chat_id: int) -> dict[str, Any] | None:
        """Fetch a chat's recap settings, or None if it was never configured."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT chat_id, enabled, send_time, last_sent_date, last_pinned_message_id
                FROM chat_recap_settings
                WHERE chat_id = $1
                """,
                chat_id,
            )
            if row is None:
                return None
            return {
                "chat_id": row["chat_id"],
                "enabled": row["enabled"],
                "send_time": row["send_time"],
                "last_sent_date": row["last_sent_date"],
                "last_pinned_message_id": row["last_pinned_message_id"],
            }

    @classmethod
    @database_operation("upsert_recap_settings")
    async def upsert_recap_settings(
        cls, chat_id: int, enabled: bool | None = None, send_time: str | None = None
    ) -> None:
        """
        Create or update a chat's recap settings. Fields left as None are
        preserved (an unset chat is created with the FALSE/'09:30' defaults).
        """
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_recap_settings (chat_id, enabled, send_time)
                VALUES ($1, COALESCE($2, FALSE), COALESCE($3, '09:30'))
                ON CONFLICT (chat_id) DO UPDATE SET
                    enabled = COALESCE($2, chat_recap_settings.enabled),
                    send_time = COALESCE($3, chat_recap_settings.send_time),
                    updated_at = NOW()
                RETURNING chat_id, enabled, send_time, last_sent_date, last_pinned_message_id, updated_at
                """,
                chat_id,
                enabled,
                send_time,
            )
        await cls._mirror_recap_settings("upsert_recap_settings", row)

    @classmethod
    @database_operation("get_enabled_recap_chats")
    async def get_enabled_recap_chats(cls) -> list[dict[str, Any]]:
        """Return settings rows for every chat that has the daily recap enabled."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT chat_id, send_time, last_sent_date
                FROM chat_recap_settings
                WHERE enabled = TRUE
                """
            )
            return [
                {
                    "chat_id": row["chat_id"],
                    "send_time": row["send_time"],
                    "last_sent_date": row["last_sent_date"],
                }
                for row in rows
            ]

    @classmethod
    @database_operation("mark_recap_sent")
    async def mark_recap_sent(cls, chat_id: int, sent_date: date) -> bool:
        """
        Atomically claim the given (Kyiv) date as sent for a chat.

        Returns True if this call was the one that claimed it (so the caller
        should proceed to generate and send), or False if another process/tick
        already claimed it first — the WHERE clause and single UPDATE make the
        check-and-set race-free even across multiple bot instances sharing one
        database, unlike a separate read-then-write.
        """
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE chat_recap_settings
                SET last_sent_date = $2, updated_at = NOW()
                WHERE chat_id = $1
                  AND (last_sent_date IS NULL OR last_sent_date < $2)
                RETURNING chat_id, enabled, send_time, last_sent_date, last_pinned_message_id, updated_at
                """,
                chat_id,
                sent_date,
            )
        if row is None:
            return False
        await cls._mirror_recap_settings("mark_recap_sent", row)
        return True

    @classmethod
    @database_operation("release_recap_claim")
    async def release_recap_claim(cls, chat_id: int, sent_date: date) -> None:
        """Undo mark_recap_sent for a failed recap, so the chat can be claimed again."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE chat_recap_settings
                SET last_sent_date = NULL, updated_at = NOW()
                WHERE chat_id = $1
                  AND last_sent_date = $2
                RETURNING chat_id, enabled, send_time, last_sent_date, last_pinned_message_id, updated_at
                """,
                chat_id,
                sent_date,
            )
        if row is not None:
            await cls._mirror_recap_settings("release_recap_claim", row)

    @classmethod
    @database_operation("set_recap_pinned_message")
    async def set_recap_pinned_message(cls, chat_id: int, message_id: int | None) -> None:
        """Record which message is currently pinned as the chat's recap (or clear it with None)."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_recap_settings (chat_id, last_pinned_message_id)
                VALUES ($1, $2)
                ON CONFLICT (chat_id) DO UPDATE SET
                    last_pinned_message_id = $2,
                    updated_at = NOW()
                RETURNING chat_id, enabled, send_time, last_sent_date, last_pinned_message_id, updated_at
                """,
                chat_id,
                message_id,
            )
        await cls._mirror_recap_settings("set_recap_pinned_message", row)

    @classmethod
    async def _mirror_recap_settings(cls, operation: str, row: Any | None) -> None:
        """Copy the chat's full recap settings row to D1 after a PostgreSQL write."""
        d1_client = await get_d1_api_client()
        if d1_client and row is not None:
            await _mirror_d1(operation, lambda: d1_client.save_recap_settings(dict(row)))

    FOLLOWS_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS follows (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            thread_id BIGINT,
            kind VARCHAR(10) NOT NULL CHECK (kind IN ('news', 'event')),
            topic TEXT NOT NULL,
            query TEXT NOT NULL,
            known_facts TEXT NOT NULL DEFAULT '',
            duration_minutes INTEGER NOT NULL,
            fixed_term BOOLEAN NOT NULL DEFAULT FALSE,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            failures SMALLINT NOT NULL DEFAULT 0,
            started_at TIMESTAMP WITH TIME ZONE NOT NULL,
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            next_check_at TIMESTAMP WITH TIME ZONE NOT NULL,
            last_update_at TIMESTAMP WITH TIME ZONE
        );
        CREATE INDEX IF NOT EXISTS idx_follows_due ON follows(next_check_at) WHERE active;
    """
    # Stopped follows are kept this long, so that their "continue" button works
    FOLLOW_KEEP_STOPPED = timedelta(days=30)

    @classmethod
    async def ensure_follows_table(cls, conn: asyncpg.Connection) -> None:
        """Create follows once per process if initialize() hasn't run."""
        if not cls._follows_table_ensured:
            await conn.execute(cls.FOLLOWS_TABLE_SQL)
            cls._follows_table_ensured = True

    @staticmethod
    async def _follow_limit_reached(
        conn: asyncpg.Connection, chat_id: int, user_id: int, max_per_user: int, max_per_chat: int
    ) -> str | None:
        """'user_limit' or 'chat_limit' when no more follows fit. Holds a lock until the transaction ends."""
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('follows'))")
        row = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE user_id = $2) AS by_user,
                   COUNT(*) FILTER (WHERE chat_id = $1) AS in_chat
            FROM follows WHERE active
            """,
            chat_id,
            user_id,
        )
        if row["by_user"] >= max_per_user:
            return "user_limit"
        return "chat_limit" if row["in_chat"] >= max_per_chat else None

    @classmethod
    @database_operation("create_follow", raise_exception=True)
    async def create_follow(
        cls, follow: dict[str, Any], max_per_user: int, max_per_chat: int
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Save a new follow: (row, None), or (None, 'duplicate' | 'user_limit' | 'chat_limit')."""
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            async with conn.transaction():
                limit = await cls._follow_limit_reached(
                    conn, follow["chat_id"], follow["user_id"], max_per_user, max_per_chat
                )
                if await conn.fetchval(
                    "SELECT 1 FROM follows WHERE active AND chat_id = $1 AND LOWER(topic) = LOWER($2)",
                    follow["chat_id"],
                    follow["topic"],
                ):
                    return None, "duplicate"
                if limit:
                    return None, limit
                await conn.execute(
                    "DELETE FROM follows WHERE NOT active AND expires_at < $1",
                    follow["started_at"] - cls.FOLLOW_KEEP_STOPPED,
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO follows (chat_id, user_id, message_id, thread_id, kind, topic, query, known_facts,
                                         duration_minutes, fixed_term, started_at, expires_at, next_check_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                    RETURNING *
                    """,
                    follow["chat_id"],
                    follow["user_id"],
                    follow["message_id"],
                    follow["thread_id"],
                    follow["kind"],
                    follow["topic"],
                    follow["query"],
                    follow["known_facts"],
                    follow["duration_minutes"],
                    follow["fixed_term"],
                    follow["started_at"],
                    follow["expires_at"],
                    follow["next_check_at"],
                )
        return dict(row), None

    @classmethod
    @database_operation("resume_follow", raise_exception=True)
    async def resume_follow(
        cls,
        follow_id: int,
        started_at: datetime,
        expires_at: datetime,
        next_check_at: datetime,
        max_per_user: int,
        max_per_chat: int,
    ) -> str | None:
        """Start a stopped follow again for a new term. Returns None, or why not (see create_follow)."""
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            async with conn.transaction():
                row = await conn.fetchrow("SELECT chat_id, user_id, active FROM follows WHERE id = $1", follow_id)
                if row is None:
                    return "missing"
                limit = await cls._follow_limit_reached(
                    conn, row["chat_id"], row["user_id"], max_per_user, max_per_chat
                )
                if row["active"]:
                    return None
                if limit:
                    return limit
                await conn.execute(
                    """
                    UPDATE follows
                    SET active = TRUE, failures = 0, started_at = $2, expires_at = $3, next_check_at = $4,
                        last_update_at = NULL
                    WHERE id = $1
                    """,
                    follow_id,
                    started_at,
                    expires_at,
                    next_check_at,
                )
        return None

    @classmethod
    @database_operation("stop_follow", raise_exception=True)
    async def stop_follow(cls, follow_id: int) -> bool:
        """Stop a follow; False if it was not active."""
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            row = await conn.fetchrow(
                "UPDATE follows SET active = FALSE WHERE id = $1 AND active RETURNING id", follow_id
            )
        return row is not None

    @classmethod
    @database_operation("get_follow", raise_exception=True)
    async def get_follow(cls, follow_id: int) -> dict[str, Any] | None:
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            row = await conn.fetchrow("SELECT * FROM follows WHERE id = $1", follow_id)
        return dict(row) if row else None

    @classmethod
    @database_operation("get_active_follows", raise_exception=True)
    async def get_active_follows(cls, chat_id: int) -> list[dict[str, Any]]:
        """What the bot follows in a chat, oldest first."""
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            rows = await conn.fetch("SELECT * FROM follows WHERE active AND chat_id = $1 ORDER BY id", chat_id)
        return [dict(row) for row in rows]

    @classmethod
    @database_operation("claim_due_follows", raise_exception=True)
    async def claim_due_follows(cls, now: datetime, lease_until: datetime, limit: int) -> list[dict[str, Any]]:
        """
        Take the follows whose check is due. Their next check moves to lease_until, so another
        tick or bot instance doesn't take them too, and a check cut off by a restart runs again.
        """
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            rows = await conn.fetch(
                """
                UPDATE follows SET next_check_at = $2
                WHERE id IN (
                    SELECT id FROM follows
                    WHERE active AND next_check_at <= $1
                    ORDER BY next_check_at
                    LIMIT $3
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                now,
                lease_until,
                limit,
            )
        return [dict(row) for row in rows]

    @classmethod
    @database_operation("save_follow_check", raise_exception=True)
    async def save_follow_check(
        cls,
        follow_id: int,
        *,
        active: bool,
        next_check_at: datetime,
        failures: int,
        known_facts: str,
        last_update_at: datetime | None,
    ) -> None:
        """Save the outcome of a check. A follow stopped by a person meanwhile stays stopped."""
        async with cls.get_connection_manager().get_connection() as conn:
            await cls.ensure_follows_table(conn)
            await conn.execute(
                """
                UPDATE follows
                SET active = $2, next_check_at = $3, failures = $4, known_facts = $5, last_update_at = $6
                WHERE id = $1 AND active
                """,
                follow_id,
                active,
                next_check_at,
                failures,
                known_facts,
                last_update_at,
            )

    PRIVACY_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS privacy_settings (
            scope VARCHAR(10) NOT NULL CHECK (scope IN ('user', 'chat')),
            target_id BIGINT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            PRIMARY KEY (scope, target_id)
        )
    """

    @classmethod
    async def _ensure_privacy_table(cls, conn: asyncpg.Connection) -> None:
        if not cls._privacy_table_ensured:
            await conn.execute(cls.PRIVACY_TABLE_SQL)
            cls._privacy_table_ensured = True

    @classmethod
    @database_operation("get_privacy_settings", raise_exception=True)
    async def get_privacy_settings(cls) -> list[dict[str, Any]]:
        """All private mode settings (ensures the table once if initialize() hasn't run)."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            await cls._ensure_privacy_table(conn)
            rows = await conn.fetch("SELECT scope, target_id, enabled FROM privacy_settings")
        return [dict(row) for row in rows]

    @classmethod
    @database_operation("upsert_privacy_setting", raise_exception=True)
    async def upsert_privacy_setting(cls, scope: str, target_id: int, enabled: bool) -> None:
        """Turn private mode on/off for a user ('user') or a whole chat ('chat')."""
        if scope not in ("user", "chat"):
            raise ValueError(f"Invalid privacy scope: {scope}")
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            await cls._ensure_privacy_table(conn)
            row = await conn.fetchrow(
                """
                INSERT INTO privacy_settings (scope, target_id, enabled)
                VALUES ($1, $2, $3)
                ON CONFLICT (scope, target_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    updated_at = NOW()
                RETURNING scope, target_id, enabled, updated_at
                """,
                scope,
                target_id,
                enabled,
            )
        d1_client = await get_d1_api_client()
        if d1_client and row is not None:
            await _mirror_d1("upsert_privacy_setting", lambda: d1_client.save_privacy_setting(dict(row)))

    @classmethod
    @database_operation("get_chat_info")
    async def get_chat_info(cls, chat_id: int) -> dict[str, str] | None:
        """Return the stored {'title', 'chat_type'} for a chat, or None if unknown."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT title, chat_type FROM chats WHERE chat_id = $1", chat_id)
            if row is None:
                return None
            return {"title": row["title"], "chat_type": row["chat_type"]}

    # New optimized query methods
    @classmethod
    @database_operation("get_recent_messages")
    async def get_recent_messages(
        cls, chat_id: int, limit: int = 50, include_commands: bool = True
    ) -> list[dict[str, Any]]:
        """Get recent messages for a chat with optimized query."""
        manager = cls.get_connection_manager()

        cache_key = f"recent_messages:{chat_id}:{limit}:{include_commands}"
        cached_messages = manager._cache_manager.get(cache_key)
        if cached_messages is not None:
            manager._connection_stats["cache_hits"] += 1
            return list(cached_messages)

        manager._connection_stats["cache_misses"] += 1
        async with manager.get_connection() as conn:
            query = """
                SELECT message_id, user_id, timestamp, text, is_command, command_name, is_gpt_reply
                FROM messages
                WHERE chat_id = $1
            """
            params = [chat_id]

            if not include_commands:
                query += " AND is_command = FALSE"

            query += " ORDER BY timestamp DESC LIMIT $2"
            params.append(limit)

            rows = await conn.fetch(query, *params)
            messages = [dict(row) for row in rows]

            # Cache for 5 minutes
            manager._cache_manager.set(cache_key, messages, ttl=300)
            manager._connection_stats["queries_executed"] += 1

            return messages

    @classmethod
    @database_operation("get_message_count")
    async def get_message_count(
        cls, chat_id: int, user_id: int | None = None, since: datetime | None = None, text_filter: str | None = None
    ) -> int:
        """Get message count with various filters and caching."""
        manager = cls.get_connection_manager()

        cache_key = f"msg_count:{chat_id}:{user_id}:{since}:{text_filter}"
        cached_count = manager._cache_manager.get(cache_key)
        if cached_count is not None:
            manager._connection_stats["cache_hits"] += 1
            return int(cached_count)

        manager._connection_stats["cache_misses"] += 1
        async with manager.get_connection() as conn:
            query = "SELECT COUNT(*) FROM messages WHERE chat_id = $1"
            params: list[Any] = [chat_id]
            param_count = 1

            if user_id:
                param_count += 1
                query += f" AND user_id = ${param_count}"
                params.append(user_id)

            if since:
                param_count += 1
                query += f" AND timestamp >= ${param_count}"
                params.append(since)  # datetime is acceptable for asyncpg

            if text_filter:
                param_count += 1
                # Use GIN index for text search
                query += f" AND text ILIKE ${param_count}"
                params.append(f"%{text_filter}%")  # string is acceptable for asyncpg

            count = await conn.fetchval(query, *params)

            # Cache for 2 minutes
            manager._cache_manager.set(cache_key, count, ttl=120)
            manager._connection_stats["queries_executed"] += 1

            return int(count)

    @classmethod
    @database_operation("get_recent_chat_members", fallback_value=[])
    async def get_recent_chat_members(cls, chat_id: int, days: int = 60, limit: int = 40) -> list[dict[str, Any]]:
        """People (not bots) who wrote in the chat in the last ``days`` days, most recent first.

        Bots cannot list a group's members, so /chess picks opponents from the people it has seen.
        Rows: user_id, first_name, username.
        """
        manager = cls.get_connection_manager()
        cache_key = f"chat_members:{chat_id}:{days}:{limit}"
        cached = manager._cache_manager.get(cache_key)
        if cached is not None:
            return list(cached)
        async with manager.get_connection() as conn:
            rows = await conn.fetch(
                """
                SELECT u.user_id, u.first_name, u.username, MAX(m.timestamp) AS last_seen
                FROM messages m
                JOIN users u ON u.user_id = m.user_id
                WHERE m.chat_id = $1 AND m.timestamp >= NOW() - make_interval(days => $2) AND NOT COALESCE(u.is_bot, FALSE)
                GROUP BY u.user_id, u.first_name, u.username
                ORDER BY last_seen DESC
                LIMIT $3
                """,
                chat_id,
                days,
                limit,
            )
            members = [
                {"user_id": r["user_id"], "first_name": r["first_name"], "username": r["username"]} for r in rows
            ]
            manager._cache_manager.set(cache_key, members, ttl=60)
            manager._connection_stats["queries_executed"] += 1
            return members

    @classmethod
    @database_operation("find_chat_member_by_username")
    async def find_chat_member_by_username(cls, chat_id: int, username: str) -> dict[str, Any] | None:
        """A user with this @username who has written in the chat, or None."""
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT u.user_id, u.first_name, u.username
                FROM users u
                WHERE LOWER(u.username) = LOWER($2) AND NOT COALESCE(u.is_bot, FALSE)
                  AND EXISTS (SELECT 1 FROM messages m WHERE m.chat_id = $1 AND m.user_id = u.user_id)
                LIMIT 1
                """,
                chat_id,
                username.lstrip("@"),
            )
            manager._connection_stats["queries_executed"] += 1
            return dict(row) if row else None

    @classmethod
    @database_operation("get_user_first_names", fallback_value={})
    async def get_user_first_names(cls, user_ids: list[int]) -> dict[int, str]:
        """Stored first names by user id (unknown ids are left out)."""
        if not user_ids:
            return {}
        manager = cls.get_connection_manager()
        async with manager.get_connection() as conn:
            rows = await conn.fetch("SELECT user_id, first_name FROM users WHERE user_id = ANY($1::bigint[])", user_ids)
            manager._connection_stats["queries_executed"] += 1
            return {r["user_id"]: r["first_name"] for r in rows if r["first_name"]}

    @classmethod
    @database_operation("cleanup_old_cache")
    async def cleanup_old_cache(cls, days_old: int = 7) -> int:
        """Clean up old cache entries and return count of deleted rows."""
        manager = cls.get_connection_manager()

        async with manager.get_connection() as conn:
            cutoff_date = datetime.now(UTC) - timedelta(days=days_old)

            deleted_count = await conn.fetchval(
                "DELETE FROM analysis_cache WHERE created_at < $1 RETURNING COUNT(*)", cutoff_date
            )

            # Also cleanup in-memory cache
            manager._cache_manager.cleanup_expired()

            manager._connection_stats["queries_executed"] += 1
            logger.info(f"Cleaned up {deleted_count} old cache entries")

            return int(deleted_count)

    @classmethod
    async def get_database_stats(cls) -> dict[str, Any]:
        """Get comprehensive database statistics with enhanced diagnostics."""
        manager = cls.get_connection_manager()

        try:
            # Get detailed connection stats first
            detailed_stats = manager.get_detailed_stats()

            # Try to get database-specific stats
            database_stats = {}
            try:
                async with manager.get_connection() as conn:
                    # Get table sizes and statistics
                    table_stats = await conn.fetch("""
                        SELECT
                            schemaname,
                            tablename,
                            attname,
                            n_distinct,
                            correlation
                        FROM pg_stats
                        WHERE schemaname = 'public'
                        AND tablename IN ('messages', 'chats', 'users', 'analysis_cache')
                    """)

                    # Get database size information
                    db_size_info = await conn.fetchrow("""
                        SELECT
                            pg_database_size(current_database()) as database_size,
                            current_database() as database_name
                    """)

                    # Get active connections count
                    active_connections = await conn.fetchval("""
                        SELECT count(*)
                        FROM pg_stat_activity
                        WHERE datname = current_database()
                    """)

                    database_stats = {
                        "table_stats": [dict(row) for row in table_stats],
                        "database_size": dict(db_size_info) if db_size_info else {},
                        "active_db_connections": active_connections,
                    }

            except Exception as e:
                logger.warning(f"Could not retrieve database-specific stats: {e}")
                database_stats = {"error": str(e)}

            return {
                "connection_diagnostics": detailed_stats,
                "database_stats": database_stats,
                "health_status": await cls.health_check(),
            }

        except Exception as e:
            logger.error(f"Error getting database statistics: {e}")
            return {
                "error": str(e),
                "health_status": False,
                "connection_diagnostics": manager.get_detailed_stats() if manager else {},
            }

    @classmethod
    async def diagnose_connection_issues(cls) -> dict[str, Any]:
        """Diagnose database connection issues and provide troubleshooting information."""
        diagnostics: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "connection_config": {
                "host": DB_HOST,
                "port": DB_PORT,
                "database": DB_NAME,
                "user": DB_USER,
                "pool_min_size": POOL_MIN_SIZE,
                "pool_max_size": POOL_MAX_SIZE,
                "connection_timeout": CONNECTION_TIMEOUT,
                "query_timeout": QUERY_TIMEOUT,
            },
            "tests": {},
        }

        # Test 1: Basic connectivity
        try:
            import socket

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            result = sock.connect_ex((DB_HOST, int(DB_PORT)))
            sock.close()
            diagnostics["tests"]["network_connectivity"] = {
                "status": "success" if result == 0 else "failed",
                "details": f"Connection to {DB_HOST}:{DB_PORT} {'successful' if result == 0 else 'failed'}",
            }
        except Exception as e:
            diagnostics["tests"]["network_connectivity"] = {"status": "error", "details": f"Network test error: {e}"}

        # Test 2: Database pool health
        try:
            health_status = await cls.health_check()
            diagnostics["tests"]["database_health"] = {
                "status": "success" if health_status else "failed",
                "details": f"Database health check {'passed' if health_status else 'failed'}",
            }
        except Exception as e:
            diagnostics["tests"]["database_health"] = {"status": "error", "details": f"Health check error: {e}"}

        # Test 3: Connection statistics
        try:
            manager = cls.get_connection_manager()
            stats = manager.get_detailed_stats()
            diagnostics["tests"]["connection_stats"] = {"status": "success", "details": stats}
        except Exception as e:
            diagnostics["tests"]["connection_stats"] = {"status": "error", "details": f"Stats collection error: {e}"}

        # Test 4: Simple query test
        try:
            async with cls.get_connection_manager().get_connection() as conn:
                result = await conn.fetchval("SELECT version()")
                diagnostics["tests"]["query_test"] = {"status": "success", "details": f"PostgreSQL version: {result}"}
        except Exception as e:
            diagnostics["tests"]["query_test"] = {"status": "error", "details": f"Query test error: {e}"}

        return diagnostics

    @classmethod
    async def close(cls) -> None:
        """Close the database connection pool and flush background D1 mirrors."""
        await flush_d1_mirrors()
        if cls._connection_manager:
            await cls._connection_manager.close()
            cls._connection_manager = None
        await close_d1_api_client()
