"""Tell browsers which sites may show Freki inside a frame.

Without these headers, any page can load the dashboard or ``/docs`` in a
hidden frame and trick a person into clicking through it. By default no site
may frame Freki. Setting ``FRAME_ANCESTORS`` allows specific origins, such as
a Home Assistant instance that embeds the dashboard in an iframe panel.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

DENY_ALL = "'none'"


def validate_frame_ancestors(value: str) -> str:
    """Return a CSP ``frame-ancestors`` source list, or raise ValueError.

    An empty value means no site may frame Freki. Otherwise it's a
    space-separated list of exact origins or ``'self'``, such as
    ``'self' https://ha.example.com``. Refused: anything that isn't printable
    ASCII, characters that would end the directive or header, any ``*``
    wildcard, and bare schemes such as ``https:``, since each of those would
    let sites frame Freki that nobody chose.
    """
    sources = value.split()
    for source in sources:
        if not all(0x21 <= ord(ch) <= 0x7E for ch in source) or any(c in source for c in ";,"):
            raise ValueError(f"FRAME_ANCESTORS must be a space-separated source list: {value!r}")
        if "*" in source:
            raise ValueError(f"FRAME_ANCESTORS must list exact origins, not wildcards: {source!r}")
        if source.endswith(":"):
            raise ValueError(f"FRAME_ANCESTORS must list exact origins, not schemes: {source!r}")
    if any(ch in value for ch in "\r\n\x00"):
        raise ValueError(f"FRAME_ANCESTORS must be a space-separated source list: {value!r}")
    return " ".join(sources) or DENY_ALL


class FrameGuardMiddleware:
    """Add frame-blocking headers to every HTTP response.

    With the default ``'none'``, responses carry both ``X-Frame-Options: DENY``
    and ``Content-Security-Policy: frame-ancestors 'none'``. With an allowlist,
    only the CSP header is sent, because ``X-Frame-Options`` can't express one.

    The CSP header is always added, even when a route sets its own policy.
    Browsers enforce every CSP header they receive, so a route's policy can't
    switch framing protection off. Plain ASGI, so streamed responses pass
    through untouched. Unhandled-exception 500s are produced outside all
    middleware and don't carry these headers; their body is plain text.
    """

    def __init__(self, app: ASGIApp, frame_ancestors: str = DENY_ALL) -> None:
        self.app = app
        self.csp = f"frame-ancestors {validate_frame_ancestors(frame_ancestors)}"
        self.deny = self.csp == f"frame-ancestors {DENY_ALL}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.append("Content-Security-Policy", self.csp)
                if self.deny:
                    headers.setdefault("X-Frame-Options", "DENY")
            await send(message)

        await self.app(scope, receive, send_with_headers)
