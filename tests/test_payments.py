"""Phase 2D: LiqPay payments — configuration, checkout, signed callback, state machine, reservation, expiry job, concurrency.
LiqPay is never contacted: callbacks are signed locally with the test key from conftest, the status API is a stub."""
import glob
import base64
import json
import os
import threading
from datetime import datetime, timedelta

import pytest

import app as shop
import payments
from catalog.storefront import StockError
from tests.conftest import admin_headers
from tests.test_storefront_backend import PHONE, ctx, product, variant  # noqa: F401  (fixture + helpers)

db = shop.db
NS = shop.catalog_ns
PRIV = os.environ["LIQPAY_PRIVATE_KEY"]
PUB = os.environ["LIQPAY_PUBLIC_KEY"]


# ------------------------------------------------------------------ helpers
def cb(oid, status="success", amount=2000, currency="UAH", payment_id="pay-1", **over):
    payload = {"status": status, "order_id": str(oid), "amount": amount, "currency": currency, "public_key": PUB,
               "action": "pay", "payment_id": payment_id}
    payload.update(over)
    payload = {k: v for k, v in payload.items() if v is not None}
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"data": data, "signature": payments.sign(data, PRIV)}


@pytest.fixture()
def sent(monkeypatch):
    box = {"paid": [], "alerts": []}
    monkeypatch.setattr(shop, "_notify_telegram", lambda *a, **k: box["paid"].append(a))
    monkeypatch.setattr(shop, "_alert_admin", lambda text: box["alerts"].append(text))
    return box


@pytest.fixture()
def one(ctx):
    p = product("PAY tee", brand="Nike", price=2000)
    v = variant(p, "M", "Чорний", 1)
    db.session.commit()
    return p.id, v.id


def place(client, vid, qty=1, method="online", **extra):
    pid = db.session.get(shop.ProductVariant, vid).product_id
    body = {"name": "Тест Клієнт", "phone": PHONE, "delivery": "Вінниця, №1", "payment_method": method,
            "items": [{"id": pid, "variant_id": vid, "quantity": qty}]}
    body.update(extra)
    return client.post("/checkout", json=body)


def stock(vid):
    db.session.expire_all()
    return db.session.get(shop.ProductVariant, vid).stock


def order(oid):
    db.session.expire_all()
    return db.session.get(shop.Order, oid)


def events(oid):
    db.session.expire_all()
    return shop.PaymentEvent.query.filter_by(order_id=oid).all()


def online(client, vid):
    r = place(client, vid)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()["order_id"]


def admin(client):
    client._csrf = admin_headers(client)


def set_status(client, oid, status):
    return client.post(f"/api/orders/{oid}/status", json={"status": status}, headers=getattr(client, "_csrf", None) or admin_headers(client))


def decode(data):
    return json.loads(base64.b64decode(data))


# ------------------------------------------------------------------ configuration: no fallback, no leaks
def test_no_hardcoded_liqpay_credentials_or_fallbacks_in_source():
    src = open(shop.__file__, encoding="utf-8").read() + open(payments.__file__, encoding="utf-8").read().split("PLACEHOLDER_KEYS")[0]
    assert "LIQPAY_PRIVATE_KEY', 'sandbox" not in src and 'LIQPAY_PRIVATE_KEY", "sandbox' not in src
    assert "os.environ.get('LIQPAY_PUBLIC_KEY'," not in src and "sandbox_xxxx" not in src and "sandbox_i0000" not in src


@pytest.mark.parametrize("pub,priv", [("", ""), ("k", ""), ("", "k"), ("sandbox_i00000000000", "real"), ("real", "sandbox_xxxxxxxxxxxxxxxxxxxxxxxx")])
def test_missing_or_placeholder_keys_mean_not_configured(monkeypatch, pub, priv):
    monkeypatch.setenv("LIQPAY_PUBLIC_KEY", pub)
    monkeypatch.setenv("LIQPAY_PRIVATE_KEY", priv)
    assert payments.credentials() is None and payments.is_configured() is False


def test_config_report_and_cli_never_print_key_values(monkeypatch, flask_app):
    monkeypatch.setenv("LIQPAY_PUBLIC_KEY", "pub-SECRET-1234")
    monkeypatch.setenv("LIQPAY_PRIVATE_KEY", "priv-SECRET-5678")
    out = flask_app.test_cli_runner().invoke(args=["payments", "check-config"]).output
    assert "online_payments_enabled: True" in out
    assert "SECRET" not in out and "1234" not in out and "5678" not in out
    assert "SECRET" not in json.dumps(payments.config_report())


