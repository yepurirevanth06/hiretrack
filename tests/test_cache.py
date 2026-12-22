import threading
import time
from collections.abc import Callable

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from app.ai.embeddings import CachedEmbedder, FakeEmbedder
from app.core.cache import Cache, get_cache
from app.main import app


@pytest.fixture
def cache() -> Cache:
    return app.dependency_overrides[get_cache]()


class CountingEmbedder(FakeEmbedder):
    calls = 0

    def embed_query(self, text: str) -> list[float]:
        CountingEmbedder.calls += 1
        return super().embed_query(text)


# --- the Cache class on its own -------------------------------------------


def test_a_miss_computes_and_a_hit_does_not() -> None:
    cache = Cache(fakeredis.FakeRedis())
    calls: list[int] = []

    def compute() -> dict:
        calls.append(1)
        return {"n": 1}

    first = cache.get_or_compute("k", 30, compute)
    second = cache.get_or_compute("k", 30, compute)

    assert first == ({"n": 1}, False)
    assert second == ({"n": 1}, True)
    assert len(calls) == 1


def test_invalidate_changes_every_key_in_the_namespace() -> None:
    cache = Cache(fakeredis.FakeRedis())
    before = cache.key("jobs", "list", 20)

    cache.invalidate("jobs")

    assert cache.key("jobs", "list", 20) != before
    assert cache.key("other", "x") == "other:g0:x"  # other namespaces untouched


def test_only_one_of_many_concurrent_misses_hits_the_database() -> None:
    """Stampede protection: 10 requests miss at once, 1 recomputes."""
    cache = Cache(fakeredis.FakeRedis())
    calls: list[int] = []

    def slow_compute() -> str:
        calls.append(1)
        time.sleep(0.1)
        return "value"

    results: list[tuple] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(cache.get_or_compute("hot", 30, slow_compute))
        )
        for _ in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert all(value == "value" for value, _ in results)


class BrokenRedis(fakeredis.FakeRedis):
    def __getattribute__(self, name: str):
        if name in {"get", "set", "incr", "delete", "ping"}:

            def fail(*args: object, **kwargs: object) -> None:
                raise redis.ConnectionError("redis is down")

            return fail
        return super().__getattribute__(name)


def test_a_broken_redis_means_a_miss_never_an_error() -> None:
    cache = Cache(BrokenRedis())

    assert cache.get_or_compute("k", 30, lambda: 42) == (42, False)
    cache.invalidate("jobs")  # doesn't raise
    assert cache.ping() is False


def test_a_disabled_cache_always_computes() -> None:
    cache = Cache(fakeredis.FakeRedis(), enabled=False)

    cache.get_or_compute("k", 30, lambda: 1)

    assert cache.get_or_compute("k", 30, lambda: 2) == (2, False)


def test_query_embeddings_are_computed_once() -> None:
    CountingEmbedder.calls = 0
    embedder = CachedEmbedder(CountingEmbedder(), Cache(fakeredis.FakeRedis()))

    first = embedder.embed_query("Python APIs")
    second = embedder.embed_query("  python apis ")  # same query, different spelling

    assert first == second
    assert CountingEmbedder.calls == 1


# --- through the API -------------------------------------------------------


def test_anonymous_job_lists_are_cached(client: TestClient, open_job: dict) -> None:
    first = client.get("/jobs")
    second = client.get("/jobs")

    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT"
    assert first.json() == second.json()


def test_a_new_job_shows_up_immediately(
    client: TestClient, recruiter: dict, make_job: Callable, open_job: dict
) -> None:
    client.get("/jobs")  # cache the list
    new = make_job(recruiter, title="Brand new job")

    response = client.get("/jobs")

    assert response.headers["x-cache"] == "MISS"  # invalidated by the create
    assert new["id"] in {job["id"] for job in response.json()["items"]}


def test_a_closed_job_disappears_immediately(
    client: TestClient, recruiter: dict, open_job: dict
) -> None:
    assert client.get(f"/jobs/{open_job['id']}").status_code == 200  # now cached
    client.post(f"/jobs/{open_job['id']}/close", headers=recruiter["headers"])

    assert client.get(f"/jobs/{open_job['id']}").status_code == 404
    assert open_job["id"] not in {j["id"] for j in client.get("/jobs").json()["items"]}


def test_logged_in_requests_are_never_cached(
    client: TestClient, recruiter: dict, make_job: Callable
) -> None:
    draft = make_job(recruiter, status="draft")
    params = {"company_id": recruiter["company_id"], "status": "draft"}

    own = client.get("/jobs", params=params, headers=recruiter["headers"])
    anonymous = client.get("/jobs", params=params)

    assert "x-cache" not in own.headers
    assert draft["id"] in {j["id"] for j in own.json()["items"]}
    assert draft["id"] not in {j["id"] for j in anonymous.json()["items"]}  # no leak


def test_search_results_are_cached(client: TestClient, open_job: dict) -> None:
    first = client.get("/jobs/search", params={"q": "python apis"})
    second = client.get("/jobs/search", params={"q": "python apis"})

    assert (first.headers["x-cache"], second.headers["x-cache"]) == ("MISS", "HIT")
    assert first.json() == second.json()


def test_a_missing_job_is_not_cached(client: TestClient) -> None:
    assert client.get("/jobs/999999999").status_code == 404
    assert client.get("/jobs/999999999").status_code == 404


def test_the_api_works_with_redis_down(client: TestClient, open_job: dict) -> None:
    app.dependency_overrides[get_cache] = lambda: Cache(BrokenRedis())

    response = client.get("/jobs")
    health = client.get("/health").json()

    assert response.status_code == 200
    assert open_job["id"] in {j["id"] for j in response.json()["items"]}
    assert health["cache"] == "unavailable"
    assert health["status"] == "ok"
