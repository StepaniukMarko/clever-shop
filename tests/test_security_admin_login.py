"""CRIT-1: hardcoded administrator password fallback."""
import os, re
from tests.conftest import TEST_ADMIN_PASSWORD, ROOT, fetch_csrf, make_admin

LEAKED_LITERAL = "clever.admin" + ".123"   # value from the public repo; must never authenticate


def _is_admin(client):
    return client.get("/admin").status_code == 200


def _login(client, password, username="admin"):
    return client.post("/admin/login", data={"username": username, "password": password, "csrf_token": fetch_csrf(client)})


def test_leaked_literal_password_is_rejected(client):
    make_admin()
    for name in ("admin", "", "clever"):
        _login(client, LEAKED_LITERAL, name)
        assert not _is_admin(client)


def test_correct_password_logs_in(client):
    make_admin()
    r = _login(client, TEST_ADMIN_PASSWORD)
    assert r.status_code == 302 and _is_admin(client)


def test_wrong_password_is_rejected(client):
    make_admin()
    assert _login(client, "wrong").status_code == 401 and not _is_admin(client)


def test_login_is_disabled_without_accounts_and_the_old_shared_hash_opens_nothing(client, monkeypatch):
    from werkzeug.security import generate_password_hash
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", generate_password_hash(TEST_ADMIN_PASSWORD))      # left over on the server
    for pw in (LEAKED_LITERAL, TEST_ADMIN_PASSWORD, ""):
        assert _login(client, pw).status_code == 503 and not _is_admin(client)
    make_admin(password="another-long-secret-77")
    assert _login(client, TEST_ADMIN_PASSWORD).status_code == 401 and not _is_admin(client)


def test_admin_api_requires_session(client):
    assert client.get("/admin", follow_redirects=False).status_code in (301, 302, 401, 403)
    r = client.post("/api/products", json={"name": "x", "price": 1}, headers={"X-CSRFToken": fetch_csrf(client)})
    assert r.status_code in (401, 403)


def test_literal_is_not_in_source():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert LEAKED_LITERAL not in src
