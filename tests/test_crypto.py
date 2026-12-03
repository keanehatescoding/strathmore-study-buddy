"""Encryption at rest (app.crypto): what a stored credential does under a
rotated SECRET_KEY or a different purpose.

The whole incident-response premise is that rotating SECRET_KEY makes stored
Google/Moodle tokens undecryptable (docs/incident-response.md, DEPLOY.md): a
sealed value must then read back as None -- never the plaintext, never an
exception -- and a value sealed for one purpose must not open under another.
"""

import pytest

from app.crypto import seal, unseal

PURPOSE = "google-refresh-token"


def test_round_trip():
    sealed = seal(PURPOSE, "rt-1")
    assert sealed.startswith("v1:")
    assert "rt-1" not in sealed  # the plaintext is never in the stored value
    assert unseal(PURPOSE, sealed) == "rt-1"


def test_wrong_purpose_is_undecryptable():
    sealed = seal(PURPOSE, "rt-1")
    assert unseal("moodle-token", sealed) is None


def test_rotated_secret_key_is_undecryptable(monkeypatch):
    from app.config import settings

    sealed = seal(PURPOSE, "rt-1")
    monkeypatch.setattr(settings, "secret_key", "a-different-secret-key")
    assert unseal(PURPOSE, sealed) is None


def test_tampered_token_is_undecryptable():
    sealed = seal(PURPOSE, "rt-1")
    tampered = sealed[:-1] + ("A" if sealed[-1] != "A" else "B")
    assert unseal(PURPOSE, tampered) is None


@pytest.mark.parametrize("stored", [None, "", "rt-1", "v1:", "v1:not-a-token"])
def test_missing_or_unprefixed_is_none(stored):
    assert unseal(PURPOSE, stored) is None