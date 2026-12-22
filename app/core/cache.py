"""A small cache-aside layer on top of Redis.

Cache-aside: look in the cache first; on a miss, compute the value from
Postgres, store it with a time-to-live (TTL), and return it. Three problems
every cache has to answer, and how this one does:

- **Stale data:** writes bump a *generation* number that is part of every
  key. One INCR makes all old entries unreachable at once (they expire on
  their own), so there's no need to find and delete keys one by one.
- **Stampede:** when a popular entry expires, many requests miss at the same
  moment and all hit the database. Here only one request (the one that gets a
  short lock) recomputes; the others wait briefly for its result.
- **Redis down:** the cache is an optimization, not a dependency. Every Redis
  error is treated as a miss and the request goes to Postgres ("fail open").
"""

import json
import logging
import time
from collections.abc import Callable
from functools import lru_cache
from typing import Any

import redis

from app.core.config import settings

log = logging.getLogger(__name__)

LOCK_SECONDS = 5  # longest one request may spend recomputing a missing entry
WAIT_FOR_PEER_SECONDS = 0.5  # how long others wait for that request's result
POLL_SECONDS = 0.02


class Cache:
    def __init__(self, client: redis.Redis, *, enabled: bool = True) -> None:
        self.client = client
        self.enabled = enabled

    def generation(self, namespace: str) -> int:
        try:
            return int(self.client.get(f"gen:{namespace}") or 0)
        except redis.RedisError:
            return 0

    def invalidate(self, namespace: str) -> None:
        """Make every cached entry in a namespace stale, in O(1)."""
        if not self.enabled:
            return
        try:
            self.client.incr(f"gen:{namespace}")
        except redis.RedisError:
            log.warning("cache invalidation failed for %s", namespace)

    def key(self, namespace: str, *parts: object) -> str:
        return ":".join([namespace, f"g{self.generation(namespace)}", *map(str, parts)])

    def get_or_compute(
        self, key: str, ttl_seconds: int, compute: Callable[[], Any]
    ) -> tuple[Any, bool]:
        """Returns (value, was_cached). `compute` must return JSON-able data."""
        if not self.enabled:
            return compute(), False

        cached = self._get(key)
        if cached is not None:
            return cached, True

        lock = f"lock:{key}"
        if not self._try_lock(lock):
            # Someone else is already computing this entry: wait for it
            # instead of sending one more identical query to Postgres.
            deadline = time.monotonic() + WAIT_FOR_PEER_SECONDS
            while time.monotonic() < deadline:
                time.sleep(POLL_SECONDS)
                cached = self._get(key)
                if cached is not None:
                    return cached, True
            # They're slow or gone; compute it ourselves rather than fail.

        try:
            value = compute()
            self._set(key, value, ttl_seconds)
            return value, False
        finally:
            self._unlock(lock)

    def _get(self, key: str) -> Any:
        try:
            raw = self.client.get(key)
        except redis.RedisError:
            return None
        return None if raw is None else json.loads(raw)

    def _set(self, key: str, value: Any, ttl_seconds: int) -> None:
        try:
            self.client.set(key, json.dumps(value, default=str), ex=ttl_seconds)
        except redis.RedisError:
            pass

    def _try_lock(self, lock: str) -> bool:
        try:
            return bool(self.client.set(lock, "1", nx=True, ex=LOCK_SECONDS))
        except redis.RedisError:
            return True  # no Redis, no lock: just compute

    def _unlock(self, lock: str) -> None:
        try:
            self.client.delete(lock)
        except redis.RedisError:
            pass

    def ping(self) -> bool:
        try:
            return bool(self.client.ping())
        except redis.RedisError:
            return False


@lru_cache
def _client(url: str) -> redis.Redis:
    # Short timeouts: a slow cache must never be slower than no cache.
    return redis.Redis.from_url(url, socket_timeout=0.2, socket_connect_timeout=0.2)


def get_cache() -> Cache:
    """FastAPI dependency. Tests replace it with an in-memory fake Redis."""
    return Cache(_client(settings.redis_url), enabled=settings.cache_enabled)
