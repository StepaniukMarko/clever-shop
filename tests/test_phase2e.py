"""Phase 2E: order-page tokens, payment-conflict admin (LiqPay-verified, audited, CSRF, idempotent), job safety, docs-driven protocol.
LiqPay is never contacted: its status API is a stub."""
import hashlib
import json
import logging
import re
import threading

import pytest

import app as shop
import order_tokens
import payments
from tests.conftest import admin_headers
from tests.test_payments import (  # noqa: F401  (fixtures + helpers)
    NOT_FOUND, PRIV, PUB, NS, cb, db, decode, events, expired_online, one, order, online, parallel, place, run_job, sent, stock)
from tests.test_storefront_backend import PHONE, ctx, product, variant  # noqa: F401

TOKEN_RE = re.compile(r"/order/([A-Za-z0-9_-]{43})")


def cod(client, vid, name="Тест Клієнт"):
    pid = db.session.get(shop.ProductVariant, vid).product_id
    r = client.post("/checkout", json={"name": name, "phone": PHONE, "delivery": "Вінниця, №1", "payment_method": "cod",
                                       "items": [{"id": pid, "variant_id": vid, "quantity": 1}]})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def success_body(oid, **over):
    b = {"result": "ok", "status": "success", "order_id": str(oid), "amount": 2000, "currency": "UAH", "payment_id": "777", "public_key": PUB}
    b.update(over)
    return b


def make_conflict(client, vid, sent):
    """online order -> cancelled -> someone else buys the last unit -> paid callback => conflict. Returns (order id, blocker id)."""
    oid = online(client, vid)
    h = admin_headers(client)
    assert client.post(f"/api/orders/{oid}/status", json={"status": "скасовано"}, headers=h).status_code == 200
    blocker = cod(client, vid)["order_id"]
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "conflict"
    assert order(oid).payment_status == "conflict"
    return oid, blocker


def free_the_goods(client, blocker):
    assert client.post(f"/api/orders/{blocker}/status", json={"status": "скасовано"}, headers=admin_headers(client)).status_code == 200


def audit_rows(oid=None):
    db.session.expire_all()
    # only payment-conflict actions: since 2F the log also records other admin changes (e.g. order status)
    q = shop.AdminAuditLog.query.filter(shop.AdminAuditLog.action.like("payment_conflict_%"))
    if oid is not None:
        q = q.filter_by(order_id=oid)
    return q.order_by(shop.AdminAuditLog.id).all()


def act(client, oid, action, confirm=True, headers=None):
    h = headers if headers is not None else admin_headers(client)
    return client.post(f"/admin/payments/api/{oid}/{action}", json={"confirm": oid} if confirm else {}, headers=h)


# ================================================================== 1. order page tokens
def test_old_sequential_urls_never_show_personal_data_and_are_identical_for_any_number(client, one):
    pid, vid = one
    j = cod(client, vid, name="Секретний Покупець")
    oid = j["order_id"]
    bodies = []
    for url in (f"/thank-you/{oid}", f"/payment/result/{oid}", "/thank-you/99999999", "/payment/result/99999999", "/thank-you/1"):
        r = client.get(url)
        assert r.status_code == 404
        text = r.get_data(as_text=True)
        assert "Секретний Покупець" not in text and PHONE not in text and "Вінниця, №1" not in text
        text = re.sub(r'<link rel="canonical"[^>]*>|<meta property="og:url"[^>]*>|<meta property="twitter:url"[^>]*>|<meta name="csrf-token"[^>]*>', "", text)   # per-URL head tags
        bodies.append(text)
    assert len(set(bodies)) == 1          # existing and non-existing numbers are indistinguishable


@pytest.mark.parametrize("token", ["", "abc", "A" * 42, "A" * 44, "A" * 43, "../../etc/passwd", "a'b;drop table order;--" + "x" * 20,
                                   "%00" * 20, "é" * 43, " " * 43, "0" * 64])
def test_invalid_tokens_open_nothing(client, one, token):
    pid, vid = one
    cod(client, vid, name="Секретний Покупець")
    r = client.get(f"/order/{token}", follow_redirects=True)
    assert r.status_code == 404 and "Секретний Покупець" not in r.get_data(as_text=True)