def test_online_checkout_is_blocked_without_keys_before_any_order_or_reservation(client, one, monkeypatch):
    pid, vid = one
    monkeypatch.delenv("LIQPAY_PUBLIC_KEY")
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY")
    r = place(client, vid)
    assert r.status_code == 503 and r.get_json()["code"] == "payment_unavailable" and "Онлайн-оплата" in r.get_json()["error"]
    assert shop.Order.query.count() == 0 and stock(vid) == 1
    assert place(client, vid, method="cod").status_code == 200          # cash on delivery keeps working


def test_callback_is_unavailable_without_keys(client, one, monkeypatch):
    pid, vid = one
    oid = online(client, vid)
    form = cb(oid)
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY")
    assert client.post(f"/payment/callback/{oid}", data=form).status_code == 503
    assert order(oid).payment_status == "pending"


# ------------------------------------------------------------------ checkout: payment methods, promo, server-side amount
def test_online_checkout_builds_a_signed_liqpay_payload_from_server_data(client, one):
    pid, vid = one
    r = place(client, vid, total=1, items_total=1)
    j = r.get_json()
    assert j["payment_required"] is True
    d = j["payment_data"]
    assert payments.verify_signature(d["data"], d["signature"], PRIV)
    p = decode(d["data"])
    assert p["amount"] == 2000.0 and p["currency"] == "UAH" and p["order_id"] == str(j["order_id"])
    assert p["public_key"] == PUB and p["action"] == "pay" and p["expired_date"]
    assert p["server_url"].endswith(f"/payment/callback/{j['order_id']}")
    assert PRIV not in d["data"] and PRIV not in json.dumps(j)
    o = order(j["order_id"])
    assert (o.payment_method, o.stock_state, o.payment_status, o.status) == ("online", "reserved", "pending", "нове")
    assert o.reserved_until > datetime.utcnow() + timedelta(minutes=10)


def test_tampered_prices_from_the_browser_do_not_change_the_amount(client, one):
    pid, vid = one
    body = {"name": "Тест", "phone": PHONE, "delivery": "x", "payment_method": "online", "total": 1,
            "items": [{"id": pid, "variant_id": vid, "quantity": 1, "price": 1, "total": 1}]}
    j = client.post("/checkout", json=body).get_json()
    assert decode(j["payment_data"]["data"])["amount"] == 2000.0 and order(j["order_id"]).total_price == 2000


def test_cod_absent_and_invalid_methods(client, ctx):
    p = product("M tee", price=2000)
    vs = [variant(p, s, "Чорний", 5) for s in ("M", "L")]
    db.session.commit()
    r = place(client, vs[0].id, method="cod")
    assert r.status_code == 200 and "payment_required" not in r.get_json()
    o = order(r.get_json()["order_id"])
    assert (o.payment_method, o.reserved_until, o.stock_state) == ("cod", None, "reserved")
    body = {"name": "Тест", "phone": PHONE, "delivery": "x", "items": [{"id": p.id, "variant_id": vs[1].id, "quantity": 1}]}
    assert order(client.post("/checkout", json=body).get_json()["order_id"]).payment_method == "cod"      # absent -> cod
    assert place(client, vs[1].id, method="bitcoin").status_code == 400
    assert place(client, vs[1].id, method="").status_code == 200


def test_checkout_with_and_without_promo_code(client, ctx):
    p = product("Promo tee", price=2000)
    v = variant(p, "M", "Чорний", 9)
    db.session.add(shop.PromoCode(code="SAVE10", discount_type="percent", discount_value=10, active=True))
    db.session.commit()
    plain = place(client, v.id).get_json()
    assert decode(plain["payment_data"]["data"])["amount"] == 2000.0 and plain["discount"] == 0
    promo = place(client, v.id, promo_code="save10").get_json()
    assert decode(promo["payment_data"]["data"])["amount"] == 1800.0 and promo["discount"] == 200
    assert order(promo["order_id"]).total_price == 1800
    db.session.expire_all()
    assert shop.PromoCode.query.filter_by(code="SAVE10").one().current_uses == 1
    cod = place(client, v.id, method="cod", promo_code="SAVE10").get_json()
    assert order(cod["order_id"]).total_price == 1800


