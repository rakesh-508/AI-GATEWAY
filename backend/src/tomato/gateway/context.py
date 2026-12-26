"""RequestContext: the facts about ONE request that every step can read and add to.

    auth          who is calling (Step 2)
    failing       providers the chaos header says to treat as failing (Step 6)
    pii_redacted  what the PII guardrail hid, e.g. {"phone": 2, "email": 1} (Step 8)
    the rest      what happened: route, model, tokens, ₹, timings… filled in by ChatService (Step 9)

At the end of the request this becomes ONE trace (see tomato.traces.model.build_trace).
Like a delivery docket that travels with the order: each station writes its part on it.
"""

import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from tomato.gateway.auth import AuthContext
from tomato.gateway.providers.base import Usage


@dataclass
class RequestContext:
    auth: AuthContext
    failing: frozenset[str] = frozenset()
    pii_redacted: Counter = field(default_factory=Counter)

    # --- for the trace (Step 9) ---
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    t0: float = field(default_factory=time.perf_counter, repr=False)
    policy: str | None = None
    routed: bool = False
    model: str | None = None             # OUR model name that answered, e.g. "groq/gpt-oss-20b"
    provider: str | None = None
    attempts: list[str] = field(default_factory=list)  # ["groq/gpt-oss-20b=chaos", "gemini/flash-lite=ok"]
    usage: Usage = field(default_factory=Usage)
    cost_inr: Decimal = Decimal(0)
    provider_ms: float | None = None     # time spent waiting for providers (non-stream), successful calls only
    failed_wait_ms: float = 0.0          # time lost on provider calls that failed (timeouts, 5xx) before the answer
    first_chunk_ms: float | None = None  # time to the first chunk (stream)
    stream_overhead_ms: float | None = None  # stream: our time before the first chunk (= elapsed - provider's first chunk)
    schema: str | None = None            # "valid" / "repaired" (Step 8)
    cache_hit: bool = False              # Step 10
    cache_status: str | None = None      # "hit" / "miss" / "skip:<reason>", for the X-Tomato-Cache header
    cache_similarity: float | None = None
    cache_opt_out: bool = False          # the app sent X-Tomato-Cache: off
    no_fallback: bool = False            # the app sent X-Tomato-Fallback: off (evals: test ONE model only)
    embed_ms: float = 0.0                # time spent getting the question's embedding (a provider call)
    output_text: str = ""                # the answer, for a short REDACTED preview
    prompt_name: str | None = None       # registry prompt used (Step 11), e.g. "refund-decision"
    prompt_version: int | None = None
    session_id: str | None = None        # X-Tomato-Session: groups the calls of one agent conversation
    ab_arm: str | None = None            # Step 19: "control" / "variant" when an A/B experiment chose the model
    ab_model: str | None = None          # the arm's model, tried first
    shadowed: bool = False               # Step 20: a copy went to the team's shadow candidate

    timings: dict[str, float] = field(default_factory=dict)  # stage → ms, sent as the Server-Timing header
    _last_mark: float | None = field(default=None, repr=False)

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000

    def mark(self, stage: str) -> None:
        """Record how long the stage that just ended took (since the previous mark, or since arrival)."""
        now = time.perf_counter()
        self.timings[stage] = self.timings.get(stage, 0.0) + (now - (self._last_mark or self.t0)) * 1000
        self._last_mark = now

    def server_timing(self) -> str:
        """The standard Server-Timing header: browsers' dev tools draw it; the load test sums it per stage."""
        return ", ".join(f"{name};dur={ms:.1f}" for name, ms in self.timings.items())

    def add_call(self, usage: Usage, cost: Decimal, provider_ms: float | None = None) -> None:
        """Add one provider call to the totals (a JSON repair makes two calls)."""
        self.usage = Usage(self.usage.prompt_tokens + usage.prompt_tokens,
                           self.usage.completion_tokens + usage.completion_tokens)
        self.cost_inr += cost
        if provider_ms is not None:
            self.provider_ms = (self.provider_ms or 0) + provider_ms


class ArrivalTimeMiddleware:
    """Stamps the moment a request ARRIVES, before body parsing and auth, so latency and gateway
    overhead include everything we do, also any wait for a free DB connection.

    A raw ASGI middleware (not BaseHTTPMiddleware): it adds one dict write per request and doesn't
    wrap the response stream.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["t0"] = time.perf_counter()
        await self.app(scope, receive, send)


def arrival_time(request) -> float:
    return getattr(request.state, "t0", None) or time.perf_counter()
