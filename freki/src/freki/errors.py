"""Error responses: every one is JSON with a ``detail`` and a stable ``code``.

``detail`` is for people and may be reworded. ``code`` is for programs and
isn't. Without a code of its own, an error gets the one for its status.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

log = structlog.get_logger(__name__)

_CODE_FOR_STATUS = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    411: "length_required",
    413: "too_large",
    415: "unsupported_media_type",
    422: "validation_failed",
    500: "internal_error",
    503: "busy",
}
# A request can fail validation once per list item; the first few are enough.
MAX_VALIDATION_ERRORS = 20
MAX_LOCATION_LENGTH = 100


class FieldError(BaseModel):
    """One thing wrong with a request, and where."""

    type: str
    loc: list[str | int]
    msg: str


class ErrorBody(BaseModel):
    """Every JSON error. Declared for the OpenAPI schema."""

    detail: str | list[FieldError]
    code: str


class ApiError(HTTPException):
    """An error with a code more specific than its status."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(status_code, detail)
        self.code = code


def error_response(
    status_code: int,
    detail: Any,
    code: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Build an error body, in ASCII so any text a client sent can be quoted."""
    body = {"detail": detail, "code": code or _CODE_FOR_STATUS.get(status_code, "error")}
    return Response(
        json.dumps(body),
        status_code=status_code,
        headers=dict(headers or {}),
        media_type="application/json",
    )


async def _http_error(_request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    return error_response(exc.status_code, exc.detail, getattr(exc, "code", None), exc.headers)


def _short(part: int | str) -> int | str:
    """Cut a location. Part of it can be a key the client made up."""
    return part[:MAX_LOCATION_LENGTH] if isinstance(part, str) else part


def describe(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """Keep what a client needs from pydantic's errors, which quote the input."""
    return [
        {"type": e["type"], "loc": [_short(part) for part in e["loc"]], "msg": e["msg"]}
        for e in errors[:MAX_VALIDATION_ERRORS]
    ]


async def _validation_error(_request: Request, exc: Exception) -> Response:
    """Say what was wrong and where, without FastAPI's echo of the input.

    The input can be large, or a value JSON can't carry.
    """
    assert isinstance(exc, RequestValidationError)
    return error_response(422, describe(exc.errors()))


async def _database_error(request: Request, exc: Exception) -> Response:
    """Blame the request for a value PostgreSQL refused, and nothing else.

    A backstop for what the request models let through. It's logged, because
    it means one of them is too loose.
    """
    assert isinstance(exc, DBAPIError)
    sqlstate = getattr(exc.orig, "sqlstate", None) or ""
    # The driver refuses a value it can't encode before PostgreSQL sees it, and
    # then there's no SQLSTATE.
    unencodable = isinstance(getattr(exc.orig, "__cause__", None), ValueError)
    if sqlstate.startswith("22") or unencodable:
        status, code, detail = 422, "invalid_value", "A value in the request can't be stored"
    elif sqlstate.startswith("23"):
        status, code, detail = 409, "conflict", "The request conflicts with stored data"
    else:
        raise exc
    log.warning(
        "request.refused_by_database",
        method=request.method,
        path=request.url.path,
        sqlstate=sqlstate,
        error=str(exc.orig)[:500],
    )
    return error_response(status, detail, code)


async def _internal_error(_request: Request, _exc: Exception) -> Response:
    # Starlette raises the exception again after this, so uvicorn logs it.
    return error_response(500, "Internal server error")


def install_error_handlers(app: FastAPI) -> None:
    """Give every error the app returns the same body."""
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(DBAPIError, _database_error)
    app.add_exception_handler(Exception, _internal_error)
