import asyncio
import time
import json
import logging
from typing import Any

import redis.asyncio as aioredis
from app.config import get_settings

logger = logging.getLogger(__name__)

# Key clients by running event loop so multi-loop test suites and worker loops
# never reuse a transport bound to an already-closed loop.
_redis_instances: dict[int, tuple[asyncio.AbstractEventLoop, aioredis.Redis]] = {}
_last_failure_time: float = 0.0
_CIRCUIT_BREAKER_COOLDOWN_SEC: float = 5.0
_redis_init_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _prune_closed_loops() -> None:
    for lid, (bound_loop, _) in list(_redis_instances.items()):
        if bound_loop.is_closed():
            _redis_instances.pop(lid, None)
    for lid, (bound_loop, _) in list(_redis_init_locks.items()):
        if bound_loop.is_closed():
            _redis_init_locks.pop(lid, None)


def _get_init_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    _prune_closed_loops()
    entry = _redis_init_locks.get(loop_id)
    if entry is not None and entry[0] is loop and not loop.is_closed():
        return entry[1]
    lock = asyncio.Lock()
    _redis_init_locks[loop_id] = (loop, lock)
    return lock


async def get_redis_client() -> aioredis.Redis | None:
    """
    Get or initialize async Redis connection with circuit-breaker protection.
    If Redis was recently determined unreachable, fails fast (0ms) within cooldown window.
    """
    global _last_failure_time
    now = time.monotonic()
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    _prune_closed_loops()

    entry = _redis_instances.get(loop_id)
    if entry is not None and entry[0] is loop and not loop.is_closed():
        return entry[1]

    if now - _last_failure_time < _CIRCUIT_BREAKER_COOLDOWN_SEC:
        return None

    async with _get_init_lock():
        entry = _redis_instances.get(loop_id)
        if entry is not None and entry[0] is loop and not loop.is_closed():
            return entry[1]
        now = time.monotonic()
        if now - _last_failure_time < _CIRCUIT_BREAKER_COOLDOWN_SEC:
            return None

        client: aioredis.Redis | None = None
        try:
            current_settings = get_settings()
            client = aioredis.Redis.from_url(
                current_settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=1.0,
                retry_on_timeout=False,
            )
            await client.ping()
            _redis_instances[loop_id] = (loop, client)
            _last_failure_time = 0.0
            return client
        except Exception as e:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass
            _last_failure_time = now
            _redis_instances.pop(loop_id, None)
            logger.debug("Redis not available (%s); circuit open for %ss", e, _CIRCUIT_BREAKER_COOLDOWN_SEC)
            return None


def mark_redis_failure() -> None:
    """Explicitly trip the circuit breaker on runtime connection drop."""
    global _last_failure_time
    _last_failure_time = time.monotonic()
    _prune_closed_loops()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    entry = _redis_instances.pop(id(loop), None)
    if entry is not None and entry[0] is loop and not loop.is_closed():
        try:
            loop.create_task(entry[1].aclose())
        except Exception:
            pass


async def close_redis_client() -> None:
    """Close the async Redis client for the current running event loop."""
    _prune_closed_loops()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    entry = _redis_instances.pop(id(loop), None)
    if entry is not None and entry[0] is loop and not loop.is_closed():
        try:
            await entry[1].aclose()
        except Exception:
            pass


async def get_cached(key: str) -> Any | None:
    """Get a value from Redis cache. Returns None if cache miss or Redis unavailable."""
    client = await get_redis_client()
    if not client:
        return None
    try:
        val = await client.get(key)
        return json.loads(val) if val else None
    except Exception as e:
        mark_redis_failure()
        logger.debug("Redis get error: %s", e)
        return None


async def set_cached(key: str, value: Any, ttl: int = 3600) -> None:
    """Set a value in Redis cache with TTL (seconds)."""
    client = await get_redis_client()
    if not client:
        return
    try:
        await client.setex(key, ttl, json.dumps(value, default=str))
    except Exception as e:
        mark_redis_failure()
        logger.debug("Redis set error: %s", e)


async def invalidate_user_cache(user_id: str) -> None:
    """
    Delete all cache keys for a specific user.
    Uses non-blocking SCAN instead of KEYS * to protect Redis production performance.
    """
    client = await get_redis_client()
    if not client:
        return
    try:
        await client.delete(f"user_sess:{user_id}")
        pattern = f"*:{user_id}*"
        keys_to_delete: list[str] = []
        async for key in client.scan_iter(match=pattern, count=100):
            keys_to_delete.append(key)
            if len(keys_to_delete) >= 100:
                await client.delete(*keys_to_delete)
                keys_to_delete.clear()
        if keys_to_delete:
            await client.delete(*keys_to_delete)
    except Exception as e:
        mark_redis_failure()
        logger.debug("Redis cache invalidation error: %s", e)
