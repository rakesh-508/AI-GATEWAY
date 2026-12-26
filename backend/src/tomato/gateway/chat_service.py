"""ChatService: the steps of one chat request, separate from HTTP.

    0. checks   → rate limit, budget, guardrails... any one can stop the request (Chain of Responsibility)
    1. router   → an ordered list of candidate models (Step 5)
    2. fallback → try them in order, skipping chaos-failed and breaker-blocked providers,
                  with retries inside each provider call (Step 6)

Later steps add their work here: guardrails (8), traces (9), cache (10).
The endpoint stays small and only does HTTP.

SOLID: S (this class runs the request flow; FallbackRunner picks the next model; adapters talk to providers),
       D (it receives the router and fallback runner from outside, so tests can pass fakes).
"""

import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from decimal import Decimal

from tomato.gateway.context import RequestContext
from tomato.gateway.catalog import ModelInfo
from tomato.gateway.cache.policy import CacheKey, cache_key
from tomato.gateway.cache.semantic import CacheHit, Lookup, SemanticCache
from tomato.gateway.guardrails.schema import OutputSpec, answer_text, repair_messages
from tomato.gateway.limits.budget import UsageMeter
from tomato.gateway.limits.checks import PreCallCheck
from tomato.gateway.providers.base import ChatResult, ProviderError, Usage
from tomato.gateway.resilience.fallback import Attempt, FallbackRunner
from tomato.gateway.routing.router import RoutePlan, Router
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.gateway.prompts import PromptResolver, apply_prompt, parse_prompt_ref
from tomato.gateway.shadow import ShadowRunner
from tomato.shared.errors import InvalidRequestError, SchemaValidationError

PREVIEW_CHARS = 500


def _good_answer(body: dict) -> bool:
    """Only cache complete, non-empty answers (not cut off by max_tokens, not a refusal by filter)."""
    try:
        choice = body["choices"][0]
        return choice.get("finish_reason") == "stop" and bool((choice["message"].get("content") or "").strip())
    except (KeyError, IndexError, TypeError):
        return False


@dataclass(frozen=True)
class ChatOutcome:
    model: ModelInfo
    plan: RoutePlan
    result: ChatResult
    attempts: list[Attempt]
    cost_inr: Decimal = Decimal(0)
    schema: str | None = None  # None (no JSON asked), "valid", or "repaired"

    @property
    def fell_back(self) -> bool:
        return len(self.attempts) > 1


@dataclass
class StreamHandle:
    """A stream that has already started, and the facts we learn while it flows.

    usage fills in as chunks pass through. Step 7 (budgets) and Step 9 (traces) read it when the stream ends.
    """

    model: ModelInfo
    plan: RoutePlan
    provider: str
    attempts: list[Attempt]
    first_chunk_ms: float
    chunks: AsyncIterator[dict] | None = None
    usage: Usage = field(default_factory=Usage)

    @property
    def fell_back(self) -> bool:
        return len(self.attempts) > 1


