"""Rate limiting with a sliding-window log in Redis.

Why Redis and not a dict in memory: with several worker processes (or several
servers), an in-memory counter gives every process its own budget, so a limit
of 5 quietly becomes 5 x workers. Redis is one shared counter for all of them.

Why a sliding window and not a fixed one: a fixed "5 per minute" window resets
on the minute, so an attacker can send 5 at 12:00:59 and 5 more at 12:01:00,
10 in one second. A sliding window always looks at the last N seconds.

Why a Lua script: "count, then add if under the limit" is a read followed by a
write. Two requests running it at the same moment could both read 4 and both
get in. Redis runs a Lua script as one atomic step, so that race can't happen.

Each policy decides what happens when Redis is down. Login fails *open* (the
Argon2 hashing limit from Day 17 still slows guessing), while AI parsing fails
*closed*, because every call costs real money.
"""

import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import redis
from fastapi import Request

from app.core.cache import _client
from app.core.config import settings
from app.core.exceptions import RateLimitedError, ServiceUnavailableError

log = logging.getLogger(__name__)

# KEYS[1] = the counter. ARGV = limit, window in ms, unique id, now in ms
# (empty string = ask Redis, so every server agrees on the time).
# A request is counted only if it's allowed, so hammering while blocked
# doesn't extend the block. Returns {allowed (1/0), count after this call,
# ms until the oldest request leaves the window and a slot frees up}.
SLIDING_WINDOW = """
local key, limit, window = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2])
local member = ARGV[3]
local now = tonumber(ARGV[4])
if not now then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
local allowed = count < limit
if allowed then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, window)
  count = count + 1
end
local retry_ms = 0
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  retry_ms = tonumber(oldest[2]) + window - now
end
return {allowed and 1 or 0, count, retry_ms}
"""


@dataclass(frozen=True)
class Policy:
    name: str
    limit: int
    window_seconds: int
    fail_closed: bool = False  # True: refuse requests when Redis is down
    message: str = "Too many requests, please slow down"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int

    def headers(self) -> dict[str, str]:
        """Standard headers so well-behaved clients can pace themselves."""
        headers = {
            "RateLimit-Limit": str(self.limit),
            "RateLimit-Remaining": str(self.remaining),
        }
        if self.retry_after_seconds:
            headers["RateLimit-Reset"] = str(self.retry_after_seconds)
        return headers


def _policies() -> dict[str, Policy]:
    return {
        # One address trying many accounts (password spraying).
        "login_ip": Policy("login_ip", settings.login_ip_limit, 60),
        # Many guesses at one account, from anywhere (credential stuffing).
        # A successful sign-in clears the count.
        "login_attempts": Policy(
            "login_attempts",
            settings.login_failure_limit,
            settings.login_failure_window_seconds,
            message="Too many failed sign-ins for this account, try again later",
        ),
        # Bulk fake sign-ups.
        "register_ip": Policy("register_ip", settings.register_ip_limit, 3600),
        # Every parse is a paid LLM call: cap spend per user.
        "resume_parse": Policy(
            "resume_parse",
            settings.resume_parse_limit,
            3600,
            fail_closed=True,
            message="Resume parsing limit reached, try again later",
        ),
    }


class RateLimiter:
    def __init__(
        self,
        client: redis.Redis,
        *,
        enabled: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.client = client
        self.enabled = enabled
        self.clock = clock  # tests pass a fake clock; production asks Redis
        self.policies = _policies()
        self._script = client.register_script(SLIDING_WINDOW)

    def _run(self, policy: Policy, identity: str) -> Decision:
        if not self.enabled:
            return Decision(True, policy.limit, policy.limit, 0)
        now = "" if self.clock is None else str(int(self.clock() * 1000))
        try:
            allowed, count, retry_ms = self._script(
                keys=[f"rl:{policy.name}:{identity}"],
                args=[
                    policy.limit,
                    policy.window_seconds * 1000,
                    uuid.uuid4().hex,
                    now,
                ],
            )
        except redis.RedisError:
            if policy.fail_closed:
                log.error("rate limiter unavailable, refusing %s", policy.name)
                raise ServiceUnavailableError(
                    "This feature is temporarily unavailable, please retry later"
                ) from None
            log.warning("rate limiter unavailable, allowing %s", policy.name)
            return Decision(True, policy.limit, policy.limit, 0)
        retry_seconds = -(-int(retry_ms) // 1000)  # round up: never tell a client "0"
        return Decision(
            allowed=bool(allowed),
            limit=policy.limit,
            remaining=max(policy.limit - int(count), 0),
            retry_after_seconds=retry_seconds,
        )

    def hit(self, name: str, identity: str) -> Decision:
        """Count this request; raise 429 if the policy's limit is used up."""
        policy = self.policies[name]
        decision = self._run(policy, identity)
        if not decision.allowed:
            raise RateLimitedError(policy.message, decision)
        return decision

    def reset(self, name: str, identity: str) -> None:
        """Forget an identity's requests (after a successful sign-in)."""
        if not self.enabled:
            return
        try:
            self.client.delete(f"rl:{name}:{identity}")
        except redis.RedisError:
            pass


def client_ip(request: Request) -> str:
    """The caller's address. Behind a proxy, uvicorn rewrites this from
    X-Forwarded-For, but only for proxies listed in --forwarded-allow-ips.
    Never read that header yourself: any client can put any address in it."""
    return request.client.host if request.client else "unknown"


def account_key(email: str) -> str:
    """Hash emails so Redis keys don't hold personal data."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


def get_rate_limiter() -> RateLimiter:
    """FastAPI dependency. Tests replace it with one backed by fake Redis."""
    return RateLimiter(_client(settings.redis_url), enabled=settings.rate_limit_enabled)
