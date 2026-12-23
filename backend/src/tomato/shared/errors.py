"""Errors returned to API callers, in the same JSON shape OpenAI uses.

OpenAI's error format:
    {"error": {"message": "...", "type": "...", "code": "..."}}

OpenAI SDKs and tools read this shape. If our errors match it, clients show our messages properly
(for example, a clear "budget exceeded" instead of a generic failure).
"""


class GatewayError(Exception):
    status_code: int = 500
    error_type: str = "server_error"
    code: str = "internal_error"
    headers: dict[str, str] = {}  # extra HTTP headers to send with the error (e.g. Retry-After)

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code

    def to_body(self) -> dict:
        return {"error": {"message": self.message, "type": self.error_type, "code": self.code}}


class AuthenticationError(GatewayError):
    status_code = 401
    error_type = "authentication_error"
    code = "invalid_api_key"


class InvalidRequestError(GatewayError):
    """The caller's request is wrong (bad field, unknown model at the provider...). Retrying won't help."""

    status_code = 400
    error_type = "invalid_request_error"
    code = "invalid_request"


class NotFoundError(GatewayError):
    status_code = 404
    error_type = "invalid_request_error"
    code = "not_found"


class ConflictError(GatewayError):
    """The thing already exists (e.g. a prompt with this name in this team)."""

    status_code = 409
    error_type = "invalid_request_error"
    code = "already_exists"


class BlockedTopicError(InvalidRequestError):
    """The user asked about a topic their team blocked. 400: sending it again won't help."""

    code = "blocked_topic"

    def __init__(self, topic: str):
        super().__init__(f"This request is about a topic your team has blocked: '{topic}'.")
        self.topic = topic


class UpstreamProviderError(GatewayError):
    """The LLM provider failed (429, 5xx, timeout). 502 = "the server behind me failed"."""

    status_code = 502
    error_type = "upstream_error"
    code = "provider_error"


class SchemaValidationError(UpstreamProviderError):
    """The model's JSON broke the requested schema, even after one repair try."""

    code = "schema_validation_failed"


class RateLimitError(GatewayError):
    """Too many requests for this key. Retry-After tells the caller when to try again."""

    status_code = 429
    error_type = "rate_limit_error"
    code = "rate_limit_exceeded"

    def __init__(self, message: str, *, retry_after_s: int, limit: int):
        super().__init__(message)
        self.headers = {
            "Retry-After": str(retry_after_s),
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": "0",
        }


class BudgetExceededError(GatewayError):
    """The team has used up its monthly ₹ or token budget. Same status and type as OpenAI's quota error."""

    status_code = 429
    error_type = "insufficient_quota"
    code = "budget_exceeded"
