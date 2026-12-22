import threading
from collections.abc import Callable, Iterator
from typing import Any

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from app.ai.fake import FakeLLM
from app.ai.llm import get_llm
from app.core import security
from app.core.exceptions import RateLimitedError, ServiceUnavailableError
from app.core.rate_limit import Policy, RateLimiter, get_rate_limiter
from app.main import app
from tests.conftest import TEST_PASSWORD
from tests.test_resume_parsing import RESUME_TEXT


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class BrokenRedis(fakeredis.FakeRedis):
    """Every command fails, like a Redis server that has gone away."""

    def execute_command(self, *args: object, **kwargs: object) -> object:
        raise redis.ConnectionError("redis is down")


def limiter_with(policy: Policy, clock: Clock | None = None) -> RateLimiter:
    limiter = RateLimiter(fakeredis.FakeRedis(), clock=clock)
    limiter.policies = {policy.name: policy}
    return limiter


# --- The algorithm --------------------------------------------------------


def test_allows_up_to_the_limit_then_refuses_with_retry_after() -> None:
    clock = Clock()
    limiter = limiter_with(Policy("p", limit=3, window_seconds=60), clock)

    remaining = [limiter.hit("p", "alice").remaining for _ in range(3)]
    assert remaining == [2, 1, 0]

    clock.now += 10
    with pytest.raises(RateLimitedError) as refused:
        limiter.hit("p", "alice")
    # The first request was 10 s ago, so a slot frees up in 50 s.
    assert refused.value.decision.retry_after_seconds == 50


def test_the_window_slides_instead_of_resetting_on_the_minute() -> None:
    """A fixed window resets at :00, so 3 requests at :59 and 3 more at :00 all
    get in. A sliding window still counts the :59 ones a second later."""
    clock = Clock()
    limiter = limiter_with(Policy("p", limit=3, window_seconds=60), clock)
    for _ in range(3):
        limiter.hit("p", "alice")

    clock.now += 1
    with pytest.raises(RateLimitedError):
        limiter.hit("p", "alice")

    clock.now += 60  # now the first three have left the window
    assert limiter.hit("p", "alice").allowed


def test_refused_requests_do_not_use_up_the_budget() -> None:
    clock = Clock()
    limiter = limiter_with(Policy("p", limit=2, window_seconds=60), clock)
    limiter.hit("p", "alice")
    limiter.hit("p", "alice")
    for _ in range(50):  # hammering while blocked doesn't extend the block
        with pytest.raises(RateLimitedError):
            limiter.hit("p", "alice")

    clock.now += 61
    assert limiter.hit("p", "alice").allowed


def test_each_identity_has_its_own_budget() -> None:
    limiter = limiter_with(Policy("p", limit=1, window_seconds=60))
    limiter.hit("p", "alice")
    assert limiter.hit("p", "bob").allowed


