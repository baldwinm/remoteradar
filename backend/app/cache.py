"""Response cache and counters, backed by Redis when available and process memory otherwise.

Values go through JSON in both backends, so code that works against the in-memory
cache in development behaves the same against Redis in production, and callers can
never mutate a cached object by accident.
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Bump when a cached shape changes, so old entries are ignored instead of misread.
KEY_PREFIX = "rr:v3:"


class Cache(Protocol):
    async def get(self, key: str) -> Any | None: ...

    async def set(self, key: str, value: Any, ttl: int) -> None: ...

    async def incr(self, key: str, ttl: int) -> int:
        """Increment a counter that expires `ttl` seconds after it was created."""
        ...

    async def close(self) -> None: ...


class MemoryCache:
    """A bounded, per-process TTL cache. Fine for a single worker or local development."""

    def __init__(self, max_entries: int = 5000):
        self._max_entries = max_entries
        self._values: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._counters: dict[str, tuple[float, int]] = {}

    async def get(self, key: str) -> Any | None:
        item = self._values.get(key)
        if item is None:
            return None
        expires_at, payload = item
        if expires_at <= time.monotonic():
            self._values.pop(key, None)
            return None
        self._values.move_to_end(key)
        return json.loads(payload)

    async def set(self, key: str, value: Any, ttl: int) -> None:
        self._values[key] = (time.monotonic() + ttl, json.dumps(value))
        self._values.move_to_end(key)
        while len(self._values) > self._max_entries:
            self._values.popitem(last=False)

    async def incr(self, key: str, ttl: int) -> int:
        now = time.monotonic()
        expires_at, count = self._counters.get(key, (now + ttl, 0))
        if expires_at <= now:
            expires_at, count = now + ttl, 0
        self._counters[key] = (expires_at, count + 1)
        if len(self._counters) > self._max_entries:
            self.sweep()
        return count + 1

    def sweep(self) -> None:
        """Forget expired counters. Rate-limit counters are keyed by visitor, so they must not
        linger past their window (the app calls this every few seconds)."""
        now = time.monotonic()
        self._counters = {k: v for k, v in self._counters.items() if v[0] > now}

    async def close(self) -> None:
        self._values.clear()
        self._counters.clear()


class RedisCache:
    """Shared cache for multiple workers. Redis outages degrade to cache misses, not errors."""

    def __init__(self, url: str):
        from redis import asyncio as redis_asyncio

        self._redis = redis_asyncio.from_url(
            url,
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
            health_check_interval=30,
        )

    async def get(self, key: str) -> Any | None:
        try:
            payload = await self._redis.get(KEY_PREFIX + key)
        except Exception as exc:  # noqa: BLE001 - any Redis failure is a cache miss
            logger.warning("Redis get failed: %s", type(exc).__name__)
            return None
        return None if payload is None else json.loads(payload)

    async def set(self, key: str, value: Any, ttl: int) -> None:
        try:
            await self._redis.set(KEY_PREFIX + key, json.dumps(value), ex=ttl)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Redis set failed: %s", type(exc).__name__)

    async def incr(self, key: str, ttl: int) -> int:
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(KEY_PREFIX + key)
                pipe.expire(KEY_PREFIX + key, ttl, nx=True)
                count, _ = await pipe.execute()
            return int(count)
        except Exception as exc:  # noqa: BLE001 - fail open: never block users because Redis is down
            logger.warning("Redis incr failed: %s", type(exc).__name__)
            return 0

    async def close(self) -> None:
        await self._redis.aclose()


# Only provider results are written to disk. Search text ("search:...") stays in memory, because
# the privacy page says we don't keep what people type into search, and counters (rate limits,
# per-minute usage) never leave memory because they are keyed by a visitor's hashed address.
PERSISTED_PREFIXES = (
    "city:",
    "booking-dest:",
    "places:",
    "stays:",
    "weather:",
    "climate:",
    "score:",
    "holidays:",
    "rates:",
)


class DiskBackedCache:
    """Memory in front of a SQLite file on the persistent disk.

    Without Redis, every gunicorn worker kept its own cache and every deploy emptied it, so the
    same city was paid for again after each deploy and once per worker. Provider results now also
    go to a SQLite file that all workers share and that survives restarts. Memory is still checked
    first, so a warm entry costs no disk read. Any SQLite failure is a cache miss, never an error.
    """

    def __init__(self, path: Path, memory: MemoryCache | None = None):
        self._path = path
        self._memory = memory or MemoryCache()
        self._last_prune = 0.0
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, expires_at REAL NOT NULL,"
                " value TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
        return db

    @staticmethod
    def _persisted(key: str) -> bool:
        return key.startswith(PERSISTED_PREFIXES)

    async def get(self, key: str) -> Any | None:
        value = await self._memory.get(key)
        if value is not None or not self._persisted(key):
            return value
        try:
            row = await asyncio.to_thread(self._read, key)
        except sqlite3.Error as exc:
            logger.warning("Cache file read failed: %s", exc)
            return None
        if row is None:
            return None
        expires_at, payload = row
        value = json.loads(payload)
        # Keep it in memory for the rest of its life, so the next request skips the disk.
        await self._memory.set(key, value, max(1, int(expires_at - time.time())))
        return value

    async def set(self, key: str, value: Any, ttl: int) -> None:
        await self._memory.set(key, value, ttl)
        if not self._persisted(key):
            return
        try:
            await asyncio.to_thread(self._write, key, json.dumps(value), time.time() + ttl)
        except sqlite3.Error as exc:
            logger.warning("Cache file write failed: %s", exc)

    async def incr(self, key: str, ttl: int) -> int:
        return await self._memory.incr(key, ttl)

    def sweep(self) -> None:
        self._memory.sweep()

    async def close(self) -> None:
        await self._memory.close()

    def _read(self, key: str) -> tuple[float, str] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT expires_at, value FROM cache WHERE key = ? AND expires_at > ?", (key, time.time())
            ).fetchone()
        return None if row is None else (float(row[0]), str(row[1]))

    def _write(self, key: str, payload: str, expires_at: float) -> None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?)", (key, expires_at, payload))
            # Drop expired rows now and then, so the file doesn't grow without end.
            if now - self._last_prune > 3600:
                self._last_prune = now
                db.execute("DELETE FROM cache WHERE expires_at <= ?", (now,))


def create_cache(redis_url: str | None, db_path: Path | None = None) -> Cache:
    if redis_url:
        logger.info("Using Redis for caching and rate limits")
        return RedisCache(redis_url)
    if db_path and db_path.parent.is_dir():
        try:
            cache = DiskBackedCache(db_path)
            logger.info("Caching provider results in %s; rate limits stay in memory", db_path)
            return cache
        except sqlite3.Error as exc:
            logger.warning("Can't open %s for caching (%s); using memory", db_path, exc)
    logger.info("REDIS_URL not set; using per-process memory for caching and rate limits")
    return MemoryCache()


class CachedLoader:
    """Read-through cache with request coalescing.

    When several requests miss the cache for the same key at once (for example the
    city page firing its weather, places and stays requests together), only one of
    them calls the upstream API and the rest wait for that result.
    """

    def __init__(self, cache: Cache):
        self.cache = cache
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    async def get_or_load(self, key: str, ttl: int, loader: Callable[[], Awaitable[Any]]) -> Any:
        cached = await self.cache.get(key)
        if cached is not None:
            return cached

        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._load_and_store(key, ttl, loader))
            self._inflight[key] = task
            task.add_done_callback(lambda finished: self._finish(key, finished))
        # shield() lets the shared load finish even if this particular client disconnects.
        return await asyncio.shield(task)

    async def _load_and_store(self, key: str, ttl: int, loader: Callable[[], Awaitable[Any]]) -> Any:
        value = await loader()
        await self.cache.set(key, value, ttl)
        return value

    def _finish(self, key: str, task: asyncio.Task[Any]) -> None:
        self._inflight.pop(key, None)
        if not task.cancelled():
            task.exception()  # mark as retrieved so asyncio doesn't warn when nobody awaited it
