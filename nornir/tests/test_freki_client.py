"""FrekiClient request defaults."""

from __future__ import annotations

from csi_models.client_header import CLIENT_HEADER
from nornir.freki_client import FrekiClient


# Freki requires the client header on Nornir's state-changing calls (GRM-035),
# so Nornir names itself on every request.
async def test_client_sends_the_grimnir_client_header() -> None:
    client = FrekiClient(base_url="http://freki.test")
    try:
        assert client._client.headers[CLIENT_HEADER] == "nornir"
    finally:
        await client.aclose()