def test_concurrent_requests_never_exceed_the_limit() -> None:
    """Without an atomic script, 'count then add' lets two requests both read
    4 of 5 and both get in. 30 threads at once must still let exactly 5 in."""
    limiter = limiter_with(Policy("p", limit=5, window_seconds=60))
    allowed: list[bool] = []
    start = threading.Barrier(30)

    def call() -> None:
        start.wait()
        try:
            limiter.hit("p", "alice")
            allowed.append(True)
        except RateLimitedError:
            allowed.append(False)

    threads = [threading.Thread(target=call) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert allowed.count(True) == 5


def test_reset_gives_the_budget_back() -> None:
    limiter = limiter_with(Policy("p", limit=2, window_seconds=60))
    limiter.hit("p", "alice")
    limiter.hit("p", "alice")
    limiter.reset("p", "alice")
    assert limiter.hit("p", "alice").remaining == 1


def test_retry_after_is_never_zero() -> None:
    clock = Clock()
    limiter = limiter_with(Policy("p", limit=1, window_seconds=1), clock)
    limiter.hit("p", "alice")
    clock.now += 0.9
    with pytest.raises(RateLimitedError) as refused:
        limiter.hit("p", "alice")
    assert refused.value.decision.retry_after_seconds == 1  # 0.1 s rounds up


def test_disabled_limiter_allows_everything() -> None:
    limiter = RateLimiter(fakeredis.FakeRedis(), enabled=False)
    for _ in range(100):
        limiter.hit("login_ip", "1.2.3.4")


def test_reset_when_redis_is_down_or_disabled_does_nothing() -> None:
    RateLimiter(BrokenRedis()).reset("login_attempts", "alice")
    RateLimiter(BrokenRedis(), enabled=False).reset("login_attempts", "alice")


def test_redis_down_fails_open_or_closed_per_policy() -> None:
    limiter = RateLimiter(BrokenRedis())
    limiter.policies = {
        "open": Policy("open", 1, 60),
        "closed": Policy("closed", 1, 60, fail_closed=True),
    }
    for _ in range(5):
        limiter.hit("open", "alice")  # login keeps working
    with pytest.raises(ServiceUnavailableError):
        limiter.hit("closed", "alice")  # paid AI calls stop


# --- Login: brute force and credential stuffing ---------------------------


def login(client: TestClient, email: str, password: str):
    return client.post("/auth/token", data={"username": email, "password": password})


def test_account_locks_after_five_failures_even_for_the_right_password(
    client: TestClient, candidate: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    email = "x@example.com"
    for _ in range(5):
        assert login(client, email, "wrong-guess").status_code == 401

    calls = []
    real_verify = security.verify_password
    monkeypatch.setattr(
        "app.services.auth_service.verify_password",
        lambda *a: calls.append(1) or real_verify(*a),
    )
    response = login(client, email, TEST_PASSWORD)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"
    assert 0 < int(response.headers["Retry-After"]) <= 900
    assert calls == []  # refused before spending any Argon2 time


def test_email_case_does_not_give_extra_guesses(
    client: TestClient, candidate: dict[str, Any]
) -> None:
    for email in [
        "x@example.com",
        "X@example.com",
        "x@EXAMPLE.com",
        " x@example.com",
        "X@X",
    ]:
        login(client, email, "wrong-guess")
    assert login(client, "x@example.com", "wrong-guess").status_code == 401  # 4 so far
    assert login(client, "x@example.com", TEST_PASSWORD).status_code == 429


def test_a_successful_login_clears_the_failures(
    client: TestClient, candidate: dict[str, Any]
) -> None:
    for _ in range(4):
        login(client, "x@example.com", "typo")
    assert login(client, "x@example.com", TEST_PASSWORD).status_code == 200
    for _ in range(4):
        assert login(client, "x@example.com", "typo").status_code == 401


def test_unknown_emails_lock_the_same_way(client: TestClient) -> None:
    """If only real accounts got locked, a 429 would reveal which emails exist."""
    for _ in range(5):
        assert login(client, "nobody@example.com", "guess").status_code == 401
    assert login(client, "nobody@example.com", "guess").status_code == 429


def test_one_address_trying_many_accounts_is_limited(client: TestClient) -> None:
    """Password spraying: one common password against many accounts. No single
    account fails 5 times, so the per-address limit is what stops it."""
    codes = [
        login(client, f"user{i}@example.com", "Summer2026!").status_code
        for i in range(21)
    ]
    assert codes[:20] == [401] * 20
    assert codes[20] == 429


def test_login_still_works_when_redis_is_down(
    client: TestClient, candidate: dict[str, Any]
) -> None:
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(BrokenRedis())
    assert login(client, "x@example.com", TEST_PASSWORD).status_code == 200


# --- Registration and AI spend ---------------------------------------------


def test_bulk_sign_ups_from_one_address_are_limited(client: TestClient) -> None:
    def register(i: int):
        return client.post(
            "/auth/register/candidate",
            json={
                "email": f"bot{i}@example.com",
                "password": TEST_PASSWORD,
                "full_name": "Bot",
            },
        )

    assert [register(i).status_code for i in range(10)] == [201] * 10
    assert register(10).status_code == 429


@pytest.fixture
def llm() -> Iterator[FakeLLM]:
    fake = FakeLLM()
    app.dependency_overrides[get_llm] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_llm, None)


def parse(client: TestClient, user: dict[str, Any], resume_id: int, n: int):
    return client.post(
        f"/me/resumes/{resume_id}/parse",
        files={
            "file": (
                "resume.txt",
                (RESUME_TEXT + f"Version {n}\n").encode(),
                "text/plain",
            )
        },
        headers=user["headers"],
    )


def test_ai_parsing_is_capped_per_user_per_hour(
    client: TestClient,
    llm: FakeLLM,
    make_candidate: Callable[..., dict[str, Any]],
    make_resume: Callable[..., dict[str, Any]],
) -> None:
    alice, bob = make_candidate("alice"), make_candidate("bob")
    resume = make_resume(alice)

    remaining = []
    for n in range(10):
        response = parse(client, alice, resume["id"], n)
        assert response.status_code == 200, response.text
        remaining.append(int(response.headers["RateLimit-Remaining"]))
    assert remaining == list(range(9, -1, -1))

    refused = parse(client, alice, resume["id"], 10)
    assert refused.status_code == 429
    assert refused.headers["RateLimit-Remaining"] == "0"
    assert int(refused.headers["Retry-After"]) > 0

    # Alice's limit is hers alone.
    assert parse(client, bob, make_resume(bob)["id"], 0).status_code == 200


def test_ai_parsing_stops_when_the_limiter_is_down(
    client: TestClient,
    llm: FakeLLM,
    candidate: dict[str, Any],
    make_resume: Callable[..., dict[str, Any]],
) -> None:
    resume = make_resume(candidate)
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(BrokenRedis())

    response = parse(client, candidate, resume["id"], 0)

    assert response.status_code == 503
    assert llm.calls == 0  # fail closed: no unmetered spend
