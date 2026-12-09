"""Map ChatroomError subclasses onto HTTP status codes.

The shape `{error_type, error, details?}` is locked by api-design.md §1.4
and must be honored by every error path (including FastAPI's own 422).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError as SAIntegrityError

from spirrow_conclair.exceptions import (
    ChatroomDBError,
    ChatroomError,
    ChatroomIntegrityError,
    ChatroomNotFoundError,
    ChatroomPermissionError,
    ChatroomStateError,
    ChatroomUnprocessableError,
)


def _utf8_safe(text: str) -> str:
    """``text``, with any unpaired surrogate written out as ``\\uXXXX`` text."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


def _jsonable(value: Any) -> Any:
    """Coerce one validation-error value into something JSON can hold.

    pydantic v2 puts the **original exception object** into ``ctx["error"]``
    when a ``@model_validator`` raises, and ``JSONResponse`` cannot serialize
    it: the 422 turns into a 500 while being rendered. That is the worst
    shape this handler can take -- the endpoint whose job is to say what you
    got wrong is the one that breaks, and only for the errors that needed a
    validator rather than a ``Field`` constraint.

    It went unnoticed until the digest schema's cross-field rule, because
    every schema here used only ``Field(...)`` constraints, whose ``ctx``
    holds plain scalars. Coercing here rather than avoiding ``ValueError`` in
    the one schema fixes the class instead of the instance: the next
    validator someone writes does not have to rediscover this.

    The same holds for a string with no UTF-8 form: JSON lets a body carry
    an escaped unpaired surrogate (``"\\udfff"``), pydantic echoes it back as
    ``input``, and ``JSONResponse`` fails to encode it. Such a string is
    rendered with the surrogate as the literal text ``\\udfff``. Pinned by
    ``tests/unit/test_error_handlers.py::test_unpaired_surrogate_input_still_renders_422``.
    """
    if isinstance(value, str):
        return _utf8_safe(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, dict):
        return {_utf8_safe(str(key)): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def _payload(exc: ChatroomError, status: int) -> JSONResponse:
    body: dict[str, Any] = {
        # An explicit ``error_type`` (the Summon codes) wins over the class
        # name; every other error keeps emitting its class name unchanged.
        "error_type": exc.error_type or type(exc).__name__,
        "error": exc.message,
    }
    if exc.details:
        body["details"] = exc.details
    return JSONResponse(status_code=status, content=body)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ChatroomNotFoundError)
    async def _not_found(request: Request, exc: ChatroomNotFoundError) -> JSONResponse:
        return _payload(exc, 404)

    @app.exception_handler(ChatroomPermissionError)
    async def _permission(
        request: Request, exc: ChatroomPermissionError
    ) -> JSONResponse:
        return _payload(exc, 403)

    @app.exception_handler(ChatroomIntegrityError)
    async def _integrity(
        request: Request, exc: ChatroomIntegrityError
    ) -> JSONResponse:
        return _payload(exc, 409)

    @app.exception_handler(ChatroomStateError)
    async def _state(request: Request, exc: ChatroomStateError) -> JSONResponse:
        return _payload(exc, 409)

    @app.exception_handler(ChatroomUnprocessableError)
    async def _unprocessable(
        request: Request, exc: ChatroomUnprocessableError
    ) -> JSONResponse:
        return _payload(exc, 422)

    @app.exception_handler(ChatroomDBError)
    async def _db(request: Request, exc: ChatroomDBError) -> JSONResponse:
        return _payload(exc, 500)

    # Reshape FastAPI's 422 into the common envelope.
    @app.exception_handler(RequestValidationError)
    async def _validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error_type": "ValidationError",
                "error": "Request body failed validation",
                "details": {"errors": _jsonable(exc.errors())},
            },
        )

    # Wrap unexpected SQLAlchemy IntegrityError (e.g. CHECK / FK constraint
    # slipping past pre-write asserts) so the client still sees the common
    # 409 envelope rather than an opaque 500.
    @app.exception_handler(SAIntegrityError)
    async def _sa_integrity(
        request: Request, exc: SAIntegrityError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error_type": "ChatroomIntegrityError",
                "error": "Database integrity constraint violated",
                "details": {"orig": str(exc.orig) if exc.orig else str(exc)},
            },
        )
