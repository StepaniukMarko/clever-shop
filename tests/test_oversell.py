"""Overselling protection: the stock check and the reservation happen on the server, atomically, also for products WITHOUT
variants (they have only a total, Product.stock). Real threads and real PostgreSQL row locks; synthetic data only."""
import json
import re

import pytest

import app as shop
import payments
from tests.conftest import admin_headers
from tests.test_payments import NOT_FOUND, NS, PHONE, cb, db, http, one, parallel, sent  # noqa: F401 (fixtures)
from tests.test_storefront_backend import ctx, product, variant  # noqa: F401

CANCEL, NEW = "скасовано", "нове"


@pytest.fixture()
def plain(ctx):
    """Factory: a product without variants, like all products imported from the old shop."""
    def make(stock, sizes="M", name="Plain", **kw):
        p = product(name, price=1000, sizes=sizes, **kw)
        p.stock = stock
        db.session.commit()
        return p.id
    return make


def left(pid):
    db.session.expire_all()
    return db.session.get(shop.Product, pid).stock


def body(*items, **extra):
    return {"name": "ТЕСТ", "phone": PHONE, "delivery": "ТЕСТ", "payment_method": "cod",
            "items": [{"id": i[0], "size": i[1], "quantity": i[2]} for i in items], **extra}


def orders():
    db.session.expire_all()
    return shop.Order.query.count()


def set_status(client, oid, status):
    return client.post(f"/api/orders/{oid}/status", json={"status": status}, headers=admin_headers(client))


# ------------------------------------------------------------------ insufficient, zero and negative stock
@pytest.mark.parametrize("stock", [0, -3, None])
def test_zero_negative_or_unknown_stock_cannot_be_ordered(client, plain, stock):
    pid = plain(stock)
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 400
    assert client.post("/api/quick-order", json={"name": "ТЕСТ", "phone": PHONE, "product_id": pid, "size": "M"}).status_code == 400
    assert client.post("/api/cart/validate", json={"items": [{"id": pid, "size": "M", "quantity": 1}]}).get_json()["ok"] is False
    assert left(pid) == stock and orders() == 0


def test_more_than_in_stock_is_refused_and_nothing_changes(client, plain):
    pid = plain(1)
    r = client.post("/checkout", json=body((pid, "M", 10)))
    assert r.status_code == 400 and "доступно 1" in r.get_json()["error"]
    assert left(pid) == 1 and orders() == 0


def test_sizes_of_one_product_share_its_total(client, plain):
    pid = plain(3, sizes="M,L")
    assert client.post("/checkout", json=body((pid, "M", 2), (pid, "L", 2))).status_code == 400
    assert left(pid) == 3
    assert client.post("/checkout", json=body((pid, "M", 2), (pid, "L", 1))).status_code == 200
    assert left(pid) == 0


@pytest.mark.parametrize("qty", [0, -1, -10, 11, "x", None, True, 1.5])
def test_bad_quantities_never_touch_stock(client, plain, qty):
    pid = plain(5)
    assert client.post("/checkout", json=body((pid, "M", qty))).status_code == 400
    assert left(pid) == 5 and orders() == 0


def test_client_cannot_switch_the_protection_off(client, plain):
    pid = plain(1)
    item = {"id": pid, "size": "M", "quantity": 3, "stock_from": None, "stock": 99, "price": 1, "variant_id": None}
    assert client.post("/checkout", json={**body(), "items": [item]}).status_code == 400
    assert left(pid) == 1


def test_sold_out_product_is_shown_as_unavailable(client, plain):
    pid = plain(1)
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 200
    db.session.expire_all()
    assert db.session.get(shop.Product, pid).is_available is False
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 400


