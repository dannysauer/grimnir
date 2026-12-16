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

_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
# A DNS name, or "*." and a domain of at least two labels, so "*.io" is refused.
_ENTRY = re.compile(rf"{_LABEL}(\.{_LABEL})*|\*\.{_LABEL}(\.{_LABEL})+")
# A Host header: a DNS name or bracketed IPv6 address, and an optional port.
_HOST_HEADER = re.compile(r"(?P<name>\[[0-9a-f:.]+\]|[a-z0-9.-]+)(:[0-9]{1,5})?")


def parse_allowed_hosts(value: str) -> frozenset[str]:
    """Return the host names in a comma-separated ``ALLOWED_HOSTS`` value.

    ``*`` on its own turns the check off. ``*.example.com`` matches any name
    under ``example.com`` but not ``example.com`` itself; the domain needs at
    least two labels, so ``*.io`` is refused. Names are lowercased and one
    trailing dot is dropped. Empty entries are skipped.

    Args:
        value: The setting, such as ``"grimnir.lan, *.home.example"``.

    Returns:
        The normalized entries.

    Raises:
        ValueError: An entry isn't ``*`` or a host name: it has a port, a
            scheme, a wildcard anywhere but the front, or non-ASCII
            characters, which have to be written in punycode (``xn--``).
    """
    hosts: set[str] = set()
    for raw in value.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry != ALLOW_ANY:
            name = entry[:-1] if entry.endswith(".") else entry
            if not _ENTRY.fullmatch(name):
                raise ValueError(
                    "ALLOWED_HOSTS must list host names such as grimnir.lan, without "
                    f"ports or schemes, and non-ASCII names in punycode: {raw.strip()!r}"
                )
            entry = name
        hosts.add(entry)
    return frozenset(hosts)


def _host_name(header: str) -> str:
    """Return the host name in a ``Host`` header, without any port.

    Returns ``""`` for a value that isn't a name or bracketed IPv6 address
    with an optional port, so it can't match anything.
    """
    match = _HOST_HEADER.fullmatch(header.lower())
    if not match:
        return ""
    return match["name"].strip("[]").rstrip(".")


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
                log.warning("request.host_rejected", host=header[:255], path=scope["path"][:255])
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                response = PlainTextResponse("Host not allowed; see ALLOWED_HOSTS", 400)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
