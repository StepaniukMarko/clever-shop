"""Phase 2F: CSRF on every route, administrator accounts, blocking, brute force, sessions, cookies, audit log."""
import os
import re
import subprocess
import sys
import threading
from datetime import datetime, timedelta

import pytest

import admin_accounts as aa
import app as shop
from tests.conftest import ROOT, TEST_ADMIN_PASSWORD as PW, admin_headers, engine, fetch_csrf, make_admin, sign_in

NEW_PW = "violet-tractor-91-lamp"
CALLBACK, ORDER_RETURN = "payment_callback", "order_access"
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def routes():
    out = []
    for r in shop.app.url_map.iter_rules():
        for m in sorted(r.methods & UNSAFE):
            url = re.sub(r"<int:[^>]+>", "1", r.rule)
            url = re.sub(r"<[^>]*action>", "restore" if "payments" in url else "block", url)
            out.append((r.endpoint, m, re.sub(r"<[^>]+>", "x", url)))
    return out


def raw(flask_app, **kw):
    c = flask_app.test_client(**kw)
    c.csrf_js = False
    return c


def login(c, password=PW, username="admin", ip=None, **kw):
    return c.post("/admin/login", data={"username": username, "password": password, "csrf_token": fetch_csrf(c)},
                  environ_overrides={"REMOTE_ADDR": ip} if ip else {}, **kw)


def q(sql, **p):
    with engine().connect() as c:
        return c.execute(shop.db.text(sql), p).fetchall()


def run_sql(sql, **p):
    with engine().begin() as c:
        c.execute(shop.db.text(sql), p)


@pytest.fixture(autouse=True)
def _clean_audit(clean_db):
    run_sql("DELETE FROM admin_audit_log")
    yield


# ================================================================== CSRF
def test_only_the_two_documented_routes_are_exempt():
    names = {n.split(".")[-1] for n in shop.csrf._exempt_views} | {getattr(b, "name", str(b)) for b in shop.csrf._exempt_blueprints}
    assert names == {CALLBACK, ORDER_RETURN}
    assert shop.app.config["WTF_CSRF_ENABLED"] and shop.app.config.get("WTF_CSRF_CHECK_DEFAULT", True)
    assert set(shop.app.config.get("WTF_CSRF_METHODS", UNSAFE)) >= UNSAFE


def test_every_state_changing_route_refuses_a_request_without_a_token(flask_app):
    checked = 0
    for endpoint, method, url in routes():
        if endpoint in (CALLBACK, ORDER_RETURN):
            continue
        for signed in (False, True):
            c = raw(flask_app)
            if signed:
                sign_in(c)
            for kw in ({"json": {"confirm": 1}}, {"data": {"a": "b"}}, {"data": '{"a":1}', "content_type": "text/plain"}, {"json": {}, "headers": {"X-CSRFToken": "forged"}}):
                r = c.open(url, method=method, **kw)
                assert r.status_code == 400 or ((not signed or endpoint == 'product_reviews') and r.status_code == 401), (endpoint, method, url, signed, r.status_code)
                checked += 1
    assert checked > 200


def test_a_token_from_another_session_is_refused(flask_app):
    attacker, victim = raw(flask_app), raw(flask_app)
    sign_in(victim)
    r = victim.post("/api/categories", json={"name": "X"}, headers={"X-CSRFToken": fetch_csrf(attacker)})
    assert r.status_code == 400 and r.headers["X-CSRF-Failed"] == "1"
    assert shop_count("category", "name = 'X'") == 0


def shop_count(table, where):
    return q(f'SELECT count(*) FROM "{table}" WHERE {where}')[0][0]


def test_the_callback_exemption_still_needs_a_valid_signature(flask_app):
    c = raw(flask_app)
    for body in ({}, {"data": "e30=", "signature": ""}, {"data": "e30=", "signature": "AAAA"}):
        assert c.post("/payment/callback/1", data=body).status_code == 400


