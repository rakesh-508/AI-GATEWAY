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


class UpstreamProviderError(GatewayError):
    """The LLM provider failed (429, 5xx, timeout). 502 = "the server behind me failed"."""

    status_code = 502
    error_type = "upstream_error"
    code = "provider_error"
