"""Embeddings: turn a question into 768 numbers that capture its MEANING.

    "What is your refund policy?"           → [0.12, -0.03, …]  ┐ close together (similarity 0.979)
    "Can you tell me your refund policy?"   → [0.11, -0.02, …]  ┘
    "What is your cancellation policy?"     → [0.40,  0.18, …]    further away (0.919)

We use Gemini's gemini-embedding-001 with taskType SEMANTIC_SIMILARITY. That mode is made for
"are these two sentences the same question?". We measured it (23 Dec 2026): the default mode
scored "refund policy" vs "cancellation policy" (different questions) HIGHER than a true paraphrase,
so no threshold could separate them. With SEMANTIC_SIMILARITY, paraphrases score 0.98+, different
questions 0.92 or less.

Pattern: Strategy/Adapter again. The cache only knows the Embedder interface; tests use a fake.
"""

import math
from typing import Protocol

import httpx

GEMINI_EMBED_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent"
DIMENSIONS = 768


class Embedder(Protocol):
    name: str

    async def embed(self, text: str) -> list[float]: ...


def normalize(vector: list[float]) -> list[float]:
    """Scale to length 1, so cosine similarity is a plain dot product (and comparable across texts)."""
    length = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / length for x in vector]


class GeminiEmbedder:
    name = "gemini-embedding-001"

    def __init__(self, api_key: str, *, timeout_s: float = 2.0, http_client: httpx.AsyncClient | None = None):
        # Short timeout: the embedding is on the hot path. If it's slow, we skip the cache, not wait.
        self._client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=2.0))
        self._headers = {"x-goog-api-key": api_key}

    async def embed(self, text: str) -> list[float]:
        response = await self._client.post(GEMINI_EMBED_URL, headers=self._headers, json={
            "content": {"parts": [{"text": text}]},
            "taskType": "SEMANTIC_SIMILARITY",
            "outputDimensionality": DIMENSIONS,
        })
        response.raise_for_status()
        return normalize(response.json()["embedding"]["values"])

    async def aclose(self) -> None:
        await self._client.aclose()