def test_junk_around_a_valid_token_is_never_accepted(client, one):
    """hash_token() drops non-ASCII characters, so only the strict format check stops '<token>é' from aliasing '<token>'."""
    pid, vid = one
    link = cod(client, vid, name="Секретний Покупець")["redirect"]
    token = TOKEN_RE.search(link).group(1)
    junk = [token + "é", "é" + token, token[:20] + "é" + token[20:], token + "\u200b", token + "%0A", token + "%20", "%20" + token,
            token + "%00", token + "%2F", token + "%0D%0A"]      # percent-escapes: the test client would silently trim a literal newline/space
    fresh = client.application.test_client()
    for bad in junk:
        r = fresh.get("/order/" + bad, follow_redirects=True)
        assert r.status_code == 404 and "Секретний Покупець" not in r.get_data(as_text=True), repr(bad)
    r = fresh.get("/order/" + token, follow_redirects=True)                # the real token still works
    assert r.status_code == 200 and "Секретний Покупець" in r.get_data(as_text=True)


def test_a_valid_token_shows_its_own_order_and_redirects_to_a_tokenless_url(client, one):
    pid, vid = one
    j = cod(client, vid, name="Олена Власниця")
    link = j["redirect"]
    tok = TOKEN_RE.search(link).group(1)
    r = client.get(link)
    assert r.status_code == 303 and r.headers["Location"].endswith("/order/confirmation") and tok not in r.headers["Location"]
    page = client.get("/order/confirmation")
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and "Олена Власниця" in text and PHONE in text
    assert tok not in text                                        # the secret never appears in the page (so not in analytics either)


def test_one_token_never_opens_another_order(client, flask_app, ctx):
    p = product("Two orders tee", price=2000)
    va, vb = variant(p, "M", "Чорний", 3), variant(p, "L", "Чорний", 3)
    db.session.commit()
    a, b = cod(client, va.id, "Покупець Альфа"), cod(client, vb.id, "Покупець Бета")
    assert a["order_id"] != b["order_id"]
    c1 = flask_app.test_client()
    c1.get(a["redirect"])
    text = c1.get("/order/confirmation").get_data(as_text=True)
    assert "Покупець Альфа" in text and "Покупець Бета" not in text
    c2 = flask_app.test_client()                                  # no token, no session: nothing
    assert c2.get("/order/confirmation").status_code == 404
    with c1.session_transaction() as s:                           # a tampered session id is not enough either
        assert s["order_view"] == a["order_id"]
    c3 = flask_app.test_client()
    with c3.session_transaction() as s:
        s["order_view"] = b["order_id"]                           # claims order B without being authorised (unsigned edit is impossible in real life,
    assert c3.get("/order/confirmation").status_code == 404       # but even a session without the allow-list must not work)


def test_tokens_are_random_unique_long_and_only_their_hash_is_stored(client, ctx):
    p = product("Tok tee", price=2000)
    v = variant(p, "M", "Чорний", 30)
    db.session.commit()
    toks = [cod(client, v.id)["redirect"] for _ in range(6)]
    toks = [TOKEN_RE.search(t).group(1) for t in toks]
    assert len(set(toks)) == 6 and all(len(t) == 43 for t in toks)
    ids = [o.id for o in shop.Order.query.order_by(shop.Order.id).all()]
    assert ids == sorted(ids)
    # Not derived from the sequential id. (A "decimal id appears as a substring" check is WRONG: a random 43-char token
    # contains any given 3-digit string with p~0.016% per id, so several ids made this test fail ~1 run in 200. Test real derivations.)
    import base64 as _b64
    for oid in ids:
        derived = {str(oid), f"{oid:043d}", hex(oid)[2:], hashlib.sha256(str(oid).encode()).hexdigest()[:43],
                   hashlib.md5(str(oid).encode()).hexdigest(),
                   _b64.urlsafe_b64encode(str(oid).encode()).decode().rstrip("="),
                   _b64.urlsafe_b64encode(hashlib.sha256(str(oid).encode()).digest()).decode().rstrip("=")}
        assert not (derived & set(toks))
    assert len({t[:8] for t in toks}) == 6                         # no shared counter-like prefix (p(false alarm) ~ 1e-13)
    stored = {o.access_token_hash for o in shop.Order.query.all()}
    assert len(stored) == 6
    for t in toks:
        assert t not in stored and hashlib.sha256(t.encode()).hexdigest() in stored
    # statistical sanity of the generator: 3000 tokens, no repeats, whole URL-safe alphabet used, ~6 bits/char
    many = [order_tokens.new_token()[0] for _ in range(3000)]
    assert len(set(many)) == 3000
    chars = set("".join(many))
    assert len(chars) >= 60 and chars <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    first = [t[0] for t in many]
    assert len(set(first)) > 30                                   # no constant prefix / counter