def test_unavailable_stock_never_reaches_liqpay(client, one):
    pid, vid = one
    online(client, vid)
    r = place(client, vid)                                   # already sold out: rejected while building the order lines
    assert r.status_code == 400 and "payment_data" not in r.get_json() and shop.Order.query.count() == 1


def test_promo_validation_works_from_the_storefront_without_a_csrf_token(client, ctx):
    db.session.add(shop.PromoCode(code="SAVE10", discount_type="percent", discount_value=10, active=True))
    db.session.commit()
    r = client.post("/api/promo/validate", json={"code": "save10", "amount": 2000})
    assert r.status_code == 200 and r.get_json()["discount"] == 200 and r.get_json()["new_total"] == 1800
    assert client.post("/api/promo/validate", json={"code": "NOPE", "amount": 2000}).status_code == 404
    assert client.post("/api/promo/validate", data="not json", content_type="text/plain").status_code == 404
    assert client.post("/api/promo/validate", json={"code": "SAVE10", "amount": "abc"}).status_code == 400


def test_admin_alerts_need_both_telegram_variables_and_have_no_fallback_chat(monkeypatch):
    calls = []
    monkeypatch.setattr(shop.requests, "post", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    shop._alert_admin("x")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    shop._alert_admin("x")
    assert calls == []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    shop._alert_admin("x")
    assert len(calls) == 1 and calls[0][1]["data"]["chat_id"] == "1"


# ------------------------------------------------------------------ CSRF scope
def test_csrf_exemption_is_limited_to_the_callback_endpoint(flask_app, client, one):
    assert flask_app.config["WTF_CSRF_ENABLED"] is True
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).status_code == 200      # no CSRF token needed, signature is
    admin(client)
    assert client.post(f"/api/orders/{oid}/payment-resolution", json={"action": "refunded"}).status_code == 400   # no CSRF token
    r = client.post("/api/upload", data={})                                                 # browser-facing POST still needs CSRF
    assert r.status_code == 400
    exempt = {r.endpoint for r in flask_app.url_map.iter_rules() if "payment" in r.rule and "callback" in r.rule}
    assert exempt == {"payment_callback"}


# ------------------------------------------------------------------ callback: authenticity
def test_valid_success_callback_marks_paid_once(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    r = client.post(f"/payment/callback/{oid}", data=cb(oid))
    assert r.status_code == 200 and r.get_json() == {"status": "ok", "result": "paid"}
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state) == ("оплачено", "paid", "reserved") and o.paid_at and o.liqpay_payment_id == "pay-1"
    assert stock(vid) == 0 and len(sent["paid"]) == 1 and sent["alerts"] == []
    assert [(e.event_status, e.outcome) for e in events(oid)] == [("success", "paid")]


@pytest.mark.parametrize("mutate", ["bad_sig", "tampered_data", "missing_sig", "missing_data", "garbage_payload"])
def test_invalid_or_forged_callbacks_are_rejected_and_change_nothing(client, one, sent, mutate):
    pid, vid = one
    oid = online(client, vid)
    form = cb(oid)
    if mutate == "bad_sig":
        form["signature"] = base64.b64encode(b"x" * 20).decode()
    elif mutate == "tampered_data":
        form["data"] = cb(oid, amount=1)["data"]               # old signature, different data
    elif mutate == "missing_sig":
        form.pop("signature")
    elif mutate == "missing_data":
        form.pop("data")
    else:
        d = base64.b64encode(b"not json").decode()
        form = {"data": d, "signature": payments.sign(d, PRIV)}
    assert client.post(f"/payment/callback/{oid}", data=form).status_code == 400
    o = order(oid)
    assert (o.status, o.payment_status) == ("нове", "pending") and events(oid) == [] and sent["paid"] == []


def test_signature_uses_the_official_algorithm():
    data = base64.b64encode(b'{"a":1}').decode()
    import hashlib
    expected = base64.b64encode(hashlib.sha1(("K" + data + "K").encode()).digest()).decode()
    assert payments.sign(data, "K") == expected and payments.verify_signature(data, expected, "K")
    assert not payments.verify_signature(data, expected, "other") and not payments.verify_signature(data, "", "K")


