"""Reject state-changing API requests that don't name a Grimnir client.

A browser sends a cross-origin request without asking first only when the
request is "simple", which rules out custom headers. Requiring a custom header
on every state-changing ``/api/`` request means a page from another origin
would have to send a CORS preflight first. Freki answers no preflight with
approval, so the browser never sends the request.

This is not authentication: any program on the network can send the header.
It stops web pages in a household browser from changing Grimnir. See
``docs/adrs/2026-12-12-require-client-header.md``.
"""

from __future__ import annotations

from typing import Any

from csi_models.client_header import CLIENT_HEADER
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import error_response

# Methods that must not change state. Every other method needs the header, so a
# new method can't slip past by being left off a list.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def route_path(scope: Scope) -> str:
    """Return the path the router matches, without any ``root_path`` prefix."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        return path[len(root_path) :] or "/"
    return path


class ClientHeaderMiddleware:
    """Return 403 for a non-read ``/api/`` request without the client header.

    Written as plain ASGI rather than ``BaseHTTPMiddleware``, so streamed
    responses such as server-sent events pass through untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"].upper() not in _SAFE_METHODS
            and route_path(scope).startswith("/api/")
            and not Headers(scope=scope).get(CLIENT_HEADER, "").strip()
        ):
            response = error_response(
                403, f"{CLIENT_HEADER} header required", "client_header_required"
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


# Name of the OpenAPI security scheme that carries the client header.
OPENAPI_SCHEME = "GrimnirClient"


def declare_client_header_in_openapi(app: FastAPI) -> None:
    """Advertise the client header in ``app``'s OpenAPI schema.

    Every ``/api/`` operation other than GET, HEAD, and OPTIONS gets an
    ``apiKey`` requirement for the header. Swagger UI at ``/docs`` then
    offers an Authorize button, so its "Try it out" writes can send the
    header, and other OpenAPI clients can see the requirement.
    """

    default_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        # FastAPI's own builder keeps every app setting (servers, tags,
        # version) and caches the schema on the app; this adds to that copy.
        schema = default_openapi()
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        schemes[OPENAPI_SCHEME] = {
            "type": "apiKey",
            "in": "header",
            "name": CLIENT_HEADER,
            "description": (
                "Names the calling client, such as `my-script`. Required on every "
                "/api/ request other than GET, HEAD, and OPTIONS. This is not "
                "authentication: it keeps web pages on other origins from "
                "changing Grimnir."
            ),
        }
        for path, operations in schema.get("paths", {}).items():
            if not path.startswith("/api/"):
                continue
            for method, operation in operations.items():
                if method.upper() in _SAFE_METHODS:
                    continue
                # Add the header to every existing requirement rather than as a
                # new alternative, so it can't read as "this or other auth".
                requirements = operation.get("security") or [{}]
                for requirement in requirements:
                    requirement[OPENAPI_SCHEME] = []
                operation["security"] = requirements
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