def test_one_unavailable_line_rolls_back_the_whole_order(client, plain, one, monkeypatch):
    """Both lines pass the first check; the second reservation fails -> the first one must be returned."""
    a, b = plain(5, name="A"), plain(5, name="B")
    from catalog import storefront as sf
    real = sf.build_lines

    def sold_meanwhile(M, raw):
        out = real(M, raw)
        with db.engine.begin() as c:                     # another shopper, another connection
            c.execute(db.text("UPDATE product SET stock = 0 WHERE id = :i"), {"i": b})
        return out
    monkeypatch.setattr(sf, "build_lines", sold_meanwhile)
    r = client.post("/checkout", json=body((a, "M", 1), (b, "M", 1)))
    assert r.status_code == 409 and r.get_json()["code"] == "stock_changed"
    assert (left(a), left(b), orders()) == (5, 0, 0)


def test_product_that_got_variants_meanwhile_is_not_sold_from_the_old_total(client, plain, monkeypatch):
    pid = plain(5)
    from catalog import storefront as sf
    real = sf.build_lines

    def variants_added(M, raw):
        out = real(M, raw)
        with db.engine.begin() as c:
            c.execute(db.text("INSERT INTO product_variant (product_id, stock) VALUES (:i, 1)"), {"i": pid})
        return out
    monkeypatch.setattr(sf, "build_lines", variants_added)
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 409
    assert left(pid) == 5 and orders() == 0


# ------------------------------------------------------------------ concurrency
def test_two_simultaneous_orders_for_the_last_unit_only_one_passes(flask_app, plain):
    for _ in range(5):
        pid, before = plain(1), orders()
        db.session.remove()
        res = parallel(flask_app, [lambda: http(flask_app, "post", "/checkout", json=body((pid, "M", 1))).status_code] * 2)
        assert sorted(res) in ([200, 400], [200, 409]), res
        assert left(pid) == 0 and orders() == before + 1


def test_many_simultaneous_orders_sell_exactly_what_is_in_stock(flask_app, plain):
    pid = plain(3, sizes="M,L")
    db.session.remove()
    res = parallel(flask_app, [lambda i=i: http(flask_app, "post", "/checkout", json=body((pid, "ML"[i % 2], 1))).status_code for i in range(12)])
    assert res.count(200) == 3 and set(res) <= {200, 400, 409}, res
    assert left(pid) == 0 and orders() == 3


def test_checkout_and_quick_order_compete_for_the_same_unit(flask_app, plain):
    pid = plain(1)
    db.session.remove()
    quick = {"name": "ТЕСТ", "phone": PHONE, "product_id": pid, "size": "M"}
    res = parallel(flask_app, [lambda: http(flask_app, "post", "/checkout", json=body((pid, "M", 1))).status_code,
                               lambda: http(flask_app, "post", "/api/quick-order", json=quick).status_code] * 3)
    assert res.count(200) == 1, res
    assert left(pid) == 0 and orders() == 1


def test_opposite_line_order_does_not_deadlock(flask_app, ctx, plain):
    a, b = plain(40, name="A"), plain(40, name="B")
    db.session.remove()
    jobs = [lambda x=x: http(flask_app, "post", "/checkout", json=body(*x)).status_code
            for x in [((a, "M", 1), (b, "M", 1)), ((b, "M", 1), (a, "M", 1))] * 6]
    assert parallel(flask_app, jobs) == [200] * 12
    assert (left(a), left(b)) == (28, 28)


def test_mixed_order_reserves_variants_and_totals_together(client, ctx, plain):
    pid = plain(2)
    mp = product("Managed", price=500)
    v = variant(mp, "M", None, 2)
    db.session.commit()
    vid, mid = v.id, mp.id
    r = client.post("/checkout", json={**body((pid, "M", 1)), "items": [{"id": pid, "size": "M", "quantity": 1}, {"id": mid, "variant_id": vid, "quantity": 2}]})
    oid = r.get_json()["order_id"]
    assert (left(pid), db.session.get(shop.ProductVariant, vid).stock) == (1, 0)
    assert set_status(client, oid, CANCEL).status_code == 200
    assert (left(pid), db.session.get(shop.ProductVariant, vid).stock) == (2, 2)


