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
