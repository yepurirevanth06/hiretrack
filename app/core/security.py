import hashlib
import os
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import jwt
from pwdlib import PasswordHash

from app.core.config import settings
from app.core.exceptions import OverloadedError, UnauthorizedError

password_hasher = PasswordHash.recommended()

# Used when the email doesn't exist, so a failed login takes the same time
# whether or not the account exists (prevents discovering emails by timing).
_DUMMY_HASH = password_hasher.hash("dummy-password-for-timing")


# A bulkhead: a fixed number of slots for password hashing. Without it, a
# burst of sign-ins takes every CPU core and the whole API slows down; with
# it, sign-ins queue (or get a quick 503) while everything else keeps working.
def hash_slots_per_worker(cpus: int | None, workers: int) -> int:
    """Half the cores hash passwords, split across worker processes: with 8
    workers each taking "half the cores", 10 cores would be asked to run 40
    hashes at once and every other request would starve."""
    return max(1, (cpus or 2) // 2 // max(workers, 1))


_hash_slots = threading.BoundedSemaphore(
    settings.password_hash_concurrency
    or hash_slots_per_worker(os.cpu_count(), settings.web_concurrency)
)


def _limited[T](work: Callable[[], T]) -> T:
    if not _hash_slots.acquire(timeout=settings.password_hash_wait_seconds):
        raise OverloadedError("Too many sign-ins right now, please retry in a moment")
    try:
        return work()
    finally:
        _hash_slots.release()


def hash_password(password: str) -> str:
    return _limited(lambda: password_hasher.hash(password))


def verify_password(password: str, hashed: str | None) -> bool:
    if hashed is None:
        _limited(lambda: password_hasher.verify(password, _DUMMY_HASH))
        return False
    return _limited(lambda: password_hasher.verify(password, hashed))


def create_access_token(
    user_id: int, role: str, *, expires_minutes: int | None = None
) -> str:
    now = datetime.now(UTC)
    minutes = (
        settings.access_token_minutes if expires_minutes is None else expires_minutes
    )
    payload = {
        "sub": str(user_id),
        "role": role,
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> int:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub"]},
        )
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Invalid or expired token") from exc

    if payload.get("type") != "access":
        raise UnauthorizedError("Invalid or expired token")
    return int(payload["sub"])


def generate_refresh_token() -> str:
    """A random, unguessable string (256 bits). It is not a JWT: it only means
    something because the server keeps a record of it."""
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> str:
    """SHA-256 is enough here (unlike passwords) because the token is already
    long and random, so it can't be guessed by brute force. A fast hash also
    lets us look the token up by its hash."""
    return hashlib.sha256(token.encode()).hexdigest()
