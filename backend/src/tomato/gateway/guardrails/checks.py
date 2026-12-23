"""Guardrail steps that join the pre-call chain (after rate limit and budget)."""

from tomato.gateway.context import RequestContext
from tomato.gateway.guardrails.pii import PiiRedactor
from tomato.gateway.guardrails.topics import find_blocked_topic
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import BlockedTopicError


class BlockedTopicCheck:
    """Refuses requests about a topic the team blocked, before any provider is called (no cost).

    Runs BEFORE PII redaction: a topic like "phone" must see the user's words, not "[PHONE_1]".
    """

    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        topic = find_blocked_topic(request.messages, ctx.auth.blocked_topics)
        if topic:
            raise BlockedTopicError(topic)


class PiiRedactionCheck:
    """Replaces phone numbers, emails, Aadhaar and PAN in the request BEFORE any provider sees it.

    It changes the request in place, so every later step (routing, fallback, cache, traces)
    only ever sees the redacted text.
    """

    def __init__(self, redactor: PiiRedactor | None = None):
        self._redactor = redactor or PiiRedactor()

    async def check(self, request: ChatCompletionRequest, ctx: RequestContext) -> None:
        request.messages, found = self._redactor.redact_messages(request.messages)
        ctx.pii_redacted.update(found)
