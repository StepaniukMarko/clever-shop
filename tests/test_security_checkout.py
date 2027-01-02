"""CRIT-3: client-controlled prices, totals and order contents in /checkout."""
import base64, json
import app as shop

PHONE = "+380 50 123 45 67"


def payload(items, **kw):
    d = {"name": "Test Customer", "phone": PHONE, "email": "t@example.com", "delivery": "Вінниця, відділення 1",
         "payment_method": "online", "items": items, "total": 1}
    d.update(kw)
    return d


def item(pid, qty=2, size="M", price=1):
    return {"id": pid, "name": "tampered name", "price": price, "quantity": qty, "size": size}


def _order(flask_app, resp):
    oid = resp.get_json().get("order_id")
    with flask_app.app_context():
        return shop.db.session.get(shop.Order, oid)


def test_total_is_recomputed_from_database_prices(client, flask_app, make_product):
    pid = make_product(price=2200)
    r = client.post("/checkout", json=payload([item(pid, qty=2)], total=1))
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    o = _order(flask_app, r)
    assert float(o.total_price) == 4400.0
    stored = json.loads(o.items)
    assert stored[0]["price"] == 2200 and stored[0]["quantity"] == 2
    assert stored[0]["name"] != "tampered name"


def test_inflated_client_total_is_ignored_too(client, flask_app, make_product):
    pid = make_product(price=1800)
    r = client.post("/checkout", json=payload([item(pid, qty=1, price=99999)], total=99999))
    assert r.status_code == 200
    assert float(_order(flask_app, r).total_price) == 1800.0


def test_liqpay_amount_matches_server_total(client, make_product):
    pid = make_product(price=2200)
    r = client.post("/checkout", json=payload([item(pid, qty=2)], total=1))
    body = r.get_json()
    pay = body.get("payment_data") or body.get("payment") or {}
    data = pay.get("data") if isinstance(pay, dict) else None
    assert data, f"no LiqPay payload in response: {list(body)}"
    assert float(json.loads(base64.b64decode(data))["amount"]) == 4400.0


def test_unknown_product_is_rejected_and_no_order_created(client, order_count):
    r = client.post("/checkout", json=payload([item(999999)]))
    assert r.status_code == 400 and order_count() == 0


def test_invalid_quantities_are_rejected(client, make_product, order_count):
    pid = make_product()
    for q in (0, -1, "abc", 1000, 2.5, None):
        r = client.post("/checkout", json=payload([item(pid, qty=q)]))
        assert r.status_code == 400, f"qty={q!r} -> {r.status_code}"
    assert order_count() == 0


def test_size_must_be_offered_and_in_stock(client, make_product, order_count):
    pid = make_product(sizes="S:1,M:0,L")
    assert client.post("/checkout", json=payload([item(pid, size="XXL")])).status_code == 400
    assert client.post("/checkout", json=payload([item(pid, size="M")])).status_code == 400
    assert client.post("/checkout", json=payload([item(pid, size="S")])).status_code == 200
    assert client.post("/checkout", json=payload([item(pid, size="L")])).status_code == 200
    assert order_count() == 2


def test_empty_or_malformed_items_are_rejected(client, order_count):
    for bad in ([], None, "x", [{}], [{"id": "abc", "quantity": 1}]):
        assert client.post("/checkout", json=payload(bad)).status_code == 400
    assert order_count() == 0


def test_phone_and_name_are_validated(client, make_product, order_count):
    pid = make_product()
    assert client.post("/checkout", json=payload([item(pid)], phone="12345")).status_code == 400
    assert client.post("/checkout", json=payload([item(pid)], name="")).status_code == 400
    assert order_count() == 0


def test_promo_discount_is_applied_to_server_total(client, flask_app, make_product):
    pid = make_product(price=2200)
    with flask_app.app_context():
        shop.db.session.add(shop.PromoCode(code="TEST10", discount_type="percent", discount_value=10, active=True))
        shop.db.session.commit()
    r = client.post("/checkout", json=payload([item(pid, qty=2)], total=1, promo_code="TEST10"))
    assert r.status_code == 200
    assert float(_order(flask_app, r).total_price) == 3960.0


def test_duplicate_lines_are_merged_and_total_is_sum(client, flask_app, make_product):
    a, b = make_product(price=1000, name="A"), make_product(price=500, name="B")
    r = client.post("/checkout", json=payload([item(a, 1), item(b, 3), item(a, 1)]))
    assert r.status_code == 200
    assert float(_order(flask_app, r).total_price) == 3500.0
