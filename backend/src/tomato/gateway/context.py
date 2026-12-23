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
    provider_ms: float | None = None     # time spent waiting for providers (non-stream)
    first_chunk_ms: float | None = None  # time to the first chunk (stream)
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

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000

    def add_call(self, usage: Usage, cost: Decimal, provider_ms: float | None = None) -> None:
        """Add one provider call to the totals (a JSON repair makes two calls)."""
        self.usage = Usage(self.usage.prompt_tokens + usage.prompt_tokens,
                           self.usage.completion_tokens + usage.completion_tokens)
        self.cost_inr += cost
        if provider_ms is not None:
            self.provider_ms = (self.provider_ms or 0) + provider_ms
