"""CRIT-1: hardcoded administrator password fallback."""
import os, re
from tests.conftest import TEST_ADMIN_PASSWORD, ROOT

LEAKED_LITERAL = "clever.admin" + ".123"   # value from the public repo; must never authenticate


def _is_admin(client):
    with client.session_transaction() as s:
        return bool(s.get("admin"))


def test_leaked_literal_password_is_rejected_even_when_hash_is_configured(client):
    client.post("/admin/login", data={"password": LEAKED_LITERAL})
    assert not _is_admin(client)


def test_correct_password_logs_in(client):
    r = client.post("/admin/login", data={"password": TEST_ADMIN_PASSWORD})
    assert _is_admin(client)
    assert r.status_code in (200, 302)


def test_wrong_password_is_rejected(client):
    client.post("/admin/login", data={"password": "wrong"})
    assert not _is_admin(client)


def test_login_is_disabled_when_no_hash_is_configured(client, monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD_HASH", raising=False)
    for pw in (LEAKED_LITERAL, TEST_ADMIN_PASSWORD, ""):
        client.post("/admin/login", data={"password": pw})
        assert not _is_admin(client), f"admin login must be disabled without ADMIN_PASSWORD_HASH (pw={pw!r})"


def test_admin_api_requires_session(client):
    assert client.get("/admin", follow_redirects=False).status_code in (301, 302, 401, 403)
    r = client.post("/api/products", json={"name": "x", "price": 1})
    assert r.status_code in (401, 403)


def test_literal_is_not_in_source():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert LEAKED_LITERAL not in src
