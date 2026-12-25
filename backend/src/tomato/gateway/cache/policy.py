"""What may be cached, and what "the same question" means.

A cached answer is only safe if EVERYTHING that shaped the answer is the same. So we split a request:

    context  = model asked for + team policy + every earlier message (system prompt, history) + settings
               (response_format, max_tokens, temperature…) → must match EXACTLY (a hash)
    question = the LAST user message → may match by MEANING (embeddings), above the threshold

Never cached (we'd risk a wrong answer):
    stream                 the answer is sent in chunks; we cache full answers only
    tools / tool messages  the answer depends on live data or triggers actions
    PII was redacted       a personal question: two users' "[PHONE_1]" are different people
    temperature >= 1, n>1  the app asked for variety
    X-Tomato-Cache: off    the app opted out for this request
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from tomato.gateway.context import RequestContext
from tomato.gateway.schemas import ChatCompletionRequest

_IGNORED = {"messages", "stream", "stream_options", "user", "metadata"}  # don't change the answer


@dataclass(frozen=True)
class CacheKey:
    context_hash: str
    question: str       # normalized last user message
    numbers: list[str]  # digits in the question: "order 1042" vs "order 1043" must NOT match

    @property
    def exact_id(self) -> str:
        return hashlib.sha256(f"{self.context_hash}|{self.question.lower()}".encode()).hexdigest()


def numbers_in(text: str) -> list[str]:
    return sorted(re.findall(r"\d+", text))


def _text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(p, dict) and p.get("type") == "text" for p in content):
        return " ".join(p.get("text", "") for p in content)
    return None  # images etc.: not cacheable by text


def cache_key(request: ChatCompletionRequest, ctx: RequestContext, opt_out: bool = False) -> tuple[CacheKey | None, str]:
    """(key, "") if cacheable, else (None, reason)."""
    payload = request.provider_payload()
    if opt_out:
        return None, "off"
    if request.stream:
        return None, "stream"
    if payload.get("tools") or payload.get("functions") or any(
            m.get("role") in ("tool", "function") or m.get("tool_calls") for m in request.messages):
        return None, "tools"
    if ctx.pii_redacted:
        return None, "personal"
    if (payload.get("temperature") or 0) >= 1 or (payload.get("n") or 1) > 1:
        return None, "random"
    last = request.messages[-1]
    question = _text(last.get("content")) if last.get("role") == "user" else None
    if not question or not question.strip():
        return None, "no_question"

    context = {
        "model": request.model,
        # "auto" means "the team's policy": a best_quality team must not get a cheapest-model answer
        "policy": ctx.auth.routing_policy,
        "history": request.messages[:-1],
        "settings": {k: v for k, v in payload.items() if k not in _IGNORED},
    }
    if ctx.ab_model:  # Step 19: each A/B arm keeps its own answers, or the comparison would be mixed up
        context["ab_model"] = ctx.ab_model
    context_hash = hashlib.sha256(json.dumps(context, sort_keys=True, default=str).encode()).hexdigest()
    question = " ".join(question.split())
    return CacheKey(context_hash, question, numbers_in(question)), ""
