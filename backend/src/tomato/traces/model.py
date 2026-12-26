"""One trace = one request: who, which route, which model, tokens, ₹, latency, cache, fallback.

The trace is built from the RequestContext at the very end of a request, as a plain dict,
so it can travel as JSON through Redis and land in Postgres unchanged.

PII rule: every piece of text in a trace goes through the PII redactor AGAIN here, even
if the guardrail already ran. A request stopped early (rate limit, blocked topic) never
reached the guardrail, and this way no code path can put a raw phone number in the trace store.
"""

from typing import Any

from tomato.gateway.context import RequestContext
from tomato.gateway.guardrails.pii import PiiRedactor

PREVIEW_CHARS = 500
_redactor = PiiRedactor()


def _last_message_text(messages: list[dict[str, Any]]) -> str:
    if not messages:
        return ""
    content = messages[-1].get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def safe_preview(text: str) -> str:
    return _redactor.redact_text(text[:PREVIEW_CHARS * 2])[0][:PREVIEW_CHARS]


def build_trace(ctx: RequestContext, *, endpoint: str, requested_model: str, stream: bool,
                messages: list[dict[str, Any]], status_code: int, error_code: str | None = None,
                error_message: str | None = None) -> dict[str, Any]:
    latency_ms = ctx.elapsed_ms()
    provider_ms = ctx.provider_ms
    if provider_ms is not None:
        provider_ms += ctx.failed_wait_ms  # waiting for a provider that failed is still the provider's time
        overhead_ms = max(0.0, latency_ms - provider_ms - ctx.embed_ms)
    else:
        overhead_ms = ctx.stream_overhead_ms  # streams: our time before the first chunk; None if it never started
    return {
        "id": ctx.request_id,
        "created_at": ctx.started_at.isoformat(),
        "team_id": str(ctx.auth.team_id) if ctx.auth.team_id else None,
        "team_name": ctx.auth.team_name,
        "api_key_id": str(ctx.auth.api_key_id) if ctx.auth.api_key_id else None,
        "endpoint": endpoint,
        "requested_model": requested_model,
        "policy": ctx.policy,
        "routed": ctx.routed,
        "model": ctx.model,
        "provider": ctx.provider,
        "stream": stream,
        "status_code": status_code,
        "error_code": error_code,
        "error_message": safe_preview(error_message) if error_message else None,
        "prompt_tokens": ctx.usage.prompt_tokens,
        "completion_tokens": ctx.usage.completion_tokens,
        "total_tokens": ctx.usage.total_tokens,
        "cost_inr": str(ctx.cost_inr),  # a string, so the exact decimal survives JSON
        "latency_ms": round(latency_ms, 2),
        "provider_ms": round(provider_ms, 2) if provider_ms is not None else None,
        # gateway overhead = our own time (G2 load test). Not counted: provider calls, including the
        # cache's embedding call. For streams: our time before the first chunk.
        "overhead_ms": round(overhead_ms, 2) if overhead_ms is not None else None,
        "first_chunk_ms": round(ctx.first_chunk_ms, 2) if ctx.first_chunk_ms is not None else None,
        "cache_hit": ctx.cache_hit,
        "fallback": len(ctx.attempts) > 1,
        "attempts": ctx.attempts,
        "pii_redacted": dict(ctx.pii_redacted),
        "schema_status": ctx.schema,
        "prompt_name": ctx.prompt_name,
        "prompt_version": ctx.prompt_version,
        "session_id": ctx.session_id,
        "ab_test_id": str(ctx.auth.ab_test.id) if ctx.ab_arm and ctx.auth.ab_test else None,
        "ab_arm": ctx.ab_arm,
        "input_preview": safe_preview(_last_message_text(messages)),
        "output_preview": safe_preview(ctx.output_text),
    }
