"""V3 storefront on real data: pages, search, no demo data, escaping, account, promo race, admin rendering."""
import json
import os
import re

import pytest
from werkzeug.security import generate_password_hash

import app as shop
from app import db
from tests.conftest import admin_headers
from tests.test_storefront_backend import ctx, product, variant      # noqa: F401  (fixtures / builders)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XSS = '<img src=x onerror=alert(1)>'
page = lambda c, url, **k: c.get(url, follow_redirects=True, **k).get_data(as_text=True)


@pytest.mark.parametrize("url", ["/", "/catalog", "/brands", "/about", "/contacts", "/delivery", "/returns", "/oferta", "/privacy", "/login", "/register", "/wishlist", "/checkout", "/blog", "/robots.txt", "/sitemap.xml"])
def test_public_pages_render_with_and_without_products(client, ctx, url):
    assert client.get(url).status_code == 200                       # empty shop
    p = product("Nike tee", brand="Nike")
    variant(p, "M", "Чорний", 2)
    db.session.commit()
    r = client.get(url)
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    if "html" in r.content_type:
        assert "/static/v3/styles.css?v=" in html and "style.css?v=47" not in html
        assert "fonts.googleapis" not in html and "cdnjs" not in html            # everything is served by the shop itself


def test_home_and_catalog_show_only_database_products(client, ctx):
    assert "data-product-id" not in page(client, "/") and "data-product-id" not in page(client, "/catalog")
    p = product("Real polo", brand="Puma", price=1234)
    variant(p, "M", "Чорний", 2)
    db.session.commit()
    for url in ("/", "/catalog"):
        h = page(client, url)
        assert set(re.findall(r'data-product-id="(\d+)"', h)) == {str(p.id)} and "1 234 грн" in h
        assert "Демо" not in h and "демо" not in h


@pytest.mark.parametrize("q,found", [("polo", True), ("PUMA", True), ("puma polo", True), ("sku-77", True), ("polo nike", False), ("100%", False), ("_", False), ("' OR 1=1 --", False)])
def test_catalog_text_search(client, ctx, q, found):
    p = product("Real polo", brand="Puma")
    p.sku = "SKU-77"
    db.session.commit()
    r = client.get("/catalog", query_string={"q": q})
    assert r.status_code == 200 and (f'data-product-id="{p.id}"' in r.get_data(as_text=True)) is found


def test_cards_api_returns_current_cards_in_order_and_ignores_garbage(client, ctx):
    a, b = product("Card A"), product("Card B")
    db.session.commit()
    h = client.get(f"/api/cards?ids={b.id},{a.id},999999,abc,,-1,{b.id}").get_data(as_text=True)
    assert re.findall(r'data-product-id="(\d+)"', h) == [str(b.id), str(a.id)]
    assert client.get("/api/cards").status_code == 200


def test_product_text_is_escaped_everywhere(client, ctx):
    p = product("Tee " + XSS, brand="Nike")
    p.description = "<script>alert(2)</script> **ok**"
    variant(p, "M", "Чорний", 2)
    db.session.commit()
    for url in ("/", "/catalog", f"/product/{p.id}", f"/api/cards?ids={p.id}"):
        h = page(client, url)
        assert XSS not in h and "<script>alert(2)" not in h, url
    js = open(f"{ROOT}/static/v3/js/motion.js", encoding="utf-8").read()
    assert "${esc(w)}" in js                                             # the animated heading is rebuilt as markup: it must escape again


def test_product_page_has_no_invented_rating_and_valid_structured_data(client, ctx):
    p = product('Quote " </script> tee', brand="Nike")
    db.session.commit()
    h = page(client, f"/product/{p.id}")
    assert "aggregateRating" not in h
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', h, re.S):
        json.loads(block)
    db.session.add(shop.Review(product_id=p.id, customer_name=XSS, rating=4, comment=XSS))
    db.session.commit()
    h = page(client, f"/product/{p.id}")
    assert XSS not in h


def test_reviews_are_inserted_as_text_by_the_product_script():
    js = open(f"{ROOT}/static/v3/js/product.js", encoding="utf-8").read()
    block = js[js.index("function reviews()"):js.index("reviews();const rd")]
    assert "innerHTML" not in block and "textContent" in block


def test_account_page_with_orders(client, ctx):
    u = shop.User(email="a@example.invalid", password_hash=generate_password_hash("secret-77"), name="Тест")
    db.session.add(u)
    db.session.add(shop.Order(customer_name="Тест", customer_phone="+380500000000", customer_email="a@example.invalid", delivery="Вінниця", items="[]", total_price=2400))
    db.session.commit()
    with client.session_transaction() as s:
        s["user_id"] = u.id
    r = client.get("/account")
    assert r.status_code == 200 and "2 400 грн" in r.get_data(as_text=True)


def test_checkout_offers_online_payment_only_with_keys(client, ctx, monkeypatch):
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("LIQPAY_PUBLIC_KEY", raising=False)
    h = page(client, "/checkout")
    assert re.search(r'value="online"[^>]*disabled', h)


# ------------------------------------------------------------------ admin
@pytest.fixture
def adm(client):
    return admin_headers(client)["X-CSRFToken"]


def test_every_admin_page_uses_the_same_frame(client, adm, ctx):
    for url in ("/admin", "/admin/catalog/", "/admin/payments/", "/admin/users/", "/admin/users/password"):
        h = page(client, url)
        assert "/static/v3/admin.css" in h and 'id="ab"' in h and 'name="csrf-token"' in h, url
        for link in ("/admin#orders", "/admin/catalog/#categories", "/admin/catalog/#brands", "/admin/payments/", "/admin/users/", "/admin#promo-codes", "/admin#customers"):
            assert link in h, (url, link)