# ------------------------------------------------------------------ cancel / restore
def test_cancel_returns_units_once_and_restoring_takes_them_again(client, plain):
    pid = plain(3)
    oid = client.post("/checkout", json=body((pid, "M", 2))).get_json()["order_id"]
    assert left(pid) == 1
    for _ in range(3):
        assert set_status(client, oid, CANCEL).status_code == 200
        assert left(pid) == 3
    for _ in range(2):
        assert set_status(client, oid, NEW).status_code == 200
        assert left(pid) == 1


def test_restoring_a_cancelled_order_is_refused_when_the_goods_are_gone(client, plain):
    pid = plain(1)
    oid = client.post("/checkout", json=body((pid, "M", 1))).get_json()["order_id"]
    set_status(client, oid, CANCEL)
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 200
    assert set_status(client, oid, NEW).status_code == 409
    assert left(pid) == 0 and db.session.get(shop.Order, oid).status == CANCEL


def test_quick_order_reserves_and_returns(client, plain):
    pid = plain(1)
    r = client.post("/api/quick-order", json={"name": "ТЕСТ", "phone": PHONE, "product_id": pid, "size": "M"})
    assert r.status_code == 200 and left(pid) == 0
    set_status(client, r.get_json()["order_id"], CANCEL)
    assert left(pid) == 1


def test_old_orders_that_never_took_stock_do_not_add_any_when_cancelled(client, plain):
    """Orders made by the old shop have the same fields but no stock_from mark."""
    pid = plain(4)
    o = shop.Order(customer_name="ТЕСТ", customer_phone=PHONE, total_price=1000, status=NEW,
                   items=json.dumps([{"id": pid, "name": "Plain", "price": 1000, "quantity": 2, "size": "M"}]))
    db.session.add(o)
    db.session.commit()
    oid = o.id
    for st in (CANCEL, NEW, CANCEL):
        assert set_status(client, oid, st).status_code == 200
        assert left(pid) == 4


def test_parallel_cancels_return_units_exactly_once(flask_app, client, plain):
    pid = plain(2)
    oid = client.post("/checkout", json=body((pid, "M", 2))).get_json()["order_id"]
    db.session.remove()
    res = parallel(flask_app, [lambda: http(flask_app, "post", f"/api/orders/{oid}/status", json={"status": CANCEL}, admin=True).status_code] * 6)
    assert res == [200] * 6 and left(pid) == 2


def test_parallel_cancel_and_new_order_keep_the_count_right(flask_app, client, plain):
    for _ in range(4):
        pid = plain(1)
        oid = client.post("/checkout", json=body((pid, "M", 1))).get_json()["order_id"]
        db.session.remove()
        res = parallel(flask_app, [lambda: http(flask_app, "post", f"/api/orders/{oid}/status", json={"status": CANCEL}, admin=True).status_code,
                                   lambda: http(flask_app, "post", "/checkout", json=body((pid, "M", 1))).status_code])
        assert res[0] == 200 and res[1] in (200, 400, 409), res
        assert left(pid) == (0 if res[1] == 200 else 1)


# ------------------------------------------------------------------ online payment and expiry of the reservation
def expire(oid):
    o = db.session.get(shop.Order, oid)
    o.reserved_until = shop.datetime.utcnow() - shop.timedelta(days=1)
    db.session.commit()


def release():
    payments.release_expired(db, NS, apply=True, status_fetcher=lambda i: NOT_FOUND)


def test_unpaid_online_order_returns_units_when_it_expires_and_late_payment_takes_them_back(client, plain, sent):
    pid = plain(1)
    oid = client.post("/checkout", json=body((pid, "M", 1), payment_method="online")).get_json()["order_id"]
    assert left(pid) == 0
    expire(oid)
    release(); release()
    assert left(pid) == 1
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, amount=1000)).get_json()["result"] == "paid_restored"
    assert left(pid) == 0