@pytest.mark.parametrize("kw,outcome", [
    (dict(amount=1999.99), "rejected_amount"), (dict(amount=1), "rejected_amount"), (dict(amount=None), "rejected_amount"),
    (dict(amount="abc"), "rejected_amount"), (dict(currency="USD"), "rejected_currency"), (dict(currency=None), "rejected_currency"),
    (dict(public_key="someone-else"), "rejected_merchant"), (dict(extra_order_id=None), None)])
def test_amount_currency_merchant_and_order_binding(client, one, sent, kw, outcome):
    pid, vid = one
    oid = online(client, vid)
    kw = dict(kw)
    if "extra_order_id" in kw:
        kw.pop("extra_order_id"); kw["order_id"] = "999999"; outcome = "rejected_order"
    r = client.post(f"/payment/callback/{oid}", data=cb(oid, **kw))
    assert r.status_code == 200 and r.get_json()["result"] == outcome
    o = order(oid)
    assert (o.status, o.payment_status) == ("нове", "pending") and sent["paid"] == []


def test_unknown_order_number_is_acknowledged_without_side_effects(client, one, sent):
    assert client.post("/payment/callback/987654", data=cb(987654)).get_json()["result"] == "unknown_order"
    assert shop.PaymentEvent.query.count() == 0


def test_a_rejected_delivery_never_blocks_the_later_correct_one(client, one, sent, monkeypatch):
    """Bad amount first, then the same payment id with the right amount -> must be accepted, not called a duplicate."""
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, amount=1)).get_json()["result"] == "rejected_amount"
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, amount=1)).get_json()["result"] == "rejected_amount"   # retry, still rejected
    assert order(oid).payment_status == "pending"
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "paid"
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "duplicate"
    assert [e.outcome for e in events(oid)] == ["paid"] and len(sent["paid"]) == 1


def test_delivery_rejected_because_of_misconfigured_merchant_is_accepted_after_the_fix(client, one, sent, monkeypatch):
    pid, vid = one
    oid = online(client, vid)
    form = cb(oid, public_key="the-wrong-merchant")
    assert client.post(f"/payment/callback/{oid}", data=form).get_json()["result"] == "rejected_merchant"
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "paid"           # LiqPay retry after the fix
    assert order(oid).payment_status == "paid" and len(events(oid)) == 1


# ------------------------------------------------------------------ callback: statuses and idempotency
def test_duplicate_callbacks_are_idempotent(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    results = [client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] for _ in range(4)]
    assert results == ["paid", "duplicate", "duplicate", "duplicate"]
    assert len(sent["paid"]) == 1 and len(events(oid)) == 1 and stock(vid) == 0


def test_second_distinct_success_is_flagged_as_possible_double_payment(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    client.post(f"/payment/callback/{oid}", data=cb(oid, payment_id="A"))
    r = client.post(f"/payment/callback/{oid}", data=cb(oid, payment_id="B"))
    assert r.get_json()["result"] == "already_paid" and len(sent["paid"]) == 1
    assert len(sent["alerts"]) == 1 and "ДРУГИЙ" in sent["alerts"][0]


def test_failed_payment_keeps_order_open_and_a_retry_can_still_succeed(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status="failure", payment_id="f1", err_code="card_declined")).get_json()["result"] == "failed"
    o = order(oid)
    assert (o.payment_status, o.status, o.stock_state) == ("failed", "нове", "reserved") and stock(vid) == 0
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, payment_id="ok1")).get_json()["result"] == "paid"
    assert order(oid).payment_status == "paid"


def test_finalized_payment_cannot_be_downgraded_by_failure_or_in_progress_callbacks(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    client.post(f"/payment/callback/{oid}", data=cb(oid))
    for st in ("failure", "error", "wait_accept", "processing", "sandbox", "whatever"):
        client.post(f"/payment/callback/{oid}", data=cb(oid, status=st, payment_id="x-" + st))
    o = order(oid)
    assert (o.status, o.payment_status) == ("оплачено", "paid") and len(sent["paid"]) == 1


@pytest.mark.parametrize("st", ["wait_accept", "wait_secure", "processing", "3ds_verify", "unknown_status"])
def test_in_progress_and_unknown_statuses_change_nothing(client, one, sent, st):
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status=st)).get_json()["result"] == "ignored_status"
    assert (order(oid).status, order(oid).payment_status) == ("нове", "pending")


