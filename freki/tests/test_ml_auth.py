from __future__ import annotations

import pytest
from fastapi import HTTPException
from freki.ml_auth import secrets_match
from freki.routers import models

from freki import ml_auth


def test_model_upload_secret_is_noop_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "MODEL_UPLOAD_SHARED_SECRET", "")
    models.require_model_upload_secret(None)


# Verifies the header comparison behind GRM-030, not that the route applies it.
def test_model_upload_secret_rejects_missing_or_wrong_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(models, "MODEL_UPLOAD_SHARED_SECRET", "expected-secret")

    with pytest.raises(HTTPException, match=models.MODEL_UPLOAD_SECRET_HEADER):
        models.require_model_upload_secret(None)

    with pytest.raises(HTTPException, match=models.MODEL_UPLOAD_SECRET_HEADER):
        models.require_model_upload_secret("wrong-secret")


def test_model_upload_secret_accepts_correct_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "MODEL_UPLOAD_SHARED_SECRET", "expected-secret")
    models.require_model_upload_secret("expected-secret")


def test_ml_control_secret_is_noop_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ml_auth, "ML_CONTROL_SHARED_SECRET", "")
    ml_auth.require_ml_control_secret(None)


# Verifies the header comparison behind GRM-031, not that the routes apply it.
def test_ml_control_secret_rejects_missing_or_wrong_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ml_auth, "ML_CONTROL_SHARED_SECRET", "expected-secret")

    with pytest.raises(HTTPException, match=ml_auth.ML_CONTROL_SECRET_HEADER):
        ml_auth.require_ml_control_secret(None)

    with pytest.raises(HTTPException, match=ml_auth.ML_CONTROL_SECRET_HEADER):
        ml_auth.require_ml_control_secret("wrong-secret")


def test_ml_control_secret_accepts_correct_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ml_auth, "ML_CONTROL_SHARED_SECRET", "expected-secret")
    ml_auth.require_ml_control_secret("expected-secret")


@pytest.mark.parametrize("provided", ["caf\xe9", None, "", "wrong"])
def test_a_wrong_secret_is_refused_whatever_its_characters(provided: str | None) -> None:
    assert not secrets_match(provided, "right")
    assert secrets_match("right", "right")


def test_a_secret_outside_ascii_works() -> None:
    # Starlette decodes the UTF-8 bytes a client sends as Latin-1.
    assert secrets_match("café".encode().decode("latin-1"), "café")