def test_the_order_return_exemption_changes_nothing(flask_app):
    r = raw(flask_app).post("/order/" + "a" * 43, data={"x": 1})
    assert r.status_code == 303 and "Set-Cookie" not in r.headers


def test_the_token_endpoint_is_not_readable_by_other_sites_and_not_cached(client):
    r = client.get("/api/csrf-token", headers={"Origin": "https://evil.example"})
    assert "no-store" in r.headers["Cache-Control"] and not any(h.lower().startswith("access-control") for h in r.headers.keys())
    page = client.get("/")
    assert "csrf.js" in page.get_data(as_text=True) and "Set-Cookie" not in page.headers      # browsing alone sets no cookie


def test_over_https_a_foreign_referer_is_refused_and_admin_pages_send_their_own(flask_app, monkeypatch):
    c = raw(flask_app)
    monkeypatch.setitem(shop.app.config, "SESSION_COOKIE_SECURE", True)
    h = {"X-CSRFToken": c.get("/api/csrf-token", base_url="https://shop.example").get_json()["token"]}
    post = lambda ref: c.post("/api/cart/validate", json={"items": []}, base_url="https://shop.example", headers=dict(h, **({"Referer": ref} if ref else {}))).status_code
    assert post(None) == 400 and post("https://evil.example/") == 400 and post("https://shop.example/checkout") == 200
    for path in ("/admin/payments/", "/admin/users/", "/admin", "/order/confirmation"):       # these pages POST: the Referer must not be suppressed
        assert c.get(path, base_url="https://shop.example").headers["Referrer-Policy"] == "same-origin"


def test_old_links_that_changed_state_by_GET_no_longer_do(flask_app):
    c = raw(flask_app)
    sign_in(c)
    with c.session_transaction() as s:
        s["user_id"] = 1
    c.get("/admin/logout")
    c.get("/logout")
    with c.session_transaction() as s:
        assert s.get("user_id") == 1
    assert c.get("/admin").status_code == 200


# ================================================================== access without authorisation
def test_everything_under_admin_is_closed_without_a_session(flask_app):
    c = raw(flask_app)
    n = 0
    for r in shop.app.url_map.iter_rules():
        if r.rule.startswith("/admin") and "GET" in r.methods and r.endpoint not in ("admin_login_page", "admin_logout"):
            res = c.get(re.sub(r"<[^>]+>", "1", r.rule))
            assert res.status_code == 401 or (res.status_code == 302 and "/admin/login" in res.headers["Location"]), r.rule
            n += 1
    assert n > 8
    assert c.get("/admin/anything-new").status_code in (302, 401)          # a future route that forgets its check


def test_admin_api_outside_admin_prefix_is_closed_even_with_a_valid_csrf_token(flask_app):
    c = raw(flask_app)
    h = {"X-CSRFToken": fetch_csrf(c)}
    for m, u in (("POST", "/api/products"), ("POST", "/api/upload"), ("POST", "/api/upload-multiple"), ("POST", "/api/proxy-image"), ("POST", "/api/parse-url"), ("POST", "/api/import/preview"),
                 ("POST", "/api/import/execute"), ("POST", "/api/import/photo-search"), ("POST", "/api/import/set-photo"), ("POST", "/api/promo/create"), ("POST", "/api/categories"),
                 ("POST", "/api/orders/1/status"), ("POST", "/api/orders/1/payment-resolution"), ("GET", "/api/promo/list"), ("GET", "/api/import/template"), ("GET", "/api/import/photo-stats")):
        assert c.open(u, method=m, json={} if m == "POST" else None, headers=h).status_code == 401, u


@pytest.mark.parametrize("cookie", [{"admin": True}, {"admin": True, "admin_sid": "abc"}, {"admin_token": "guess"}, {"admin_token": ""}, {"admin_token": 1}, {"admin_token": ["x"]}, {"admin_token": None}])
def test_pre_2f_or_invented_session_contents_open_nothing(flask_app, cookie):
    make_admin()
    c = raw(flask_app)
    with c.session_transaction() as s:
        s.update(cookie)
    assert c.get("/admin").status_code == 302


