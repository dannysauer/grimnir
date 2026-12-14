"""Völva's Freki client."""

from __future__ import annotations

from csi_models.client_header import CLIENT_HEADER
from volva.main import make_freki_client


# Freki requires the client header on Völva's prediction publish (GRM-035).
async def test_freki_client_names_volva() -> None:
    client = make_freki_client("http://freki.test")
    try:
        assert client.headers[CLIENT_HEADER] == "volva"
    finally:
        await client.aclose()
