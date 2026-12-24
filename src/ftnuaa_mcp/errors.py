"""Structured error definitions for ftnuaa_mcp."""

from __future__ import annotations

AUTH_MISSING = "AUTH_MISSING"
AUTH_EXPIRED = "AUTH_EXPIRED"
ANTI_BOT_412 = "ANTI_BOT_412"
DOMAIN_NOT_ALLOWED = "DOMAIN_NOT_ALLOWED"
UNSAFE_OPERATION = "UNSAFE_OPERATION"
INVALID_INPUT = "INVALID_INPUT"
FFMPEG_MISSING = "FFMPEG_MISSING"
FILE_TOO_LARGE = "FILE_TOO_LARGE"
PARSE_FAILED = "PARSE_FAILED"
NETWORK_ERROR = "NETWORK_ERROR"
HTTP_ERROR = "HTTP_ERROR"
IO_ERROR = "IO_ERROR"
FTNUAA_ERROR = "FTNUAA_ERROR"


class FtnuaaError(RuntimeError):
    """Domain error carrying a machine-readable error_code, retryable flag, and hint."""

    def __init__(
        self,
        message: str,
        *,
        code: str = FTNUAA_ERROR,
        retryable: bool = False,
        hint: str = "",
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.hint = hint
        self.details = details or {}

    def to_error_dict(self) -> dict:
        payload: dict = {
            "ok": False,
            "error": str(self),
            "error_type": type(self).__name__,
            "error_code": self.code,
            "retryable": self.retryable,
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload


class FtnuaaAuthError(FtnuaaError):
    """Raised when local credentials are missing, expired, or rejected."""

    def __init__(
        self,
        message: str,
        *,
        code: str = AUTH_EXPIRED,
        retryable: bool = False,
        hint: str = "请运行 uv run ftnuaa-cli login 重新登录，或用 uv run ftnuaa-cli auth import 导入有效凭据。",
        details: dict | None = None,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable, hint=hint, details=details)


class FtnuaaAntiBotError(FtnuaaError):
    """Raised when the server responds with an HTTP 412 anti-bot challenge."""

    def __init__(
        self,
        message: str,
        *,
        code: str = ANTI_BOT_412,
        retryable: bool = False,
        hint: str = "服务端触发反机器人 HTTP 412 拦截，已立即中止请求。请稍后在浏览器中正常访问并重新登录。",
        details: dict | None = None,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable, hint=hint, details=details)


class FtnuaaAPIError(FtnuaaError):
    """Raised when an API endpoint returns an unexpected HTTP or business error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = HTTP_ERROR,
        retryable: bool = False,
        hint: str = "",
        details: dict | None = None,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable, hint=hint, details=details)