# ================================================================== accounts
def test_password_hashes_are_salted_scrypt_and_never_returned(client):
    a, b = aa.hash_password(NEW_PW), aa.hash_password(NEW_PW)
    assert a != b and a.startswith("scrypt:32768:8:3$") and NEW_PW not in a and len(a) <= 255
    sign_in(client)
    text = client.get("/admin/users/api/list").get_data(as_text=True)
    assert "admin" in text and "scrypt" not in text and "hash" not in text


@pytest.mark.parametrize("pw", ["", None, 12345678901234, "short", "a" * 20, "password1234", "admin1234567", "qwertyqwerty1", "x" * 129, "xx-bohdan-2027-zz"])
def test_weak_passwords_are_refused(pw):
    assert aa.password_problem(pw, "bohdan")


def api(c, path, **body):
    return c.post("/admin/users/api/" + path, json=body, headers={"X-CSRFToken": fetch_csrf(c)})


def test_full_life_of_an_account(flask_app):
    owner, man = raw(flask_app), raw(flask_app)
    sign_in(owner)
    assert api(owner, "create", username="Olena", new_password=NEW_PW, current_password="wrong").status_code == 403
    assert api(owner, "create", username="Olena", new_password=NEW_PW, current_password=PW).status_code == 200
    assert api(owner, "create", username="OLENA", new_password=NEW_PW, current_password=PW).status_code == 409
    r = login(man, NEW_PW, "olena")
    assert r.status_code == 302 and r.headers["Location"].endswith("/admin/users/password")
    # a temporary password opens only the password page
    assert man.get("/admin").status_code == 302 and man.get("/admin/catalog/api/brands").status_code == 403
    assert man.post("/api/categories", json={"name": "Q"}, headers={"X-CSRFToken": fetch_csrf(man)}).status_code == 401
    assert api(man, "password", current_password=NEW_PW, new_password=NEW_PW).status_code == 400
    assert api(man, "password", current_password=NEW_PW, new_password="marble-Wagon-58-quiet").status_code == 200
    assert man.get("/admin").status_code == 200
    # a manager cannot manage accounts or read the log
    assert man.get("/admin/users/api/list").status_code == 403 and man.get("/admin/users/api/audit").status_code == 403
    for path in ("create", "1/block", "1/reset-password", "1/make-manager"):
        assert api(man, path, username="evil", new_password=NEW_PW, current_password="marble-Wagon-58-quiet").status_code == 403
    assert {u["username"] for u in owner.get("/admin/users/api/list").get_json()["users"]} == {"admin", "olena"}


def test_blocking_works_at_once_and_unblocking_needs_the_owner_password(flask_app):
    owner, man = raw(flask_app), raw(flask_app)
    sign_in(owner)
    uid = make_admin("ivan", role="manager")
    sign_in(man, "ivan")
    assert man.get("/admin").status_code == 200
    assert api(owner, f"{uid}/block").status_code == 200
    assert man.get("/admin").status_code == 302                                   # the open session is dead immediately
    assert login(raw(flask_app), username="ivan").status_code == 401
    assert api(owner, f"{uid}/unblock").status_code == 403
    assert api(owner, f"{uid}/unblock", current_password=PW).status_code == 200
    assert man.get("/admin").status_code == 302                                   # old session does not come back to life
    assert login(raw(flask_app), username="ivan").status_code == 302


def test_an_inactive_account_is_refused_even_if_its_session_row_was_not_revoked(flask_app):
    c = raw(flask_app)
    sign_in(c)
    run_sql("UPDATE admin_user SET is_active = false")                            # e.g. changed directly in the database
    assert c.get("/admin").status_code == 302