def test_late_payment_for_sold_goods_is_a_conflict_not_an_oversale(client, plain, sent):
    pid = plain(1)
    oid = client.post("/checkout", json=body((pid, "M", 1), payment_method="online")).get_json()["order_id"]
    expire(oid)
    release()
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 200
    assert client.post(f"/payment/callback/{oid}", data=cb(oid, amount=1000)).get_json()["result"] == "conflict"
    assert left(pid) == 0
    ok, lines, _ = payments.availability(NS, db.session.get(shop.Order, oid))
    assert ok is False and lines[0]["have"] == 0


# ------------------------------------------------------------------ repeated requests
RID = "0123456789abcdef0123456789abcdef"


def test_repeated_submission_returns_the_same_order(client, plain, sent):
    pid = plain(5)
    b = body((pid, "M", 1), request_id=RID)
    first, *again = [client.post("/checkout", json=b) for _ in range(3)]
    for r in again:
        assert r.status_code == 200 and r.get_json()["repeated"] is True
        assert (r.get_json()["order_id"], r.get_json()["redirect"]) == (first.get_json()["order_id"], first.get_json()["redirect"])
    assert left(pid) == 4 and orders() == 1
    assert len(sent["paid"]) == 1                          # one Telegram message
    assert client.get(first.get_json()["redirect"], follow_redirects=True).status_code == 200


def test_retry_after_the_last_unit_was_sold_to_the_same_customer_still_succeeds(client, plain):
    pid = plain(1)
    b = body((pid, "M", 1), request_id=RID)
    a, z = client.post("/checkout", json=b), client.post("/checkout", json=b)
    assert a.status_code == z.status_code == 200 and a.get_json()["order_id"] == z.get_json()["order_id"]


@pytest.mark.parametrize("stock", [1, 5])
def test_simultaneous_copies_of_one_submission_make_one_order(flask_app, plain, stock):
    pid = plain(stock)
    db.session.remove()
    b = body((pid, "M", 1), request_id=RID)
    res = parallel(flask_app, [lambda: http(flask_app, "post", "/checkout", json=b)] * 8)
    assert [r.status_code for r in res] == [200] * 8
    assert len({r.get_json()["order_id"] for r in res}) == 1 and len({r.get_json()["redirect"] for r in res}) == 1
    assert left(pid) == stock - 1 and orders() == 1


def test_simultaneous_copies_with_a_single_use_promo_code(flask_app, plain):
    pid = plain(5)
    db.session.add(shop.PromoCode(code="ONE", discount_type="percent", discount_value=10, max_uses=1))
    db.session.commit()
    db.session.remove()
    b = body((pid, "M", 1), request_id=RID, promo_code="ONE")
    res = parallel(flask_app, [lambda: http(flask_app, "post", "/checkout", json=b)] * 6)
    assert [r.status_code for r in res] == [200] * 6, [r.get_json() for r in res]
    assert {r.get_json()["discount"] for r in res} == {100}
    assert orders() == 1 and shop.PromoCode.query.filter_by(code="ONE").one().current_uses == 1


def test_changed_content_or_another_id_is_another_order(client, plain):
    pid = plain(9)
    ids = {client.post("/checkout", json=x).get_json()["order_id"] for x in (
        body((pid, "M", 1), request_id=RID), body((pid, "M", 2), request_id=RID), body((pid, "M", 1), request_id=RID[::-1]))}
    assert len(ids) == 3 and left(pid) == 5


@pytest.mark.parametrize("rid", [None, "", "short", "x" * 65, "<script>alert(1)</script>", 12345678901234567890, ["a"] * 20])
def test_missing_or_bad_request_id_means_independent_orders(client, plain, rid):
    pid = plain(9)
    a, b = (client.post("/checkout", json=body((pid, "M", 1), request_id=rid)).get_json() for _ in range(2))
    assert a["order_id"] != b["order_id"] and a["redirect"] != b["redirect"] and left(pid) == 7


