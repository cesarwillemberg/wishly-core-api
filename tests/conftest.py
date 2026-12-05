import os

os.environ["QUERO_DISABLE_WEB"] = "1"
os.environ.setdefault("JWT_SECRET", "test-secret-please-change")
os.environ.setdefault("WISHLY_AUTH_RATE", "10000")
os.environ.setdefault("WISHLY_SCRAPE_RATE", "10000")
os.environ.setdefault("WISHLY_ACCOUNT_RATE", "10000")
os.environ.setdefault("WISHLY_SANTA_CREATE_RATE", "10000")
os.environ.setdefault("WISHLY_SANTA_JOIN_RATE", "10000")
os.environ.setdefault("WISHLY_SANTA_EMAIL_RATE", "10000")
os.environ.setdefault("WISHLY_BILLING_RATE", "10000")
os.environ.setdefault("WISHLY_CLICK_RATE", "10000")
os.environ.setdefault("WISHLY_EVENT_CREATE_RATE", "10000")
os.environ.setdefault("WISHLY_EVENT_GUEST_RATE", "10000")
os.environ.setdefault("WISHLY_SCRAPE_INLINE", "1")
os.environ.setdefault("WISHLY_PII_KEY", "test-pii-key-with-at-least-32-characters")

import pytest
from fastapi.testclient import TestClient

from app.main import _scrape_cache, app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERO_DB", str(tmp_path / "wishlist.db"))
    monkeypatch.setenv("WISHLY_MAIL_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.setenv("PUBLIC_WEB_BASE", "https://wishly.example")
    _scrape_cache.clear()
    with TestClient(app) as test_client:
        yield test_client