def test_blocked_and_unknown_accounts_look_the_same_from_outside(flask_app):
    make_admin()
    make_admin("gone", active=False)
    strip = lambda r: re.sub(r'name="csrf_token" value="[^"]+"|name="csrf-token" content="[^"]+"', "", r.get_data(as_text=True))
    a, b, c = (login(raw(flask_app), pw, u) for pw, u in ((PW, "gone"), (PW, "nobody"), ("wrong", "admin")))
    assert a.status_code == b.status_code == c.status_code == 401 and strip(a) == strip(b) == strip(c)


def test_the_last_owner_cannot_be_lost(flask_app):
    a, b = raw(flask_app), raw(flask_app)
    sign_in(a)
    sign_in(b, "second")
    ida, idb = make_admin(), make_admin("second")
    for act in ("block", "make-manager", "reset-password"):
        assert api(a, f"{ida}/{act}", current_password=PW, new_password=NEW_PW).status_code == 409      # not on yourself
    # two owners demote each other at the same moment: exactly one wins
    ha, hb = {"X-CSRFToken": fetch_csrf(a)}, {"X-CSRFToken": fetch_csrf(b)}
    res, bar = [], threading.Barrier(2)

    def go(c, h, target):
        bar.wait()
        res.append(c.post(f"/admin/users/api/{target}/make-manager", json={"current_password": PW}, headers=h).status_code)
    ts = [threading.Thread(target=go, args=x) for x in ((a, ha, idb), (b, hb, ida))]
    [t.start() for t in ts], [t.join() for t in ts]
    assert res.count(200) == 1 and shop_count("admin_user", "role='owner' AND is_active") == 1, res


def test_reset_password_signs_out_and_forces_a_new_password(flask_app):
    owner, man = raw(flask_app), raw(flask_app)
    sign_in(owner)
    uid = make_admin("ivan", role="manager")
    sign_in(man, "ivan")
    assert api(owner, f"{uid}/reset-password", current_password=PW, new_password=NEW_PW).status_code == 200
    assert man.get("/admin").status_code == 302 and login(raw(flask_app), username="ivan").status_code == 401
    assert login(raw(flask_app), NEW_PW, "ivan").headers["Location"].endswith("/admin/users/password")


def test_command_line_creates_the_first_owner_and_recovers_access(flask_app):
    run = flask_app.test_cli_runner()
    assert run.invoke(args=["admin", "create-owner", "marko"], input="short\nshort\n").exit_code != 0
    r = run.invoke(args=["admin", "create-owner", "Marko"], input=f"{NEW_PW}\n{NEW_PW}\n")
    assert r.exit_code == 0 and NEW_PW not in r.output
    c = raw(flask_app)
    for _ in range(aa.MAX_PAIR):
        login(c, "wrong", "marko")
    assert login(c, NEW_PW, "marko").status_code == 429
    other = "cobalt-Otter-33-field"
    assert run.invoke(args=["admin", "reset-password", "marko"], input=f"{other}\n{other}\n").exit_code == 0
    assert login(c, other, "marko").status_code == 302
    assert "marko\towner\tactive" in run.invoke(args=["admin", "list"]).output


# ================================================================== brute force
def test_five_failures_lock_the_login_for_that_address_only_and_expire(flask_app):
    make_admin()
    c = raw(flask_app)
    assert [login(c, "wrong", ip="198.51.100.1").status_code for _ in range(6)] == [401] * 5 + [429]
    assert login(c, PW, ip="198.51.100.1").status_code == 429                     # even the right password
    assert login(raw(flask_app), PW, ip="198.51.100.2").status_code == 302        # the real owner elsewhere is not locked out
    run_sql("UPDATE admin_login_attempt SET created_at = created_at - interval '16 minutes'")
    assert login(c, PW, ip="198.51.100.1").status_code == 302


