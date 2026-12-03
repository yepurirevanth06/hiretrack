import math
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from app.ai import embeddings
from app.ai.embeddings import (
    EMBEDDING_DIM,
    QUERY_PREFIX,
    FakeEmbedder,
    FastEmbedder,
    get_embedder,
    job_text,
)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_fake_vectors_have_the_right_size_and_unit_length() -> None:
    vector = FakeEmbedder().embed_query("Python backend engineer")

    assert len(vector) == EMBEDDING_DIM
    assert math.isclose(math.sqrt(sum(x * x for x in vector)), 1.0)


def test_fake_vectors_are_deterministic() -> None:
    first = FakeEmbedder().embed_documents(["Python APIs"])[0]
    second = FakeEmbedder().embed_documents(["Python APIs"])[0]

    assert first == second


def test_shared_words_mean_higher_similarity() -> None:
    fake = FakeEmbedder()
    query = fake.embed_query("python apis")

    close = cosine(query, fake.embed_query("build python apis"))
    far = cosine(query, fake.embed_query("react user interfaces"))

    assert close > far


def test_job_text_puts_the_title_first_and_is_capped() -> None:
    text = job_text("Backend Engineer", "Remote", "x" * 5000)

    assert text.startswith("Backend Engineer\nRemote\n")
    assert len(text) == 2000


class StubEngine:
    def __init__(self) -> None:
        self.seen: list[list[str]] = []

    def embed(self, texts: list[str]) -> Any:
        self.seen.append(texts)
        return (np.full(EMBEDDING_DIM, 0.5, dtype=np.float32) for _ in texts)


def test_fastembedder_adds_the_query_instruction_only_to_queries() -> None:
    embedder = FastEmbedder("BAAI/bge-small-en-v1.5")
    engine = StubEngine()
    embedder._engine = engine

    query = embedder.embed_query("python jobs")
    documents = embedder.embed_documents(["Job A", "Job B"])

    assert engine.seen == [[QUERY_PREFIX + "python jobs"], ["Job A", "Job B"]]
    assert isinstance(query, list) and len(query) == EMBEDDING_DIM
    assert len(documents) == 2


def test_the_model_is_loaded_once_and_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    loads: list[str] = []

    def fake_text_embedding(model_name: str) -> StubEngine:
        loads.append(model_name)
        return StubEngine()

    monkeypatch.setitem(
        __import__("sys").modules,
        "fastembed",
        SimpleNamespace(TextEmbedding=fake_text_embedding),
    )
    embedder = FastEmbedder("BAAI/bge-small-en-v1.5")
    assert loads == []  # nothing loaded at startup

    embedder.embed_query("a")
    embedder.embed_query("b")

    assert loads == ["BAAI/bge-small-en-v1.5"]


def test_get_embedder_respects_the_provider_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(embeddings.settings, "embedding_provider", "fake")
    assert isinstance(get_embedder(), FakeEmbedder)

    monkeypatch.setattr(embeddings.settings, "embedding_provider", "fastembed")
    first, second = get_embedder(), get_embedder()
    assert isinstance(first, FastEmbedder)
    assert first is second  # one model per process