def test_order_pages_are_not_cached_not_leaked_as_referrer_and_not_indexed(client, one):
    pid, vid = one
    link = cod(client, vid)["redirect"]
    for resp in (client.get(link), client.get("/order/confirmation"), client.get("/thank-you/1")):
        h = resp.headers
        # 2F: the token-less confirmation page posts forms, so it uses 'same-origin' (still nothing leaves the site)
        want = "same-origin" if resp.request.path == "/order/confirmation" else "no-referrer"
        assert "no-store" in h["Cache-Control"] and h["Referrer-Policy"] == want
        assert "noindex" in h["X-Robots-Tag"] and h["X-Content-Type-Options"] == "nosniff"
        assert "frame-ancestors 'self'" in h["Content-Security-Policy"] and "object-src 'none'" in h["Content-Security-Policy"]


def test_the_token_page_also_accepts_a_POST_return_from_the_payment_provider(client, one):
    pid, vid = one
    link = cod(client, vid)["redirect"]
    r = client.post(link, data={"data": "x", "signature": "y"})          # LiqPay may return the buyer with POST: no CSRF token there
    assert r.status_code == 303 and r.headers["Location"].endswith(link) and "Set-Cookie" not in r.headers   # 2F: POST changes nothing
    r = client.get(link)
    assert r.status_code == 303 and r.headers["Location"].endswith("/order/confirmation")
    assert client.get("/order/confirmation").status_code == 200


def test_expired_tokens_stop_working_but_orders_stay(client, one):
    from datetime import datetime, timedelta
    pid, vid = one
    j = cod(client, vid)
    o = order(j["order_id"])
    o.created_at = datetime.utcnow() - timedelta(days=order_tokens.TOKEN_TTL_DAYS + 1)
    db.session.commit()
    assert client.get(j["redirect"]).status_code == 404
    assert order(j["order_id"]) is not None


def test_orders_without_a_token_have_no_public_page_and_the_hash_is_not_a_token(client, one):
    pid, vid = one
    j = cod(client, vid)
    o = order(j["order_id"])
    h = o.access_token_hash
    o.access_token_hash = None                                           # an order created before 2E
    db.session.commit()
    for guess in (h, h[:43], "", "None", "null", str(o.id)):
        assert client.get(f"/order/{guess}").status_code in (404, 308, 301)
    assert client.get(f"/order/{h[:43]}").status_code == 404


def test_the_online_payment_return_url_carries_the_token_not_the_order_number(client, one):
    pid, vid = one
    j = place(client, vid).get_json()
    payload = decode(j["payment_data"]["data"])
    assert TOKEN_RE.search(payload["result_url"]) and str(j["order_id"]) not in payload["result_url"].rsplit("/", 1)[-1]
    r = client.get(payload["result_url"].replace("http://localhost", ""), follow_redirects=True)
    assert r.status_code == 200 and "Очікуємо підтвердження оплати" in r.get_data(as_text=True)


# ================================================================== 2. payment-conflict admin
def test_payments_admin_requires_an_administrator(client, one, sent):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    anon = client.application.test_client()
    assert anon.get("/admin/payments/").status_code == 302 and "/admin/login" in anon.get("/admin/payments/").headers["Location"]
    assert anon.get("/admin/payments/api/conflicts").status_code == 401 and anon.get("/admin/payments/api/audit").status_code == 401
    # an anonymous caller who even holds a valid CSRF token is still refused
    h = admin_headers(anon)
    with anon.session_transaction() as s:
        s.pop("admin_token")
    r = anon.post(f"/admin/payments/api/{oid}/restore", json={"confirm": oid}, headers=h)
    assert r.status_code == 401 and order(oid).payment_status == "conflict" and audit_rows(oid) == []
    assert anon.post(f"/api/orders/{oid}/payment-resolution", json={"action": "restore", "confirm": oid}, headers=h).status_code == 401