def test_success_resets_the_counter(flask_app):
    make_admin()
    for _ in range(3):
        c = raw(flask_app)
        assert [login(c, "wrong").status_code for _ in range(4)] == [401] * 4
        assert login(c, PW).status_code == 302


def test_one_address_trying_many_logins_and_many_addresses_trying_one_login(flask_app):
    make_admin()
    c = raw(flask_app)
    codes = [login(c, "wrong", f"user{i}", ip="198.51.100.9").status_code for i in range(aa.MAX_IP + 1)]
    assert codes == [401] * aa.MAX_IP + [429]
    codes = [login(c, "wrong", "admin", ip=f"203.0.113.{i}").status_code for i in range(aa.MAX_LOGIN + 1)]
    assert codes == [401] * aa.MAX_LOGIN + [429]


def test_parallel_guesses_cannot_exceed_the_limit(flask_app):
    make_admin()
    clients = [raw(flask_app) for _ in range(12)]
    forms = [{"username": "admin", "password": f"wrong{i}", "csrf_token": fetch_csrf(c)} for i, c in enumerate(clients)]
    res, bar = [], threading.Barrier(12)

    def go(c, f):
        bar.wait()
        res.append(c.post("/admin/login", data=f).status_code)
    ts = [threading.Thread(target=go, args=x) for x in zip(clients, forms)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert sorted(res) == [401] * aa.MAX_PAIR + [429] * (12 - aa.MAX_PAIR)


def test_the_login_field_is_not_stored_in_clear(flask_app):
    make_admin()
    login(raw(flask_app), "x", "my-real-password-by-mistake")
    dump = str(q("SELECT * FROM admin_login_attempt")) + str(q("SELECT * FROM admin_audit_log"))
    assert "my-real" not in dump


def test_reauthentication_shares_the_same_limit(flask_app):
    owner = raw(flask_app)
    sign_in(owner)
    for _ in range(aa.MAX_PAIR):
        assert api(owner, "create", username="aaa", new_password=NEW_PW, current_password="wrong").status_code == 403
    assert api(owner, "create", username="aaa", new_password=NEW_PW, current_password=PW).status_code == 403
    assert shop_count("admin_user", "username='aaa'") == 0


def test_the_per_minute_limiter_is_configured_for_the_login_form():
    src = open(os.path.join(ROOT, "admin_accounts.py"), encoding="utf-8").read()
    assert re.search(r'route\("/admin/login"[^\n]+\n\s+@limiter\.limit\("5 per minute", methods=\["POST"\]\)', src)


# ================================================================== sessions and cookies
def cookie_of(c):
    return c.get_cookie("session").value


def test_login_gives_a_new_session_and_drops_what_was_planted_before(flask_app):
    make_admin()
    c = raw(flask_app)
    with c.session_transaction() as s:
        s["planted"] = "x"
    old = fetch_csrf(c)
    login(c)
    with c.session_transaction() as s:
        assert "planted" not in s and len(s["admin_token"]) >= 43
        token = s["admin_token"]
    assert c.post("/api/categories", json={"name": "Z"}, headers={"X-CSRFToken": old}).status_code == 400
    stored = q("SELECT token_hash FROM admin_session")
    assert len(stored) == 1 and token not in str(stored)


def test_a_copied_cookie_is_useless_after_logout(flask_app):
    make_admin()
    c, thief = raw(flask_app), raw(flask_app)
    login(c)
    thief.set_cookie("session", cookie_of(c))
    assert thief.get("/admin").status_code == 200
    assert c.post("/admin/logout", data={"csrf_token": fetch_csrf(c)}).status_code == 302
    assert c.get("/admin").status_code == 302 and thief.get("/admin").status_code == 302


def test_password_change_ends_other_sessions_but_not_this_one(flask_app):
    a, b = raw(flask_app), raw(flask_app)
    sign_in(a), sign_in(b)
    assert api(a, "password", current_password=PW, new_password=NEW_PW).status_code == 200
    assert a.get("/admin").status_code == 200 and b.get("/admin").status_code == 302


@pytest.mark.parametrize("column,age,alive", [("last_seen_at", 59, True), ("last_seen_at", 61, False), ("created_at", 11 * 60 + 59, True), ("created_at", 12 * 60 + 1, False)])
def test_idle_and_absolute_expiry(flask_app, column, age, alive):
    c = raw(flask_app)
    sign_in(c)
    run_sql(f"UPDATE admin_session SET {column} = :t", t=datetime.utcnow() - timedelta(minutes=age))
    assert (c.get("/admin").status_code == 200) is alive


def test_activity_extends_the_idle_time(flask_app):
    c = raw(flask_app)
    sign_in(c)
    run_sql("UPDATE admin_session SET last_seen_at = :t", t=datetime.utcnow() - timedelta(minutes=30))
    c.get("/admin")
    assert datetime.utcnow() - q("SELECT last_seen_at FROM admin_session")[0][0] < timedelta(minutes=1)


def test_cookie_flags(flask_app, monkeypatch):
    c = raw(flask_app)
    flags = c.get("/api/csrf-token").headers["Set-Cookie"]
    assert "HttpOnly" in flags and "SameSite=Lax" in flags


@pytest.mark.parametrize("env,secure", [("production", True), ("staging", True), ("", True), ("testing", False)])
def test_cookie_is_https_only_outside_local_environments(env, secure):
    code = "import app; print('SECURE=%s' % app.app.config['SESSION_COOKIE_SECURE'])"
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                       env=dict(os.environ, APP_ENV=env, CLEVER_SKIP_STARTUP_TASKS="1"))
    assert f"SECURE={secure}" in r.stdout, r.stderr[-500:]


