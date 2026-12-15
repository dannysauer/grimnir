"""Reject requests addressed to a host name Freki doesn't answer to.

DNS rebinding gets a web page past the browser's same-origin rule. A page from
``attacker.example`` has its name repointed at Freki's LAN address, so the
browser treats Freki as the page's own origin. It can then send the
``X-Grimnir-Client`` header and read every response. What it can't change is
the ``Host`` header, which still says ``attacker.example``.

So Freki answers only to the host names listed in ``ALLOWED_HOSTS``. IP
addresses and ``localhost`` are always allowed, because rebinding needs a name
the attacker controls. That keeps Kubernetes probes, Prometheus scrapes, and a
dashboard opened by IP address working with nothing configured. See
``docs/adrs/2026-12-15-check-host-header.md``.
"""

from __future__ import annotations

import ipaddress
import re

import structlog
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

log = structlog.get_logger(__name__)

ALLOW_ANY = "*"

# A DNS name, optionally with a leading "*." that matches any subdomain.
_ENTRY = re.compile(r"(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def parse_allowed_hosts(value: str) -> frozenset[str]:
    """Return the host names in a comma-separated ``ALLOWED_HOSTS`` value.

    Names are lowercased and a trailing dot is dropped. ``*`` on its own turns
    the check off. ``*.example.com`` matches any name under ``example.com`` but
    not ``example.com`` itself. Names are listed without a port or scheme.

    Raises:
        ValueError: An entry isn't ``*`` or a host name, such as one with a
            port, a scheme, or a wildcard anywhere but the front.
    """
    hosts = set()
    for raw in value.split(","):
        entry = raw.strip().lower().rstrip(".")
        if not entry:
            continue
        if entry != ALLOW_ANY and not _ENTRY.fullmatch(entry):
            raise ValueError(
                f"ALLOWED_HOSTS must list host names without ports or schemes: {raw.strip()!r}"
            )
        hosts.add(entry)
    return frozenset(hosts)


def _host_name(header: str) -> str:
    """Return the host name in a ``Host`` header value, without any port."""
    header = header.strip().lower()
    if header.startswith("["):
        end = header.find("]")
        return header[1:end] if end > 0 else header
    if header.count(":") == 1:
        header = header.split(":", 1)[0]
    return header.rstrip(".")


def _is_ip_or_localhost(name: str) -> bool:
    """Return whether ``name`` is an IP address literal or ``localhost``."""
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def host_is_allowed(header: str, allowed: frozenset[str]) -> bool:
    """Return whether a request with this ``Host`` header may be served.

    Args:
        header: The request's ``Host`` header, possibly with a port.
        allowed: Names from :func:`parse_allowed_hosts`.

    Returns:
        True for an IP address, ``localhost``, a listed name, or a name under
        a listed ``*.`` wildcard. True for anything when ``*`` is listed.
    """
    if ALLOW_ANY in allowed:
        return True
    name = _host_name(header)
    if not name:
        return False
    if _is_ip_or_localhost(name) or name in allowed:
        return True
    return any(entry.startswith("*.") and name.endswith(entry[1:]) for entry in allowed)


class HostGuardMiddleware:
    """Return 400 for an HTTP request whose ``Host`` isn't allowed.

    Plain ASGI rather than ``BaseHTTPMiddleware``, so streamed responses such
    as server-sent events pass through untouched.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            header = Headers(scope=scope).get("host", "")
            if not host_is_allowed(header, self.allowed):
                log.warning("request.host_rejected", host=header[:255], path=scope["path"])
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                response = PlainTextResponse("Host not allowed; see ALLOWED_HOSTS", 400)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
