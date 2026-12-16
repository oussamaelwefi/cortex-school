"""Hybrid ranking for passages within a caller's authorized document set."""

import asyncio
import logging

import httpx
from pydantic import BaseModel, Field, FiniteFloat, StrictInt
from sqlalchemy import func, or_

from core.config import settings

logger = logging.getLogger(__name__)
BATCH_SIZE = 32


class Embedding(BaseModel):
    index: StrictInt
    embedding: list[FiniteFloat] = Field(min_length=1024, max_length=1024)


class Embeddings(BaseModel):
    data: list[Embedding]


async def embed(texts: list[str], *, timeout: float = 60) -> list[list[float] | None]:
    """Preserve positions across batches, including on partial provider outages."""
    vectors: list[list[float] | None] = [None] * len(texts)
    if not texts or not settings.llm.OPENROUTER_API_KEY:
        return vectors
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=15) as client:
            for start in range(0, len(texts), BATCH_SIZE):
                batch = texts[start:start + BATCH_SIZE]
                response = await client.post(
                    "https://openrouter.ai/api/v1/embeddings",
                    headers={"Authorization": f"Bearer {settings.llm.OPENROUTER_API_KEY}"},
                    json={
                        "model": "mistralai/mistral-embed-2312", "input": batch, "encoding_format": "float",
                        "provider": {"data_collection": "deny"},
                    },
                )
                response.raise_for_status()
                items = sorted(Embeddings.model_validate_json(response.content).data, key=lambda x: x.index)
                if [item.index for item in items] != list(range(len(batch))) or any(
                    not any(item.embedding) or max(map(abs, item.embedding)) > 1e10 for item in items
                ):
                    raise ValueError("Invalid embedding batch")
                vectors[start:start + len(batch)] = [item.embedding for item in items]
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        # Never log response bodies, which may contain school text.
        reason = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        logger.warning("OpenRouter embeddings unavailable (%s). Using full-text search.", reason)
    return vectors


async def embed_passages(passages) -> None:
    vectors = await embed([passage.excerpt for passage in passages])
    for passage, vector in zip(passages, vectors, strict=True):
        passage.embedding = vector


async def rank_passages(statement, passage, words: list[str], topic: str):
    query = func.websearch_to_tsquery("simple", " OR ".join(f'"{word}"' for word in words))
    match = passage.search_vector.bool_op("@@")(query)
    rank = func.ts_rank(passage.search_vector, query)
    (vector,) = await embed([topic], timeout=3)
    if vector is None:
        return statement.where(match).order_by(rank.desc())

    # Exact cosine avoids dropping results from small classes or page ranges.
    similarity = 1.0 - passage.embedding.cosine_distance(vector)
    threshold = settings.EMBEDDING_MIN_SIMILARITY
    score = rank + func.greatest(0.0, similarity - threshold)
    return statement.where(or_(match, similarity >= threshold)).order_by(score.desc())