def test_personal_and_admin_pages_are_never_cached(flask_app):
    c = raw(flask_app)
    sign_in(c)
    for p in ("/admin", "/admin/users/", "/admin/users/password", "/admin/login", "/account"):
        assert "no-store" in c.get(p).headers["Cache-Control"], p
    sw = open(os.path.join(ROOT, "static", "sw.js"), encoding="utf-8").read()
    assert "startsWith('/static/')" in sw and "cache.add('/')" not in sw and "'/'," not in sw


# ================================================================== audit log
def log():
    return [tuple(r) for r in q("SELECT actor, action, result, target, detail FROM admin_audit_log ORDER BY id")]


def test_who_did_what_is_recorded_without_values(flask_app):
    make_admin("petro", role="manager")
    c = raw(flask_app)
    login(c, "wrong", "petro")
    login(c, PW, "petro")
    h = {"X-CSRFToken": fetch_csrf(c)}
    c.post("/api/categories", json={"name": "Секретна назва"}, headers=h)
    c.post("/api/orders/99999/status", json={"status": "нове"}, headers=h)
    c.post("/admin/catalog/api/brands", json={"name": "Nike"}, headers=h)
    c.post("/admin/logout", data={"csrf_token": h["X-CSRFToken"]})
    rows = log()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("petro", "login", "failed"), ("petro", "login", "ok"), ("petro", "api_categories_create", "http:200"), ("petro", "update_order_status", "http:404"),
        ("petro", rows[4][1], "http:201"), ("petro", "logout", "ok")]
    assert rows[2][3] == "POST /api/categories" and rows[2][4] == "fields: name"
    assert "Секретна" not in str(rows) and PW not in str(rows)
    assert q("SELECT count(*) FROM admin_audit_log WHERE admin_id IS NOT NULL AND session_tag IS NOT NULL")[0][0] == 5


def test_refused_account_actions_are_recorded(flask_app):
    man = raw(flask_app)
    sign_in(man, "petro", role="manager")
    api(man, "1/block")
    assert log()[-1][:3] == ("petro", "act", "refused:not_owner")


def test_the_log_has_no_write_or_delete_endpoint():
    for r in shop.app.url_map.iter_rules():
        if "audit" in r.rule:
            assert not (r.methods & UNSAFE)