def test_sandbox_status_is_ignored_unless_explicitly_allowed(client, one, sent, monkeypatch):
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status="sandbox")).get_json()["result"] == "sandbox_ignored"
    assert order(oid).payment_status == "pending"
    monkeypatch.setenv("LIQPAY_ALLOW_SANDBOX", "1")
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status="sandbox", payment_id="s2")).get_json()["result"] == "paid"


def test_reversed_after_payment_marks_refunded_and_alerts(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    client.post(f"/payment/callback/{oid}", data=cb(oid))
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status="reversed", payment_id="r1")).get_json()["result"] == "refunded"
    assert order(oid).payment_status == "refunded" and len(sent["alerts"]) == 1
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, payment_id="again")).get_json()["result"] == "ignored_final"
    assert order(oid).payment_status == "refunded"


def test_reversed_on_unpaid_order_is_ignored(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, status="reversed")).get_json()["result"] == "ignored_status"
    assert order(oid).payment_status == "pending"


def test_late_callback_after_the_window_still_pays_if_stock_is_still_reserved(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    o = order(oid)
    o.reserved_until = datetime.utcnow() - timedelta(hours=5)
    db.session.commit()
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "paid"
    assert (order(oid).stock_state, stock(vid)) == ("reserved", 0)


# ------------------------------------------------------------------ cancelled orders and late payments
def test_payment_after_cancel_restores_the_order_only_when_goods_are_available(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    admin(client)
    assert set_status(client, oid, "скасовано").status_code == 200 and stock(vid) == 1
    r = client.post(f"/payment/callback/{oid}", data=cb(oid))
    assert r.get_json()["result"] == "paid_restored"
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state) == ("оплачено", "paid", "reserved") and stock(vid) == 0 and len(sent["paid"]) == 1


def test_payment_after_cancel_with_goods_gone_becomes_a_conflict_not_a_sale(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    admin(client)
    set_status(client, oid, "скасовано")
    other = place(client, vid, method="cod").get_json()["order_id"]                 # someone else takes the last item
    assert stock(vid) == 0
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "conflict"
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state) == ("скасовано", "conflict", "released") and o.payment_note
    assert stock(vid) == 0 and order(other).status == "нове" and len(sent["paid"]) == 1 and "🚨" in sent["alerts"][0]   # 1 = the COD order's own new-order notice, none for the conflicting payment
    # a repeat of the same callback changes nothing and does not alert again
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "duplicate" and len(sent["alerts"]) == 1


def test_cancelling_a_paid_order_flags_that_a_refund_is_needed_and_returns_stock_once(client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    client.post(f"/payment/callback/{oid}", data=cb(oid))
    admin(client)
    r = set_status(client, oid, "скасовано")
    assert r.get_json() == {"success": True, "refund_required": True} and stock(vid) == 1
    for _ in range(3):
        set_status(client, oid, "скасовано")
    assert stock(vid) == 1 and order(oid).payment_status == "paid"


def test_repeated_cancel_and_uncancel_never_double_return_or_double_take(client, one):
    pid, vid = one
    oid = place(client, vid, method="cod").get_json()["order_id"]
    admin(client)
    for _ in range(3):
        set_status(client, oid, "скасовано")
        assert stock(vid) == 1 and order(oid).stock_state == "released"
        assert set_status(client, oid, "підтверджено").status_code == 200
        assert stock(vid) == 0 and order(oid).stock_state == "reserved"
        assert set_status(client, oid, "відправлено").status_code == 200 and stock(vid) == 0
    place(client, vid, method="cod")                    # cannot: nothing left
    set_status(client, oid, "скасовано")
    taken = place(client, vid, method="cod").get_json()["order_id"]
    assert set_status(client, oid, "нове").status_code == 409 and order(oid).status == "скасовано" and stock(vid) == 0 and taken


def test_legacy_orders_without_payment_columns_keep_working(client, one):
    pid, vid = one
    oid = place(client, vid, method="cod").get_json()["order_id"]
    o = order(oid)
    o.payment_method = o.stock_state = o.reserved_until = None          # what a pre-2D row looks like
    db.session.commit()
    admin(client)
    assert set_status(client, oid, "скасовано").status_code == 200 and stock(vid) == 1 and order(oid).stock_state == "released"
    set_status(client, oid, "скасовано")
    assert stock(vid) == 1
    assert set_status(client, oid, "нове").status_code == 200 and stock(vid) == 0


# ------------------------------------------------------------------ expiry job (stubbed LiqPay status API)
def expired_online(client, vid):
    oid = online(client, vid)
    o = order(oid)
    o.reserved_until = datetime.utcnow() - timedelta(minutes=payments.GRACE_MINUTES + 30)
    db.session.commit()
    return oid


def run_job(apply=True, body=None, exc=None, **kw):
    calls = []

    def fetcher(order_id):
        calls.append(order_id)
        if exc:
            raise exc
        return body

    rep = payments.release_expired(db, NS, apply=apply, status_fetcher=fetcher, **kw)
    return rep, calls


NOT_FOUND = {"result": "error", "err_code": "payment_not_found"}


def test_job_dry_run_lists_candidates_and_touches_nothing(client, one):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, calls = run_job(apply=False)
    assert rep == [{"order_id": oid, "action": "would_check_and_release"}] and calls == []
    assert (order(oid).status, stock(vid)) == ("нове", 0)


def test_job_releases_only_after_liqpay_confirms_the_payment_is_not_made(client, one):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, calls = run_job(body=NOT_FOUND)
    assert calls == [oid] and rep[0]["action"] == "released"
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state) == ("скасовано", "expired", "released") and stock(vid) == 1
    assert [e.outcome for e in events(oid)] == ["released"]
    rep2, calls2 = run_job(body=NOT_FOUND)                                   # a second run finds nothing to do
    assert rep2 == [] and stock(vid) == 1


@pytest.mark.parametrize("body", [{"result": "ok", "status": "failure"}, {"result": "ok", "status": "error"}])
def test_job_releases_on_definitive_failure_statuses(client, one, body):
    pid, vid = one
    oid = expired_online(client, vid)
    assert run_job(body=body)[0][0]["action"] == "released" and stock(vid) == 1


def test_job_marks_paid_instead_of_releasing_when_liqpay_says_success(client, one, sent):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, _ = run_job(body={"result": "ok", "status": "success", "order_id": str(oid), "amount": 2000, "currency": "UAH",
                           "payment_id": "77", "public_key": PUB}, notifier=shop._after_payment)
    assert rep[0]["action"] == "paid_found" and rep[0]["outcome"] == "paid"
    o = order(oid)
    assert (o.status, o.payment_status, o.stock_state) == ("оплачено", "paid", "reserved") and stock(vid) == 0 and len(sent["paid"]) == 1


def test_job_success_with_wrong_amount_is_not_accepted_and_not_released(client, one, sent):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, _ = run_job(body={"result": "ok", "status": "success", "order_id": str(oid), "amount": 5, "currency": "UAH", "payment_id": "78"})
    assert rep[0]["outcome"] == "rejected_amount" and order(oid).status == "нове" and stock(vid) == 0


@pytest.mark.parametrize("body,exc", [(None, payments.StatusUnavailable("timeout")), ({"result": "ok", "status": "wait_accept"}, None),
                                       ({"result": "ok", "status": "processing"}, None), ({"result": "error", "err_code": "something_else"}, None),
                                       ({"weird": True}, None)])
def test_job_never_releases_when_status_is_unknown_in_progress_or_unreachable(client, one, body, exc):
    pid, vid = one
    oid = expired_online(client, vid)
    rep, _ = run_job(body=body, exc=exc)
    assert rep[0]["action"].startswith("skipped") and (order(oid).status, stock(vid), order(oid).stock_state) == ("нове", 0, "reserved")


def test_job_candidates_are_limited_to_expired_unpaid_online_orders(client, ctx):
    p = product("Cand tee", price=2000)
    vs = [variant(p, s, "Чорний", 3) for s in ("S", "M", "L", "XL")]
    db.session.commit()
    fresh = online(client, vs[0].id)                                                 # window still open
    cod = place(client, vs[1].id, method="cod").get_json()["order_id"]
    for oid in (cod,):
        order(oid).reserved_until = datetime.utcnow() - timedelta(days=2)
    legacy = online(client, vs[2].id)
    o = order(legacy)
    o.payment_method = None
    o.reserved_until = datetime.utcnow() - timedelta(days=2)
    confirmed = online(client, vs[3].id)
    o = order(confirmed)
    o.status, o.reserved_until = "підтверджено", datetime.utcnow() - timedelta(days=2)
    db.session.commit()
    rep, calls = run_job(body=NOT_FOUND)
    assert rep == [] and calls == []
    assert all(order(i).stock_state == "reserved" for i in (fresh, cod, legacy, confirmed))


def test_job_refuses_to_apply_without_credentials(flask_app, monkeypatch):
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY")
    res = flask_app.test_cli_runner().invoke(args=["payments", "release-expired", "--apply"])
    assert res.exit_code != 0 and "not configured" in res.output


def test_callback_after_job_release_restores_the_order_when_goods_remain(client, one, sent):
    pid, vid = one
    oid = expired_online(client, vid)
    run_job(body=NOT_FOUND)
    assert stock(vid) == 1
    assert client.post(f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"] == "paid_restored"
    o = order(oid)
    assert (o.status, o.payment_status, stock(vid)) == ("оплачено", "paid", 0)


# ------------------------------------------------------------------ frontend wiring
def test_checkout_page_has_a_single_submit_handler_that_sends_payment_method_and_promo():
    root = shop.app.root_path
    js = "".join(open(f, encoding="utf-8").read() for f in glob.glob(f"{root}/static/v3/js/*.js"))
    page = open(f"{root}/templates/checkout.html", encoding="utf-8").read()
    assert "'/checkout'" not in js and page.count("fetch('/checkout'") == 1          # no second script can intercept the submit (the 2C bug)
    body = page[page.index("el('checkout-form').onsubmit"):]
    assert "payment_method:" in body and "promo_code:" in body and "payment_data" in body
    assert "total: total" not in body and "price" not in body[body.index("items:"):body.index("payment_method:")]


def test_order_page_shows_the_real_payment_state(client, one, sent):
    pid, vid = one
    j = place(client, vid).get_json()
    oid, link = j["order_id"], j["redirect"]
    r = client.get(link, follow_redirects=True)
    assert r.status_code == 200 and "Очікуємо підтвердження оплати" in r.get_data(as_text=True)
    client.post(f"/payment/callback/{oid}", data=cb(oid))
    assert "Оплату отримано" in client.get(link, follow_redirects=True).get_data(as_text=True)



# ------------------------------------------------------------------ concurrency (real threads, real PostgreSQL row locks)
def parallel(flask_app, jobs):
    barrier = threading.Barrier(len(jobs))
    out = [None] * len(jobs)

    def runner(i, fn):
        with flask_app.app_context():
            barrier.wait()
            try:
                out[i] = fn()
            except Exception as e:                      # surfaced by the asserts below
                out[i] = e

    ts = [threading.Thread(target=runner, args=(i, f)) for i, f in enumerate(jobs)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    return out


def http(flask_app, method, url, **kw):
    c = flask_app.test_client()
    if kw.pop("admin", False):
        kw["headers"] = admin_headers(c)
    return getattr(c, method)(url, **kw)


def test_parallel_duplicate_callbacks_produce_exactly_one_payment(flask_app, client, one, sent):
    pid, vid = one
    oid = online(client, vid)
    db.session.remove()
    res = parallel(flask_app, [lambda: http(flask_app, "post", f"/payment/callback/{oid}", data=cb(oid)).get_json()["result"]] * 8)
    assert sorted(res) == ["duplicate"] * 7 + ["paid"], res
    assert len(sent["paid"]) == 1 and len(events(oid)) == 1 and (order(oid).payment_status, stock(vid)) == ("paid", 0)


def test_parallel_callback_vs_admin_cancel_always_ends_consistent(flask_app, client, ctx, sent):
    p = product("Race tee", price=2000)
    vs = [variant(p, "M", "Чорний", 1) for _ in range(1)]
    db.session.commit()
    vid = vs[0].id
    for i in range(12):
        oid = online(client, vid)
        db.session.remove()
        res = parallel(flask_app, [
            lambda: http(flask_app, "post", f"/payment/callback/{oid}", data=cb(oid, payment_id=f"p{i}")).status_code,
            lambda: http(flask_app, "post", f"/api/orders/{oid}/status", json={"status": "скасовано"}, admin=True).status_code])
        assert res[0] == 200 and res[1] in (200, 409), res
        o = order(oid)
        s = stock(vid)
        assert o.payment_status == "paid", (i, o.status, o.payment_status)
        assert (o.stock_state == "released") == (s == 1) and (o.stock_state == "reserved") == (s == 0), (i, o.stock_state, s)
        assert (o.stock_state == "released") == (o.status == "скасовано"), (i, o.status, o.stock_state)
        # reset for next iteration
        o = order(oid)
        if o.stock_state == "reserved":
            set_admin = http(flask_app, "post", f"/api/orders/{oid}/status", json={"status": "скасовано"}, admin=True)
        assert stock(vid) == 1


def test_parallel_job_vs_callback_never_leaves_paid_money_on_a_released_order(flask_app, client, ctx, sent):
    p = product("Job race tee", price=2000)
    v = variant(p, "M", "Чорний", 1)
    db.session.commit()
    vid = v.id
    for i in range(10):
        oid = expired_online(client, vid)
        db.session.remove()
        res = parallel(flask_app, [
            lambda: http(flask_app, "post", f"/payment/callback/{oid}", data=cb(oid, payment_id=f"j{i}")).status_code,
            lambda: len(payments.release_expired(db, NS, apply=True, status_fetcher=lambda _i: NOT_FOUND))])
        assert res[0] == 200 and not isinstance(res[1], Exception), res
        o = order(oid)
        s = stock(vid)
        assert o.payment_status == "paid" and o.status == "оплачено" and o.stock_state == "reserved" and s == 0, (i, o.status, o.payment_status, o.stock_state, s)
        db.session.expire_all()
        admin(client)
        set_status(client, oid, "скасовано")
        assert stock(vid) == 1


def test_parallel_release_jobs_return_stock_exactly_once(flask_app, client, one):
    pid, vid = one
    oid = expired_online(client, vid)
    db.session.remove()
    res = parallel(flask_app, [lambda: payments.release_expired(db, NS, apply=True, status_fetcher=lambda _i: NOT_FOUND)] * 6)
    assert not any(isinstance(r, Exception) for r in res), res
    assert stock(vid) == 1 and order(oid).status == "скасовано" and len(events(oid)) == 1


def test_parallel_admin_cancels_return_stock_once(flask_app, client, one):
    pid, vid = one
    oid = place(client, vid, method="cod").get_json()["order_id"]
    db.session.remove()
    res = parallel(flask_app, [lambda: http(flask_app, "post", f"/api/orders/{oid}/status", json={"status": "скасовано"}, admin=True).status_code] * 6)
    assert res == [200] * 6 and stock(vid) == 1


def test_parallel_checkouts_for_the_last_item_sell_it_once(flask_app, client, one):
    pid, vid = one
    db.session.remove()
    body = {"name": "Тест", "phone": PHONE, "delivery": "x", "payment_method": "online",
            "items": [{"id": pid, "variant_id": vid, "quantity": 1}]}
    res = parallel(flask_app, [lambda: http(flask_app, "post", "/checkout", json=body).status_code] * 8)
    assert res.count(200) == 1 and all(r in (400, 409) for r in res if r != 200), res     # loser: 400 (already sold out when read) or 409 (lost the race at reserve)
    assert stock(vid) == 0 and shop.Order.query.count() == 1


def test_parallel_checkouts_cannot_overspend_a_promo_code(flask_app, client, ctx):
    p = product("Promo tee", price=2000)
    vids = [variant(p, size, "Чорний", 1).id for size in ("S", "M", "L", "XL")]
    db.session.add(shop.PromoCode(code="ONCE", discount_type="percent", discount_value=10, max_uses=1))
    db.session.commit()
    vids = [v if v else None for v in vids]
    if None in vids:                                     # ids are assigned by the flush
        vids = [v.id for v in shop.ProductVariant.query.filter_by(product_id=p.id)]
    pid = p.id
    db.session.remove()
    body = lambda vid: {"name": "Тест", "phone": PHONE, "delivery": "Вінниця 1", "payment_method": "cod", "promo_code": "ONCE",
                        "items": [{"id": pid, "variant_id": vid, "quantity": 1}]}
    res = parallel(flask_app, [lambda v=v: http(flask_app, "post", "/checkout", json=body(v)) for v in vids])
    assert all(hasattr(r, "status_code") for r in res), res
    db.session.expire_all()
    totals = sorted(o.total_price for o in shop.Order.query)
    assert totals.count(1800) == 1 and all(t in (1800, 2000) for t in totals), (totals, [r.status_code for r in res])
    assert shop.PromoCode.query.filter_by(code="ONCE").one().current_uses == 1
