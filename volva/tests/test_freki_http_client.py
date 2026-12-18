"""Völva's Freki client."""

from __future__ import annotations

from csi_models.client_header import CLIENT_HEADER
from volva.main import ML_CONTROL_SECRET_HEADER, make_freki_client

CONTROL_SECRET = "control-secret"  # pragma: allowlist secret


# Freki requires the client header on Völva's prediction publish (GRM-035).
async def test_freki_client_names_volva() -> None:
    client = make_freki_client("http://freki.test")
    try:
        assert client.headers[CLIENT_HEADER] == "volva"
    finally:
        await client.aclose()


# Freki needs the control secret on the prediction publish when it has one set
# (GRM-031).
async def test_freki_client_sends_the_control_secret_when_set() -> None:
    client = make_freki_client("http://freki.test", CONTROL_SECRET)
    try:
        assert client.headers[ML_CONTROL_SECRET_HEADER] == CONTROL_SECRET
    finally:
        await client.aclose()


async def test_freki_client_sends_no_control_header_without_a_secret() -> None:
    client = make_freki_client("http://freki.test")
    try:
        assert ML_CONTROL_SECRET_HEADER not in client.headers
    finally:
        await client.aclose()