# ================================================================== customers (found during the audit)
def test_empty_email_account_can_neither_be_created_nor_list_orders_without_an_email(client):
    for email in ("", "   ", "x", "a@b", "a b@c.de"):
        assert client.post("/register", json={"email": email, "password": "secret1", "name": "X"}).status_code == 400, email
    run_sql("DELETE FROM \"user\" WHERE email = ''")
    run_sql("INSERT INTO \"user\" (email, password_hash, name) VALUES ('', 'x', 'Old')")       # such an account may already exist
    run_sql("INSERT INTO \"order\" (customer_name, customer_phone, customer_email, delivery, items, total_price, status) VALUES ('S', '+380500000000', '', 'd', '[]', 777, 'нове')")
    try:
        uid, oid = q("SELECT id FROM \"user\" WHERE email = ''")[0][0], q('SELECT max(id) FROM "order"')[0][0]
        with client.session_transaction() as s:
            s["user_id"] = uid
        assert f"Замовлення #{oid}" not in client.get("/account").get_data(as_text=True)
    finally:
        run_sql("DELETE FROM \"user\" WHERE email = ''")


@pytest.mark.parametrize("target,ok", [("/checkout", True), ("/c/jeans?page=2", True), ("//evil.example", False), ("/\\evil.example", False), ("https://evil.example", False), ("javascript:alert(1)", False), ("/a\r\nb", False)])
def test_login_redirect_stays_on_this_site(client, target, ok):
    from urllib.parse import quote
    from werkzeug.security import generate_password_hash
    run_sql("DELETE FROM \"user\" WHERE email = 'synthetic-2f@example.invalid'")
    run_sql("INSERT INTO \"user\" (email, password_hash, name) VALUES ('synthetic-2f@example.invalid', :h, 'T')", h=generate_password_hash("secret1", method="pbkdf2:sha256:1000"))
    r = client.post("/login?redirect=" + quote(target), json={"email": "synthetic-2f@example.invalid", "password": "secret1"})
    run_sql("DELETE FROM \"user\" WHERE email = 'synthetic-2f@example.invalid'")
    assert r.get_json()["redirect"] == (target if ok else "/account")


@pytest.mark.parametrize("points", [-1000, 0, "5", 1.5, True, None])
def test_bonuses_cannot_be_minted_with_a_negative_amount(client, points):
    run_sql("DELETE FROM user_bonus WHERE user_id IN (SELECT id FROM \"user\" WHERE email='synthetic-b@example.invalid')")
    run_sql("DELETE FROM \"user\" WHERE email='synthetic-b@example.invalid'")
    run_sql("INSERT INTO \"user\" (email, password_hash) VALUES ('synthetic-b@example.invalid', 'x')")
    uid = q("SELECT id FROM \"user\" WHERE email='synthetic-b@example.invalid'")[0][0]
    run_sql("INSERT INTO user_bonus (user_id, points, total_earned, total_spent) VALUES (:u, 10, 10, 0)", u=uid)
    with client.session_transaction() as s:
        s["user_id"] = uid
    r = client.post("/api/bonus/spend", json={"points": points}, headers={"X-CSRFToken": fetch_csrf(client)})
    left = q("SELECT points FROM user_bonus WHERE user_id=:u", u=uid)[0][0]
    run_sql("DELETE FROM user_bonus WHERE user_id=:u", u=uid)
    run_sql("DELETE FROM \"user\" WHERE id=:u", u=uid)
    assert r.status_code == 400 and left == 10


def test_health_check_does_not_publish_internal_errors(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("postgresql://user:secret@10.0.0.5/db")
    monkeypatch.setattr(shop.db.session, "execute", boom)
    r = client.get("/api/health")
    assert r.status_code == 503 and "secret" not in r.get_data(as_text=True) and "10.0.0.5" not in r.get_data(as_text=True)
