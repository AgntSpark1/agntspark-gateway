"""Global exception → HTTP response mapping.

Every ``AgntSparkError`` (core or gateway) is serialised via its own
``.to_dict()`` into the ``{"code", "message", "details"}`` envelope that
agntspark-sdk's ``Client._handle_error`` already parses (it reads
``body["message"]`` and branches on the HTTP status code).
"""

from __future__ import annotations

import structlog
from agntspark_core.exceptions import AgntSparkError, AuthenticationError, AuthorisationError
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .exceptions import (
    ApiKeyNotFoundError,
    BillingConflictError,
    BillingNotConfiguredError,
    BuildNotSupportedError,
    DeploymentFailedError,
    EmailAlreadyRegisteredError,
    InvalidInviteError,
    InvalidResetTokenError,
    InvalidWebhookError,
    NotFoundError,
    NotImplementedStubError,
    QuotaExceededError,
    RateLimitExceededError,
    RegistrationClosedError,
    WrongPasswordError,
)

log = structlog.get_logger(__name__)

_STATUS_MAP: dict[type[AgntSparkError], int] = {
    AuthenticationError: status.HTTP_401_UNAUTHORIZED,
    AuthorisationError: status.HTTP_403_FORBIDDEN,
    InvalidInviteError: status.HTTP_403_FORBIDDEN,
    QuotaExceededError: status.HTTP_403_FORBIDDEN,
    InvalidWebhookError: status.HTTP_400_BAD_REQUEST,
    InvalidResetTokenError: status.HTTP_400_BAD_REQUEST,
    WrongPasswordError: status.HTTP_400_BAD_REQUEST,
    BillingConflictError: status.HTTP_409_CONFLICT,
    BillingNotConfiguredError: status.HTTP_503_SERVICE_UNAVAILABLE,
    RegistrationClosedError: status.HTTP_403_FORBIDDEN,
    NotFoundError: status.HTTP_404_NOT_FOUND,
    ApiKeyNotFoundError: status.HTTP_404_NOT_FOUND,
    EmailAlreadyRegisteredError: status.HTTP_409_CONFLICT,
    RateLimitExceededError: status.HTTP_429_TOO_MANY_REQUESTS,
    NotImplementedStubError: status.HTTP_501_NOT_IMPLEMENTED,
    BuildNotSupportedError: status.HTTP_501_NOT_IMPLEMENTED,
    DeploymentFailedError: status.HTTP_502_BAD_GATEWAY,
}


def _status_for(exc: AgntSparkError) -> int:
    for exc_type, code in _STATUS_MAP.items():
        if isinstance(exc, exc_type):
            return code
    # An AgntSparkError with no explicit mapping is treated as an internal
    # failure (e.g. SecretDecryptionError) rather than a client error.
    return status.HTTP_500_INTERNAL_SERVER_ERROR


async def agntspark_error_handler(request: Request, exc: AgntSparkError) -> JSONResponse:
    headers = {}
    retry_after = exc.details.get("retry_after") if exc.details else None
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(status_code=_status_for(exc), content=exc.to_dict(), headers=headers)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Only location, message and type: pydantic's raw errors carry "ctx" (the
    # validator's exception object, which isn't JSON-serializable and made
    # custom validators return 500) and "input" (which would echo submitted
    # values such as passwords back to the caller).
    errors = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "code": "VALIDATION_ERROR",
            "message": "Request validation failed.",
            "details": {"errors": errors},
        },
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # Same envelope as every other error, never the exception's text (it can
    # carry SQL, paths or secrets); the request id ties the reply to the log.
    request_id = getattr(request.state, "request_id", None)
    log.error(
        "unhandled error",
        method=request.method,
        path=request.url.path,
        request_id=request_id,
        exc_info=exc,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "code": "INTERNAL_ERROR",
            "message": "Something went wrong on our side. Please try again.",
            "details": {"request_id": request_id},
        },
        headers={"X-Request-ID": request_id} if request_id else None,
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AgntSparkError, agntspark_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)


__all__ = ["register_error_handlers"]