def test_dashboard_survives_hostile_and_old_data(client, adm, ctx):
    p = product("Tee ' " + XSS, brand="Nike")
    for raw in ("not json", "{}", "[1, null]", json.dumps([{"name": XSS, "size": "M", "color": "Чорний", "quantity": 2}])):
        db.session.add(shop.Order(customer_name=XSS, customer_phone="1", items=raw, total_price=100, delivery=XSS))
    db.session.commit()
    h = page(client, "/admin")
    assert XSS not in h and "Чорний · M × 2" in h
    data = re.search(r"data-edit='([^']*)'", h).group(1)
    assert json.loads(data)["name"] == p.name                              # an apostrophe in the name does not break the edit button


def test_revenue_ignores_cancelled_orders(client, adm, ctx):
    for st, t in (("нове", 1000), ("скасовано", 7777)):
        db.session.add(shop.Order(customer_name="x", customer_phone="1", items="[]", total_price=t, status=st))
    db.session.commit()
    assert "<b>1 000 грн</b>Сума без скасованих" in page(client, "/admin")


@pytest.mark.parametrize("bad", [{}, {"code": ""}, {"discount_value": "x"}, {"discount_value": "nan"}, {"discount_value": 0}, {"discount_value": 101}, {"discount_type": "gift"}, {"max_uses": -1}, {"valid_until": "31.12.2026"}])
def test_promo_create_validates(client, adm, ctx, bad):
    body = dict({"code": "T10", "discount_type": "percent", "discount_value": 10}, **bad) if bad else {}
    assert client.post("/api/promo/create", json=body, headers={"X-CSRFToken": adm}).status_code == 400
    assert shop.PromoCode.query.count() == 0


def test_promo_switch(client, adm, ctx):
    H = {"X-CSRFToken": adm}
    pid = client.post("/api/promo/create", json={"code": "t10", "discount_type": "percent", "discount_value": 10}, headers=H).get_json()["id"]
    assert client.post("/api/promo/create", json={"code": "T10", "discount_type": "percent", "discount_value": 5}, headers=H).status_code == 409
    assert client.post("/api/promo/validate", json={"code": "T10", "amount": 1000}, headers=H).get_json()["valid"] is True
    assert client.post(f"/api/promo/{pid}/active", json={"active": "no"}, headers=H).status_code == 400
    assert client.post(f"/api/promo/{pid}/active", json={"active": False}, headers=H).status_code == 200
    assert client.post("/api/promo/validate", json={"code": "T10", "amount": 1000}, headers=H).get_json()["valid"] is False


def test_promo_switch_needs_admin_and_csrf(client, adm, ctx, flask_app):
    assert client.post("/api/promo/1/active", json={"active": False}).status_code == 400
    c = flask_app.test_client()
    tok = c.get("/api/csrf-token").get_json()["token"]
    assert c.post("/api/promo/1/active", json={"active": False}, headers={"X-CSRFToken": tok}).status_code == 401


def test_telegram_needs_both_variables(monkeypatch):
    sent = []
    monkeypatch.setattr(shop.requests, "post", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    shop._notify_telegram(1, "n", "p", 1, [], "d")
    assert sent == []                                                      # never falls back to a chat id from the code
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    shop._notify_telegram(1, "n", "p", 1, [{"name": "Tee", "size": "M", "color": "Чорний", "price": 5, "quantity": 1}], "d")
    assert sent[0][1]["timeout"] and sent[0][1]["data"]["chat_id"] == "42" and "Tee · Чорний · M" in sent[0][1]["data"]["text"]


def test_product_with_reviews_and_requests_can_be_deleted(client, adm, ctx):
    p = product("Gone", brand="Nike")
    variant(p, "M", "Чорний", 2)
    db.session.add(shop.Review(product_id=p.id, customer_name="a", rating=5))
    db.session.add(shop.NotificationSubscriber(product_id=p.id, size="L", contact_type="email", contact_value="a@example.invalid"))
    db.session.commit()
    pid = p.id
    assert client.delete(f"/api/products/{pid}", headers={"X-CSRFToken": adm}).status_code == 200
    db.session.expire_all()
    assert db.session.get(shop.Product, pid) is None and shop.Review.query.count() == 0


@pytest.mark.parametrize("price", [0, -5, "abc", "nan", None])
def test_product_price_must_be_positive(client, adm, ctx, price):
    p = product("Tee", price=700)
    db.session.commit()
    assert client.put(f"/api/products/{p.id}", json={"price": price}, headers={"X-CSRFToken": adm}).status_code == 400
    db.session.expire_all()
    assert db.session.get(shop.Product, p.id).price == 700


def test_health_endpoint_reveals_no_business_numbers(client, ctx):
    r = client.get("/api/health")
    assert r.status_code == 200 and set(r.get_json()) == {"status", "database", "timestamp"}


@pytest.mark.parametrize("body,code", [([1], 400), ({}, 400), ({"email": {"a": 1}}, 400), ({"email": "a@b"}, 400), ({"email": "<b>@x.ua"}, 400), ({"email": "x" * 300 + "@a.ua"}, 400), ({"email": " A@Example.Invalid "}, 200)])
def test_subscribe_validates(client, ctx, body, code):
    from app import limiter
    limiter.reset()
    tok = client.get("/api/csrf-token").get_json()["token"]
    assert client.post("/api/subscribe", json=body, headers={"X-CSRFToken": tok}).status_code == code
    assert [s.email for s in shop.EmailSubscriber.query] == (["a@example.invalid"] if code == 200 else [])