def test_the_order_link_cannot_be_computed_without_the_server_secret():
    import order_tokens
    t1, _, rep = order_tokens.token_for_request("secret-1", RID, ["x"])
    t2, _, _ = order_tokens.token_for_request("secret-2", RID, ["x"])
    assert rep and t1 != t2 and re.fullmatch(order_tokens.TOKEN_RE, t1)


def test_repeated_online_submission_offers_the_same_payment_again(client, plain, sent):
    pid = plain(2)
    b = body((pid, "M", 1), request_id=RID, payment_method="online")
    a, z = client.post("/checkout", json=b).get_json(), client.post("/checkout", json=b).get_json()
    assert a["order_id"] == z["order_id"] and z["payment_data"] == a["payment_data"] and left(pid) == 1
    assert client.post(f"/payment/callback/{a['order_id']}", data=cb(a["order_id"], amount=1000)).get_json()["result"] == "paid"
    assert "payment_data" not in client.post("/checkout", json=b).get_json()         # already paid: never asked to pay twice


def test_repeated_quick_order_makes_one_order(flask_app, plain):
    pid = plain(5)
    db.session.remove()
    b = {"name": "ТЕСТ", "phone": PHONE, "product_id": pid, "size": "M", "request_id": RID}
    res = parallel(flask_app, [lambda: http(flask_app, "post", "/api/quick-order", json=b)] * 6)
    assert [r.status_code for r in res] == [200] * 6 and len({r.get_json()["order_id"] for r in res}) == 1
    assert left(pid) == 4 and orders() == 1


# ------------------------------------------------------------------ administrator edits must not bring sold goods back
def test_admin_form_opened_before_a_sale_cannot_restore_the_old_number(client, plain):
    pid = plain(1)
    assert client.post("/checkout", json=body((pid, "M", 1))).status_code == 200
    h = admin_headers(client)
    r = client.put(f"/api/products/{pid}", json={"name": "N", "stock": 5, "stock_was": 1}, headers=h)
    assert r.status_code == 409 and left(pid) == 0
    assert client.put(f"/api/products/{pid}", json={"name": "N2"}, headers=h).status_code == 200 and left(pid) == 0     # other fields only
    assert client.put(f"/api/products/{pid}", json={"stock": 5, "stock_was": 0}, headers=h).status_code == 200 and left(pid) == 5
    for bad in (-1, "x", None, 10 ** 9):
        assert client.put(f"/api/products/{pid}", json={"stock": bad}, headers=h).status_code == 400
    assert left(pid) == 5


def test_same_protection_for_a_variant(client, one):
    pid, vid = one
    assert client.post("/checkout", json={**body(), "items": [{"id": pid, "variant_id": vid, "quantity": 1}]}).status_code == 200
    h, url = admin_headers(client), f"/admin/catalog/api/variants/{vid}"
    assert client.put(url, json={"stock": 4, "stock_was": 1}, headers=h).status_code == 409
    assert db.session.get(shop.ProductVariant, vid).stock == 0
    assert client.put(url, json={"stock": 4, "stock_was": 0}, headers=h).status_code == 200
    db.session.expire_all()
    assert db.session.get(shop.ProductVariant, vid).stock == 4


def test_import_adds_to_the_current_total(plain):
    import product_import as pi
    pid = plain(3, name="Imported", sku="1000/200/300")
    p = db.session.get(shop.Product, pid)
    assert p.stock == 3                                       # the importer's session has seen 3 ...
    with db.engine.begin() as c:
        c.execute(db.text("UPDATE product SET stock = 1 WHERE id = :i"), {"i": pid})      # ... and 2 were sold meanwhile
    pi.execute_import([{"row_num": 1, "name": "Imported", "sku": "1000/200/300", "price": 0, "sizes": "", "stock": 4, "brand": "",
                        "material": "", "country": "", "color": "", "category": ""}], db.session, shop.Product, shop.Category)
    assert left(pid) == 5