class ChatService:
    def __init__(
        self,
        router: Router,
        fallback: FallbackRunner,
        checks: list[PreCallCheck] | None = None,
        meter: UsageMeter | None = None,
        cache: SemanticCache | None = None,
        prompts: PromptResolver | None = None,
        shadow: ShadowRunner | None = None,
    ):
        self._router = router
        self._fallback = fallback
        self._checks = checks or []
        self._meter = meter
        self._cache = cache
        self._prompts = prompts
        self._shadow = shadow

    async def _run_checks(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        # 0. A registry prompt becomes real messages FIRST, so every check (blocked topics, PII),
        #    the cache key and the trace see exactly what the model will see.
        ctx.mark("auth")  # arrival → here: body parsing + API key lookup
        if request.prompt:
            await self._apply_prompt(request, ctx)
            ctx.mark("prompt")
        for check in self._checks:
            await check.check(request, ctx)
            ctx.mark(getattr(check, "stage", type(check).__name__.removesuffix("Check").lower()))

    def _assign_ab_arm(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        """Step 19: if the team runs an A/B experiment and the GATEWAY picks the model ("auto" or unknown),
        choose the arm. Before the cache lookup, so the two arms never share cached answers."""
        experiment = ctx.auth.ab_test
        if experiment is None or self._router.catalog.get(request.model) is not None:
            return  # no experiment, or the app named a model on purpose
        unit = ctx.session_id or getattr(request, "user", None)  # sticky per user / conversation
        ctx.ab_arm = experiment.arm_for(str(unit) if unit else None)
        ctx.ab_model = experiment.model_for(ctx.ab_arm)

    async def complete(self, request: ChatCompletionRequest, ctx: RequestContext) -> ChatOutcome:
        await self._run_checks(request, ctx)
        self._assign_ab_arm(request, ctx)
        plan = self._plan(request, ctx)
        key, lookup = await self._cache_lookup(request, ctx)
        if lookup and lookup.hit:
            return self._from_cache(lookup.hit, plan, request, ctx)  # no LLM call, ₹0
        payload = request.provider_payload()
        model, result, attempts = await self._fallback.chat(plan.candidates, payload, ctx.failing)
        cost = model.cost_inr(result.usage)  # the price of the model that REALLY answered
        await self._charge(ctx, cost, result.usage, result.latency_ms)

        spec = OutputSpec.from_request(getattr(request, "response_format", None))
        schema = None
        if spec is not None:
            problem = spec.problem(answer_text(result.body))
            schema = "valid"
            if problem:
                # One repair try, same model first (it knows the task), then the usual fallbacks.
                retry = {**payload, "messages": repair_messages(payload["messages"], answer_text(result.body), problem)}
                order = [model] + [m for m in plan.candidates if m.name != model.name]
                model, result, more = await self._fallback.chat(order, retry, ctx.failing)
                attempts += more
                repair_cost = model.cost_inr(result.usage)
                await self._charge(ctx, repair_cost, result.usage, result.latency_ms)  # both tries are paid for
                cost += repair_cost
                problem = spec.problem(answer_text(result.body))
                if problem:
                    self._note_answer(ctx, model, result.provider, attempts, "invalid", answer_text(result.body))
                    raise SchemaValidationError(f"The model's answer did not match the requested JSON format after one repair try. {problem}")
                schema = "repaired"
        self._note_answer(ctx, model, result.provider, attempts, schema, answer_text(result.body))
        if key and lookup and _good_answer(result.body):
            self._cache.store_later(ctx.auth.team_id, key, lookup, model.name, result.body, ctx.auth.cache_ttl_s)
        if self._shadow is not None:  # G3: maybe copy this request to the team's candidate model, in the background
            ctx.shadowed = self._shadow.maybe_shadow(ctx, payload, model)
        return ChatOutcome(model=model, plan=plan, result=result, attempts=attempts, cost_inr=cost, schema=schema)

    async def _cache_lookup(self, request: ChatCompletionRequest, ctx: RequestContext) -> tuple[CacheKey | None, Lookup | None]:
        if self._cache is None or not ctx.auth.cache_enabled:
            ctx.cache_status = "skip:disabled"
            return None, None
        key, reason = cache_key(request, ctx, opt_out=ctx.cache_opt_out)
        if key is None:
            ctx.cache_status = f"skip:{reason}"
            await self._cache.count(ctx.auth.team_id, "skips")
            return None, None
        lookup = await self._cache.lookup(ctx.auth.team_id, key, ctx.auth.cache_threshold)
        ctx.embed_ms = lookup.embed_ms
        ctx.cache_status = "hit" if lookup.hit else "miss"
        await self._cache.count(ctx.auth.team_id, "hits" if lookup.hit else "misses")
        return key, lookup

    def _from_cache(self, hit: CacheHit, plan: RoutePlan, request: ChatCompletionRequest, ctx: RequestContext) -> ChatOutcome:
        model = self._router.catalog.get(hit.model) or plan.candidates[0]
        body = {**hit.response, "id": f"chatcmpl-cache-{uuid.uuid4().hex[:12]}", "created": int(time.time()),
                # no provider tokens were used: accounting stays equal to what providers really billed
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        result = ChatResult(provider="cache", model=hit.model, body=body, usage=Usage(), latency_ms=0.0)
        ctx.cache_hit, ctx.cache_similarity, ctx.provider_ms = True, hit.similarity, 0.0
        # Only checked answers are stored, with response_format in the key. Checking again costs nothing and keeps the label true.
        spec = OutputSpec.from_request(getattr(request, "response_format", None))
        schema = "valid" if spec is not None and spec.problem(answer_text(body)) is None else None
        self._note_answer(ctx, model, "cache", [], schema, answer_text(body))
        return ChatOutcome(model=model, plan=plan, result=result, attempts=[], cost_inr=Decimal(0), schema=schema)

    async def open_stream(self, request: ChatCompletionRequest, ctx: RequestContext) -> StreamHandle:
        """Returns once a model has sent its FIRST chunk.

        Before that point we can still fall back to another model, and errors are still normal HTTP errors.
        After it, the "200 OK" goes out and we're committed to this model.
        """
        await self._run_checks(request, ctx)
        self._assign_ab_arm(request, ctx)
        plan = self._plan(request, ctx)
        ctx.mark("route")
        start = await self._fallback.open_stream(plan.candidates, request.provider_payload(), ctx.failing)
        ctx.mark("provider_first_chunk")
        handle = StreamHandle(
            model=start.model, plan=plan, provider=start.provider,
            attempts=start.attempts, first_chunk_ms=start.first_chunk_ms,
        )
        self._note_answer(ctx, start.model, start.provider, start.attempts, None, "")
        ctx.first_chunk_ms = start.first_chunk_ms
        # Our own share of the time-to-first-chunk: auth, limits, guardrails, routing (G2 load test).
        ctx.stream_overhead_ms = max(0.0, ctx.elapsed_ms() - start.first_chunk_ms - ctx.failed_wait_ms - ctx.embed_ms)
        handle.chunks = self._watch(handle, ctx, start.first_chunk, start.rest)
        return handle

    async def _watch(self, handle: StreamHandle, ctx: RequestContext, first: dict | None, rest: AsyncIterator[dict]):
        """Pass every chunk on unchanged, note the token usage as it goes by, and charge at the end."""
        try:
            if first is not None:
                self._note_chunk(handle, ctx, first)
                yield first
            async for chunk in rest:
                self._note_chunk(handle, ctx, chunk)
                yield chunk
        except ProviderError:
            self._fallback.report_mid_stream_failure(handle.provider)
            raise
        finally:
            # Runs when the stream ends: normally, on error, or if the app disconnects.
            # We charge whatever usage the provider reported, so a broken stream is still paid for.
            await self._charge(ctx, handle.model.cost_inr(handle.usage), handle.usage)

    async def _apply_prompt(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        name, version, variables = parse_prompt_ref(request.prompt)
        if self._prompts is None:
            raise InvalidRequestError("The prompt registry is not available.", code="prompt_registry_unavailable")
        resolved = await self._prompts.resolve(ctx.auth.team_id, name, version)
        apply_prompt(resolved, variables, request)
        ctx.prompt_name, ctx.prompt_version = resolved.name, resolved.version

    def _plan(self, request: ChatCompletionRequest, ctx: RequestContext) -> RoutePlan:
        plan = self._router.plan(request.model, team_policy=ctx.auth.routing_policy)
        if ctx.ab_model:  # the A/B arm's model first; the policy's order stays as the fallback
            first = [m for m in plan.candidates if m.name == ctx.ab_model]
            plan = replace(plan, candidates=first + [m for m in plan.candidates if m.name != ctx.ab_model])
        if ctx.no_fallback:  # only the first choice: if it fails, the caller hears about it
            plan = replace(plan, candidates=plan.candidates[:1])
        ctx.policy, ctx.routed = plan.policy, plan.routed
        return plan

    async def _charge(self, ctx: RequestContext, cost: Decimal, usage: Usage, provider_ms: float | None = None) -> None:
        ctx.add_call(usage, cost, provider_ms)  # for the trace
        if self._meter is not None:
            await self._meter.charge(ctx.auth.team_id, cost, usage.total_tokens)

    @staticmethod
    def _note_answer(ctx: RequestContext, model: ModelInfo, provider: str, attempts: list[Attempt],
                     schema: str | None, text: str | None) -> None:
        ctx.model, ctx.provider, ctx.schema = model.name, provider, schema
        ctx.attempts = [str(a) for a in attempts]
        ctx.failed_wait_ms = sum(a.failed_wait_ms for a in attempts)
        ctx.output_text = text or ""

    @staticmethod
    def _note_chunk(handle: StreamHandle, ctx: RequestContext, chunk: dict) -> None:
        usage = chunk.get("usage")
        if usage:
            handle.usage = Usage.from_openai(usage)  # keep the LATEST value (Gemini sends running totals)
        if len(ctx.output_text) < PREVIEW_CHARS:  # keep the start of the answer for the trace preview
            for choice in chunk.get("choices") or []:
                ctx.output_text += (choice.get("delta") or {}).get("content") or ""
