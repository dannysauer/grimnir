"""Shared-secret auth helpers for the ML control plane."""

from __future__ import annotations

import hmac
import os
from typing import Annotated

from fastapi import Header, HTTPException

ML_CONTROL_SHARED_SECRET = os.environ.get("ML_CONTROL_SHARED_SECRET", "")
ML_CONTROL_SECRET_HEADER = "X-Grimnir-ML-Control-Secret"  # pragma: allowlist secret


def secrets_match(provided: str | None, expected: str) -> bool:
    """Compare a secret header in constant time.

    Compares bytes, because ``compare_digest`` raises for text that isn't
    ASCII. Starlette decodes headers as Latin-1.
    """
    return provided is not None and hmac.compare_digest(
        provided.encode("latin-1", "replace"), expected.encode()
    )


def require_ml_control_secret(
    provided_secret: Annotated[
        str | None,
        Header(alias=ML_CONTROL_SECRET_HEADER),
    ] = None,
) -> None:
    """Guard machine-only ML control endpoints when a shared secret is set."""
    if not ML_CONTROL_SHARED_SECRET:
        return
    if not secrets_match(provided_secret, ML_CONTROL_SHARED_SECRET):
        raise HTTPException(
            status_code=401,
            detail=f"{ML_CONTROL_SECRET_HEADER} required",
        )
