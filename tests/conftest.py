"""Test-suite wide safety: never read or write the developer's real OS credential store."""
import pytest

from flashline import credentials


@pytest.fixture(autouse=True)
def _no_real_keyring(monkeypatch):
    monkeypatch.setattr(credentials, "_keyring", lambda: None)
