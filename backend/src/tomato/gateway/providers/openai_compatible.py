"""Shared adapter for providers that speak the OpenAI format (Groq and Gemini both do).

Pattern: Template Method. chat() fixes the steps, always in this order:
    1. _prepare_payload   → build the request body for this provider
    2. send it (HTTP POST)
    3. _error_from_response, on failure → turn the provider's error into a ProviderError
    4. _parse_usage       → read the token counts
Subclasses (GroqProvider, GeminiProvider) override only the small steps where their provider differs.

stream() follows the same steps, but reads the answer piece by piece (Server-Sent Events).
"""

import json
import time
from collections.abc import AsyncIterator

import httpx

from tomato.gateway.providers.base import ChatResult, LLMProvider, ProviderError, Usage

class OpenAICompatibleProvider(LLMProvider):
    def __init__(
        self, *, name: str, base_url: str, api_key: str,
        timeout_s: float = 60.0, http_client: httpx.AsyncClient | None = None,
    ):
        self.name = name
        # One HTTP client per provider, reused for every request. It keeps connections open
        # (keep-alive), which saves the TLS handshake (~100 ms) on each call.
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            # connect fast-fail at 5 s; "read" = max wait for the provider (setting PROVIDER_TIMEOUT_S)
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            # Keep up to 100 idle connections ready. httpx's default keeps 20, so a burst of 50 streams
            # opened 30 NEW connections (a TLS handshake each, ~100 ms) every time. Found by the load test.
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
        )

    async def chat(self, payload: dict, model: str) -> ChatResult:
        body = self._prepare_payload(payload, model)
        started = time.perf_counter()
        try:
            response = await self._client.post("/chat/completions", json=body)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "Request timed out", status_code=None, retryable=True, kind="timeout") from exc
        except httpx.TransportError as exc:
            raise ProviderError(self.name, f"Network error: {exc}", status_code=None, retryable=True, kind="network") from exc
        latency_ms = (time.perf_counter() - started) * 1000

        if response.status_code >= 400:
            raise self._error_from_response(response)

        data = response.json()
        return ChatResult(provider=self.name, model=model, body=data, usage=self._parse_usage(data), latency_ms=latency_ms)

    async def stream(self, payload: dict, model: str) -> AsyncIterator[dict]:
        body = self._prepare_payload(payload, model)
        body["stream"] = True
        # Always ask for token usage at the end of the stream. Gemini leaves it out otherwise,
        # and budgets (Step 7) can't charge a request with no token count.
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}

        try:
            async with self._client.stream("POST", "/chat/completions", json=body) as response:
                if response.status_code >= 400:
                    await response.aread()  # read the error body, so we can show the provider's message
                    raise self._error_from_response(response)

                # SSE format: lines like  "data: {...json...}"  and a final  "data: [DONE]"
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue  # blank lines separate events; ": ..." lines are comments/keep-alives
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        return
                    yield json.loads(data)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "Stream timed out", status_code=None, retryable=True, kind="timeout") from exc
        except httpx.TransportError as exc:
            raise ProviderError(self.name, f"Network error: {exc}", status_code=None, retryable=True, kind="network") from exc

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- steps subclasses may override ----

    def _prepare_payload(self, payload: dict, model: str) -> dict:
        body = {key: value for key, value in payload.items() if value is not None}
        body["model"] = model
        body["stream"] = False  # streaming comes in Step 4
        return body

    def _error_from_response(self, response: httpx.Response) -> ProviderError:
        status = response.status_code
        if status == 429:
            kind, retryable = "rate_limited", True
        elif status >= 500:
            kind, retryable = "server_error", True
        else:
            kind, retryable = "bad_request", False
        return ProviderError(self.name, self._error_message(response), status_code=status, retryable=retryable, kind=kind)

    def _error_message(self, response: httpx.Response) -> str:
        """Standard OpenAI error body: {"error": {"message": "..."}}."""
        try:
            return response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            return response.text[:300] or f"HTTP {response.status_code}"

    @staticmethod
    def _parse_usage(data: dict) -> Usage:
        return Usage.from_openai(data.get("usage"))
