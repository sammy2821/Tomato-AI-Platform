class ApiError(Exception):
    """Rendered as an OpenAI-style error body: {"error": {"message", "type", "param", "code"}}."""

    def __init__(self, status: int, message: str, code: str, type_: str = "invalid_request_error", headers: dict | None = None, param=None):
        super().__init__(message)
        self.status, self.message, self.code, self.type, self.param = status, message, code, type_, param
        self.headers = headers or {}

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "param": self.param, "code": self.code}}


class ProviderError(Exception):
    """One failed upstream attempt.

    kind: outage (5xx, timeout, connection) | rate_limit (429) | config (401/403/404) | rejected (other 4xx)
    """

    def __init__(self, kind: str, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.kind, self.message, self.status, self.retry_after = kind, message, status, retry_after
