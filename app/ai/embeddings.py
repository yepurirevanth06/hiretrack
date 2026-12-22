"""Text embeddings: turning text into a vector of numbers so that texts with
similar meaning end up close together.

"Python backend developer" and "FastAPI engineer" share no words, but their
vectors point in nearly the same direction. That's what makes semantic search
work. The model runs locally (no API key, no cost per call).
"""

import hashlib
import math
import re
import threading
from collections.abc import Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol

from app.core.config import settings

if TYPE_CHECKING:
    from app.core.cache import Cache

EMBEDDING_DIM = 384  # fixed by the model; the database column has the same size

# bge models retrieve better when short search queries get this instruction.
# Documents (job postings) are embedded without it.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


class Embedder(Protocol):
    model: str

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def job_text(title: str, location: str, description: str) -> str:
    """The text we embed for a job. Title first: it carries the most meaning."""
    return f"{title}\n{location}\n{description}"[:2000]


class FastEmbedder:
    """BAAI/bge-small-en-v1.5 through fastembed (ONNX Runtime, CPU only)."""

    def __init__(self, model: str) -> None:
        self.model = model
        self._engine = None
        self._lock = threading.Lock()

    def _get_engine(self):
        # Loading the model takes about a second (and downloads ~70 MB the first
        # time), so do it once, on first use, and never twice in parallel.
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    from fastembed import TextEmbedding

                    self._engine = TextEmbedding(model_name=self.model)
        return self._engine

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._get_engine().embed(list(texts))]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._get_engine().embed([QUERY_PREFIX + text]))).tolist()


class FakeEmbedder:
    """Deterministic stand-in for tests: no model download, instant.

    Uses "feature hashing": each word adds +1 or -1 to one of the 384 slots,
    then the vector is scaled to length 1. Texts that share words get similar
    vectors, which is enough to test ranking, but it knows nothing about
    meaning (it can't tell that "FastAPI" is related to "Python").
    """

    model = "fake-embedder"

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z0-9+#]+", text.lower()):
            digest = hashlib.md5(word.encode()).digest()
            slot = int.from_bytes(digest[:4], "big") % EMBEDDING_DIM
            vector[slot] += 1.0 if digest[4] % 2 == 0 else -1.0
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


@lru_cache
def _fastembedder(model: str) -> FastEmbedder:
    return FastEmbedder(model)


def get_embedder() -> Embedder:
    """FastAPI dependency. Tests override it with a FakeEmbedder."""
    if settings.embedding_provider == "fake":
        return FakeEmbedder()
    return _fastembedder(settings.embedding_model)


class CachedEmbedder:
    """Wraps an embedder so the vector for a search query is computed once per
    query text, then served from Redis. Popular searches ("python",
    "remote") repeat constantly, and embedding costs CPU every time."""

    def __init__(self, inner: Embedder, cache: "Cache") -> None:
        self.inner = inner
        self.cache = cache
        self.model = inner.model

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self.inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.strip().lower().encode()).hexdigest()
        vector, _ = self.cache.get_or_compute(
            f"emb:{self.model}:{digest}",
            settings.embedding_cache_ttl_seconds,
            lambda: self.inner.embed_query(text),
        )
        return vector
