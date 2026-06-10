"""Redis connection pool and utility helpers."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis as AsyncRedis
from redis.asyncio import ConnectionPool as AsyncConnectionPool

from app.core.config import settings

_pool: AsyncConnectionPool | None = None


def _get_pool() -> AsyncConnectionPool:
    global _pool  # noqa: PLW0603
    if _pool is None:
        _pool = AsyncConnectionPool.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            max_connections=20,
        )
    return _pool


def get_redis() -> AsyncRedis:
    """Return an async Redis client backed by the shared connection pool."""
    return AsyncRedis(connection_pool=_get_pool())


# ── Stream helpers ────────────────────────────────────────────────────────────

# Redis Stream key pattern:  chat:events:{chat_id}
STREAM_KEY = "chat:events:{chat_id}"

# How long a stream lives after the last entry (milliseconds)
STREAM_TTL_MS = 3 * 3600 * 1000  # 3 hours


def stream_key(chat_id: str) -> str:
    return STREAM_KEY.format(chat_id=chat_id)


async def add_event(
    redis: AsyncRedis,
    chat_id: str,
    event_type: str,
    data: Any,
) -> str:
    """Append one event to the chat's Redis Stream and return the entry id."""
    key = stream_key(chat_id)
    entry_id = await redis.xadd(
        key,
        {"type": event_type, "data": json.dumps(data, ensure_ascii=False)},
    )
    # Refresh TTL so the stream auto-expires after inactivity
    await redis.pexpire(key, STREAM_TTL_MS)
    return entry_id


async def clear_events(
    redis: AsyncRedis,
    chat_id: str,
) -> None:
    """Delete the Redis Stream (and all its entries) for *chat_id*."""
    key = stream_key(chat_id)
    await redis.delete(key)


async def read_events(
    redis: AsyncRedis,
    chat_id: str,
    last_id: str = "0-0",
    count: int = 100,
    block_ms: int = 5000,
) -> list[tuple[str, str, Any]]:
    """
    Read new events from the chat stream starting after *last_id*.

    Returns a list of ``(entry_id, event_type, data)`` tuples.
    Blocks up to *block_ms* milliseconds if no new events are available.
    """
    key = stream_key(chat_id)
    results = await redis.xread({key: last_id}, count=count, block=block_ms)

    events: list[tuple[str, str, Any]] = []
    for _stream_name, entries in results:
        for entry_id, fields in entries:
            event_type = fields.get("type", "")
            raw_data = fields.get("data", "{}")
            try:
                data = json.loads(raw_data)
            except json.JSONDecodeError:
                data = raw_data
            events.append((entry_id, event_type, data))
    return events