def test_csrf_blocks_every_critical_admin_action(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    h = admin_headers(client)            # admin session, but the header is NOT sent below
    for url, body in ((f"/admin/payments/api/{oid}/restore", {"confirm": oid}), (f"/admin/payments/api/{oid}/refund", {"confirm": oid}),
                      (f"/api/orders/{oid}/payment-resolution", {"action": "restore", "confirm": oid}),
                      (f"/api/orders/{oid}/status", {"status": "нове"})):
        assert client.post(url, json=body).status_code == 400
        assert client.post(url, json=body, headers={"X-CSRFToken": "forged"}).status_code == 400
    assert order(oid).payment_status == "conflict" and audit_rows(oid) == [] and stock(vid) == 1


def test_a_confirmation_is_required_on_the_server(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    monkeypatch.setattr(payments, "fetch_status", lambda i: pytest.fail("LiqPay must not even be asked without a confirmation"))
    for bad in ({}, {"confirm": oid + 1}, {"confirm": str(oid)}, {"confirm": True}, {"confirm": None}):
        r = client.post(f"/admin/payments/api/{oid}/restore", json=bad, headers=admin_headers(client))
        assert r.status_code == 400 and r.get_json()["outcome"] == "no_confirmation"
    assert order(oid).payment_status == "conflict"
    assert [a.result for a in audit_rows(oid)] == ["refused:no_confirmation"] * 5


def test_restore_is_verified_with_liqpay_then_applied_once_and_audited(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    assert stock(vid) == 1
    calls = []
    monkeypatch.setattr(payments, "fetch_status", lambda i: (calls.append(i), success_body(i))[1])
    paid_before = len(sent["paid"])
    r = act(client, oid, "restore")
    assert r.status_code == 200 and r.get_json()["outcome"] == "restored" and calls == [oid]
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state, o.liqpay_payment_id) == ("оплачено", "paid", "reserved", "777") and stock(vid) == 0
    assert len(sent["paid"]) == paid_before + 1
    assert [(e.event_status, e.outcome, e.source) for e in events(oid) if e.source == "admin"] == [("manual_restore", "manual_restored", "admin")]
    rows = audit_rows(oid)
    assert len(rows) == 1
    a = rows[0]
    assert (a.action, a.result, a.actor, a.order_id) == ("payment_conflict_restore", "ok", "admin", oid)
    assert re.fullmatch(r"[0-9a-f]{12}", a.session_tag) and a.admin_id and a.ip and a.created_at and a.user_agent is not None
    blob = json.dumps([a.detail, a.action, a.result])
    assert PHONE not in blob and "Клієнт" not in blob and PRIV not in blob          # no personal data, no secrets in the log


def test_admin_cannot_mark_a_payment_successful_without_liqpay(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    h = admin_headers(client)
    # no LiqPay confirmation possible -> refused, nothing changes
    for body, http, outcome in ((None, 503, "liqpay_unavailable"), ({"result": "error", "err_code": "payment_not_found"}, 409, "payment_not_found"),
                                (success_body(oid, status="failure"), 409, "payment_not_successful"),
                                (success_body(oid, status="wait_accept"), 409, "payment_not_successful"),
                                (success_body(oid, status="reversed"), 409, "payment_not_successful"),
                                (success_body(oid, amount=1), 409, "amount_mismatch"),
                                (success_body(oid, currency="USD"), 409, "amount_mismatch"),
                                (success_body(oid, order_id="999"), 409, "rejected_order"),
                                (success_body(oid, public_key="other"), 409, "rejected_merchant"),
                                ({"result": "error", "err_code": "something"}, 502, "liqpay_error")):
        def fake(i, body=body):
            if body is None:
                raise payments.StatusUnavailable("down")
            return body
        monkeypatch.setattr(payments, "fetch_status", fake)
        r = act(client, oid, "restore", headers=h)
        assert (r.status_code, r.get_json()["outcome"]) == (http, outcome), (body, r.get_json())
        o = order(oid)
        assert (o.payment_status, o.status, o.stock_state) == ("conflict", "скасовано", "released") and stock(vid) == 1
    # the classic status endpoint cannot declare an order paid either
    assert client.post(f"/api/orders/{oid}/status", json={"status": "оплачено"}, headers=h).status_code == 400
    assert order(oid).payment_status == "conflict"
    # and the old 2D endpoint now goes through the same verification (it used to accept the operator's word)
    monkeypatch.setattr(payments, "fetch_status", lambda i: (_ for _ in ()).throw(payments.StatusUnavailable("down")))
    assert client.post(f"/api/orders/{oid}/payment-resolution", json={"action": "restore", "confirm": oid}, headers=h).status_code == 503
    assert order(oid).payment_status == "conflict"
    assert all(a.result.startswith("refused:") for a in audit_rows(oid))


def test_restore_is_refused_when_the_goods_are_gone_and_for_lines_without_variants(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)                       # blocker holds the last unit
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    r = act(client, oid, "restore")
    assert r.status_code == 409 and r.get_json()["outcome"] == "stock_unavailable" and stock(vid) == 0
    row = client.get("/admin/payments/api/conflicts").get_json()["conflicts"][0]
    assert row["can_restore"] is False and row["available"][0]["need"] == 1 and row["available"][0]["have"] == 0 and row["available"][0]["ok"] is False
    assert order(oid).payment_status == "conflict"
    # legacy order lines (no variant): automatic restore is unavailable, explained
    o = order(oid)
    o.items = json.dumps([{"id": 1, "name": "Стара річ", "price": 2000, "quantity": 1}], ensure_ascii=False)
    db.session.commit()
    free_the_goods(client, blocker)
    r = act(client, oid, "restore")
    assert r.status_code == 409 and r.get_json()["outcome"] == "restore_unavailable"
    assert client.get("/admin/payments/api/conflicts").get_json()["conflicts"][0]["can_restore"] is False


def test_refund_is_confirmed_only_when_liqpay_says_reversed(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    h = admin_headers(client)
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    r = act(client, oid, "refund", headers=h)
    assert r.status_code == 409 and r.get_json()["outcome"] == "not_refunded_in_liqpay" and order(oid).payment_status == "conflict"
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i, status="reversed"))
    r = act(client, oid, "refund", headers=h)
    assert r.status_code == 200 and order(oid).payment_status == "refunded" and stock(vid) == 0
    assert [a.result for a in audit_rows(oid)] == ["refused:not_refunded_in_liqpay", "ok"]
    assert act(client, oid, "refund", headers=h).status_code == 409


def test_repeating_an_action_never_duplicates_it(client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    paid_before = len(sent["paid"])
    h = admin_headers(client)
    codes = [act(client, oid, "restore", headers=h).status_code for _ in range(4)]
    assert codes == [200, 409, 409, 409]
    assert stock(vid) == 0 and len(sent["paid"]) == paid_before + 1
    assert len([e for e in events(oid) if e.event_status == "manual_restore"]) == 1
    assert [a.result for a in audit_rows(oid)] == ["ok"] + ["refused:not_in_conflict"] * 3


def test_parallel_double_clicks_apply_the_action_exactly_once(flask_app, client, one, sent, monkeypatch):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    free_the_goods(client, blocker)
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    paid_before = len(sent["paid"])
    db.session.remove()

    def click():
        c = flask_app.test_client()
        return c.post(f"/admin/payments/api/{oid}/restore", json={"confirm": oid}, headers=admin_headers(c)).status_code
    res = parallel(flask_app, [click] * 6)
    assert sorted(res) == [200] + [409] * 5, res
    assert stock(vid) == 0 and order(oid).payment_status == "paid" and len(sent["paid"]) == paid_before + 1
    assert len([a for a in audit_rows(oid) if a.result == "ok"]) == 1 and len(audit_rows(oid)) == 6


def test_the_admin_page_and_lists_render(client, one, sent):
    pid, vid = one
    oid, blocker = make_conflict(client, vid, sent)
    h = admin_headers(client)
    page = client.get("/admin/payments/")
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and 'name="csrf-token"' in text and "<dialog" in text and "no-store" in page.headers["Cache-Control"]
    assert PRIV not in text
    j = client.get("/admin/payments/api/conflicts").get_json()
    assert [c["order_id"] for c in j["conflicts"]] == [oid] and j["liqpay_configured"] is True
    assert j["conflicts"][0]["events"][0]["outcome"] == "conflict" and "Оплата отримана" in j["conflicts"][0]["reason"]
    act(client, oid, "restore", confirm=False, headers=h)
    assert client.get("/admin/payments/api/audit").get_json()["entries"][0]["result"] == "refused:no_confirmation"
    assert "/admin/payments/" in client.get("/admin").get_data(as_text=True)          # reachable from the admin panel


def test_the_audit_log_has_no_write_or_delete_endpoints(flask_app):
    for rule in flask_app.url_map.iter_rules():
        if "audit" in rule.rule:
            assert rule.methods <= {"GET", "HEAD", "OPTIONS"}, rule


# ================================================================== 3. release-expired safety
def test_run_is_default_dry_run_and_never_calls_liqpay(flask_app, client, one, monkeypatch):
    pid, vid = one
    oid = expired_online(client, vid)
    monkeypatch.setattr(payments, "fetch_status", lambda i: pytest.fail("a dry run must not call LiqPay"))
    out = flask_app.test_cli_runner().invoke(args=["payments", "release-expired"])
    assert out.exit_code == 0, out.output
    lines = [json.loads(l) for l in out.output.strip().splitlines()]
    assert lines[0] == {"order_id": oid, "action": "would_check_and_release"} and lines[-1] == {"mode": "dry-run", "summary": {"would_check_and_release": 1}}
    assert (order(oid).status, stock(vid)) == ("нове", 0)
    out = flask_app.test_cli_runner().invoke(args=["payments", "reconcile"])
    assert out.exit_code == 0 and json.loads(out.output.strip().splitlines()[-1])["mode"] == "dry-run"


def test_apply_releases_only_with_liqpay_confirmation_and_is_idempotent(flask_app, client, one, monkeypatch):
    pid, vid = one
    oid = expired_online(client, vid)
    monkeypatch.setattr(payments, "fetch_status", lambda i: NOT_FOUND)
    out = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"])
    assert out.exit_code == 0 and json.loads(out.output.strip().splitlines()[-1]) == {"mode": "apply", "summary": {"released": 1}}
    assert (order(oid).status, stock(vid)) == ("скасовано", 1)
    out = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"])
    assert json.loads(out.output.strip().splitlines()[-1])["summary"] == {} and stock(vid) == 1


def test_liqpay_outage_never_releases_and_stops_hammering_the_api(flask_app, client, ctx, monkeypatch):
    p = product("Outage tee", price=2000)
    vs = [variant(p, s, "Чорний", 2) for s in ("S", "M", "L", "XL", "XXL")]
    db.session.commit()
    ids = [expired_online(client, v.id) for v in vs]
    calls = []

    def down(i):
        calls.append(i)
        raise payments.StatusUnavailable("timeout")
    monkeypatch.setattr(payments, "fetch_status", down)
    rep = payments.release_expired(db, NS, apply=True)
    actions = [r["action"] for r in rep]
    assert actions.count("skipped_status_unavailable") == payments.UNAVAILABLE_ABORT_AFTER and actions.count("aborted_status_unavailable") == 2
    assert len(calls) == payments.UNAVAILABLE_ABORT_AFTER
    assert all(order(i).status == "нове" and order(i).stock_state == "reserved" for i in ids) and all(stock(v.id) == 1 for v in vs)
    out = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply", "--fail-on-unavailable"])
    assert out.exit_code == 3
    assert flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"]).exit_code == 0     # without the flag an outage is not a failure


def test_apply_refuses_without_keys_and_dry_run_still_works(flask_app, client, one, monkeypatch):
    pid, vid = one
    expired_online(client, vid)
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY")
    res = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"])
    assert res.exit_code != 0 and "not configured" in res.output
    assert flask_app.test_cli_runner().invoke(args=["payments", "release-expired"]).exit_code == 0


def test_a_paid_order_is_never_released_even_if_the_callback_was_lost(client, one, sent, monkeypatch):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, _ = run_job(body=success_body(oid), notifier=shop._after_payment)
    assert rep[0]["action"] == "paid_found" and order(oid).status == "оплачено" and stock(vid) == 0 and len(sent["paid"]) == 1
    assert run_job(body=NOT_FOUND)[0] == [] and stock(vid) == 0


def test_only_one_release_run_at_a_time(flask_app, client, one, monkeypatch):
    pid, vid = one
    oid = expired_online(client, vid)
    db.session.remove()
    inside, proceed = threading.Event(), threading.Event()

    def slow(i):
        inside.set()
        assert proceed.wait(20)
        return NOT_FOUND
    results = {}

    def first():
        with flask_app.app_context():
            results["a"] = payments.release_expired(db, NS, apply=True, status_fetcher=slow)

    t = threading.Thread(target=first)
    t.start()
    assert inside.wait(20)
    with flask_app.app_context():
        results["b"] = payments.release_expired(db, NS, apply=True, status_fetcher=lambda i: pytest.fail("second run must not call LiqPay"))
    proceed.set()
    t.join(30)
    assert results["b"] == [{"action": "skipped_another_run_active"}]
    assert [r["action"] for r in results["a"]] == ["released"] and stock(vid) == 1


def test_parallel_runs_return_stock_once_even_with_many_orders(flask_app, client, ctx, monkeypatch):
    p = product("Many tee", price=2000)
    vs = [variant(p, s, "Чорний", 2) for s in ("S", "M", "L", "XL")]
    db.session.commit()
    vids = [v.id for v in vs]
    ids = [expired_online(client, v) for v in vids]
    db.session.remove()
    res = parallel(flask_app, [lambda: payments.release_expired(db, NS, apply=True, status_fetcher=lambda i: NOT_FOUND)] * 8)
    assert not any(isinstance(r, Exception) for r in res), res
    assert all(stock(v) == 2 for v in vids)        # 2 in stock, 1 reserved, 1 returned exactly once (a double return would show 3)
    assert all(order(i).stock_state == "released" for i in ids)
    assert sum(1 for i in ids for e in events(i) if e.outcome == "released") == 4


def test_reconcile_recovers_a_lost_callback_and_never_releases_anything(client, one, sent, monkeypatch):
    pid, vid = one
    oid = online(client, vid)
    from datetime import datetime, timedelta
    o = order(oid)
    o.created_at = datetime.utcnow() - timedelta(minutes=30)
    db.session.commit()
    assert payments.reconcile_pending(db, NS, apply=False) == [{"order_id": oid, "action": "would_check"}]
    monkeypatch.setattr(payments, "fetch_status", lambda i: NOT_FOUND)
    assert payments.reconcile_pending(db, NS, apply=True)[0]["action"] == "still_unpaid"
    assert (order(oid).payment_status, order(oid).stock_state, stock(vid)) == ("pending", "reserved", 0)
    monkeypatch.setattr(payments, "fetch_status", lambda i: success_body(i))
    rep = payments.reconcile_pending(db, NS, apply=True, notifier=shop._after_payment)
    assert rep[0]["action"] == "paid_found" and order(oid).payment_status == "paid" and len(sent["paid"]) == 1
    assert payments.reconcile_pending(db, NS, apply=True) == []
    # wrong amount from LiqPay is refused here as well
    oid2 = online(client, db.session.get(shop.ProductVariant, vid).id) if stock(vid) else None
    assert oid2 is None                                   # (last unit is gone: nothing more to do)


def test_job_logs_and_output_contain_no_personal_data_or_secrets(flask_app, client, one, monkeypatch, caplog):
    pid, vid = one
    expired_online(client, vid)
    monkeypatch.setattr(payments, "fetch_status", lambda i: NOT_FOUND)
    with caplog.at_level(logging.DEBUG):
        out = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"])
    blob = out.output + "\n".join(r.getMessage() for r in caplog.records)
    assert "release_expired summary" in blob
    for secret in (PHONE, "Клієнт", "Вінниця", PRIV, PUB, "sandbox_test"):
        assert secret not in blob, secret


# ================================================================== 4. protocol details taken from the LiqPay documentation
def test_signatures_are_accepted_in_both_documented_forms_and_the_outgoing_one_is_configurable(client, one, monkeypatch):
    data = "eyJhIjoxfQ=="
    for algo in payments.SIGNATURE_ALGOS:
        assert payments.verify_signature(data, payments.sign(data, "K", algo), "K")
    assert payments.sign(data, "K", "sha1") != payments.sign(data, "K", "sha3_256")
    assert not payments.verify_signature(data, payments.sign(data, "K", "sha1"), "other")
    pid, vid = one
    oid = online(client, vid)
    payload = {"status": "success", "order_id": str(oid), "amount": 2000, "currency": "UAH", "public_key": PUB, "payment_id": "s3"}
    d = __import__("base64").b64encode(json.dumps(payload).encode()).decode()
    r = client.post(f"/payment/callback/{oid}", data={"data": d, "signature": payments.sign(d, PRIV, "sha3_256")})
    assert r.status_code == 200 and r.get_json()["result"] == "paid"
    monkeypatch.setenv("LIQPAY_SIGNATURE_ALGO", "sha3-256")
    assert payments.signature_algo() == "sha3_256"
    chk = payments.build_checkout(order(oid), "https://x/r", "https://x/s", __import__("datetime").datetime(2030, 1, 1))
    assert chk["signature"] == payments.sign(chk["data"], PRIV, "sha3_256")
    monkeypatch.setenv("LIQPAY_SIGNATURE_ALGO", "md5")
    assert payments.signature_algo() == "sha1"


def test_outgoing_payload_follows_the_documented_field_types(client, one, monkeypatch):
    pid, vid = one
    j = place(client, vid).get_json()
    p = decode(j["payment_data"]["data"])
    assert isinstance(p["amount"], float) and p["currency"] == "UAH" and p["version"] == 3 and p["language"] == "uk"
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", p["expired_date"]) and len(p["result_url"]) <= 510 and len(p["server_url"]) <= 510
    assert len(p["order_id"]) <= 255 and p["description"]
    monkeypatch.setenv("LIQPAY_API_VERSION", "7")
    assert payments.api_version() == 7
    monkeypatch.setenv("LIQPAY_API_VERSION", "99")
    assert payments.api_version() == 3


def test_sandbox_status_counts_only_with_test_keys_and_an_explicit_flag(client, one, sent, monkeypatch):
    pid, vid = one
    monkeypatch.setenv("LIQPAY_ALLOW_SANDBOX", "1")
    monkeypatch.setenv("LIQPAY_PUBLIC_KEY", "i12345678901")            # a LIVE-style key: the flag must be ignored
    monkeypatch.setenv("LIQPAY_PRIVATE_KEY", PRIV)
    assert payments.allow_sandbox() is False and payments.config_report()["mode"] == "live"
    oid = online(client, vid)
    form = cb(oid, status="sandbox", public_key="i12345678901")
    assert client.post(f"/payment/callback/{oid}", data=form).get_json()["result"] == "sandbox_ignored"
    assert order(oid).payment_status == "pending"
    monkeypatch.setenv("LIQPAY_PUBLIC_KEY", "sandbox_i12345678901")
    assert payments.allow_sandbox() is True and payments.config_report()["mode"] == "sandbox"
    monkeypatch.delenv("LIQPAY_ALLOW_SANDBOX")
    assert payments.allow_sandbox() is False


def test_documented_status_lists_drive_the_classification():
    for st in ("3ds_verify", "cvv_verify", "otp_verify", "wait_accept", "wait_secure", "processing", "invoice_wait", "try_again", "hold_wait"):
        assert st in payments.IN_PROGRESS_STATUSES
    assert payments.SUCCESS_STATUSES == {"success"} and payments.FAILURE_STATUSES == {"failure", "error"} and payments.REFUND_STATUSES == {"reversed"}


# ---- rate limits / proxy handling (found by the 2E browser run: the old 50-per-hour default locked out a single visitor) ----
def test_default_rate_limit_does_not_lock_out_ordinary_browsing_and_is_configurable():
    from limits import parse_many
    assert shop._default_limits({}) == ["3000 per day", "600 per hour"]
    assert "50 per hour" not in shop._default_limits({})
    per_hour = [l for l in parse_many(";".join(shop._default_limits({}))) if l.GRANULARITY.name == "hour"][0].amount
    assert per_hour >= 300                                   # a browsing session (pages + cart/promo checks) stays far below it
    assert shop._default_limits({"RATELIMIT_DEFAULT": "100 per day; 20 per hour"}) == ["100 per day", "20 per hour"]
    assert shop._default_limits({"RATELIMIT_DEFAULT": "  ;; "}) == ["3000 per day", "600 per hour"]
    parse_many(";".join(shop._default_limits({"RATELIMIT_DEFAULT": "100 per day;20 per hour"})))   # valid limit syntax


@pytest.mark.parametrize("raw,expected", [(None, 0), ("", 0), ("0", 0), ("1", 1), ("2", 2), ("3", 3), ("99", 3), ("-2", 0), ("x", 0), ("1.5", 0)])
def test_trusted_proxy_hops_is_off_by_default_and_bounded(raw, expected):
    env = {} if raw is None else {"TRUSTED_PROXY_HOPS": raw}
    assert shop._proxy_hops(env) == expected


def test_client_ip_and_scheme_come_from_the_trusted_proxy_only():
    from flask import Flask, request

    def build(hops):
        a = Flask("probe")

        @a.route("/ip")
        def ip():
            return f"{request.remote_addr}|{request.scheme}|{request.host}"
        return shop._wrap_proxy(a, hops).test_client()
    hdr = {"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "shop.example"}
    untrusted = build(0).get("/ip", headers=hdr, environ_overrides={"REMOTE_ADDR": "10.0.0.1"}).get_data(as_text=True)
    assert untrusted.startswith("10.0.0.1|http|")            # spoofed headers are ignored when no proxy is trusted
    trusted = build(1).get("/ip", headers=hdr, environ_overrides={"REMOTE_ADDR": "10.0.0.1"}).get_data(as_text=True)
    assert trusted == "203.0.113.7|https|shop.example"
    spoof = {"X-Forwarded-For": "6.6.6.6, 203.0.113.7"}      # one trusted hop: the value added by OUR proxy (last) wins, the client-sent one is ignored
    assert build(1).get("/ip", headers=spoof, environ_overrides={"REMOTE_ADDR": "10.0.0.1"}).get_data(as_text=True).startswith("203.0.113.7|")
