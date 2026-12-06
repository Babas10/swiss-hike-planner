"""Embeddings with Voyage AI (Anthropic's recommended embedding provider)."""

from __future__ import annotations

import voyageai

from hike_planner.config import EMBED_DIM, EMBED_MODEL

BATCH_SIZE = 128  # well under Voyage's 1000 texts / 320K tokens per request for voyage-4

_client: voyageai.Client | None = None


def _voyage() -> voyageai.Client:
    global _client
    if _client is None:
        _client = voyageai.Client()  # reads VOYAGE_API_KEY
    return _client


def embed_documents(texts: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH_SIZE):
        batch = texts[start : start + BATCH_SIZE]
        result = _voyage().embed(
            batch, model=EMBED_MODEL, input_type="document", output_dimension=EMBED_DIM
        )
        vectors.extend(result.embeddings)
    return vectors


def embed_query(text: str) -> list[float]:
    result = _voyage().embed(
        [text], model=EMBED_MODEL, input_type="query", output_dimension=EMBED_DIM
    )
    return result.embeddings[0]
