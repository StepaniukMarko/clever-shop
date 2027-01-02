"""Phase 2B backend: catalog filters/pagination, variant-aware checkout, atomic stock, cancel/restock, legacy compatibility."""
import json
import threading

import pytest
from werkzeug.datastructures import MultiDict

import app as shop
from catalog import storefront as sf
from catalog.cli import run_seed

db = shop.db
M = shop.catalog_ns
PHONE = "+380501234567"
from catalog.keys import slugify
BLACK, WHITE = slugify("Чорний"), slugify("Білий")


# ------------------------------------------------------------------ data helpers (ORM, synthetic)
@pytest.fixture()
def ctx(flask_app):
    with flask_app.app_context():
        run_seed(db, shop.Category, shop.catalog_models, True)
        yield


def cat(name):
    return shop.Category.query.filter(shop.Category.name == name, shop.Category.parent_id.isnot(None)).one()


def sv(code, label):
    return shop.SizeValue.query.join(shop.SizeScale).filter(shop.SizeScale.code == code, shop.SizeValue.label == label).one()


def product(name, category="Футболки та поло", price=2000, brand=None, material=None, gender="унісекс", legacy_material="", **legacy):
    b = shop.Brand.query.filter_by(name=brand).first() or (shop.Brand(name=brand) if brand else None)
    m = shop.Material.query.filter_by(name=material).first() or (shop.Material(name=material) if material else None)
    db.session.add_all([x for x in (b, m) if x is not None])
    db.session.flush()
    p = shop.Product(name=name, price=price, category_id=cat(category).id, brand_id=b.id if b else None,
                     material_id=m.id if m else None, gender=gender, brand=(brand or legacy.pop("brand_str", "Clever")),
                     stock=legacy.pop("stock", 0), sizes=legacy.pop("sizes", ""), material=(material or legacy_material), **legacy)
    db.session.add(p)
    db.session.flush()
    p.slug = f"t-{p.id}"
    return p


def variant(p, size=None, color=None, stock=0, override=None, code="apparel", length=None, active=True):
    c = None
    if color:
        c = shop.Color.query.filter_by(name=color).first() or shop.Color(name=color)
        db.session.add(c)
        db.session.flush()
    v = shop.ProductVariant(product_id=p.id, size_value_id=sv(code, size).id if size else None,
                            length_value_id=sv("jeans_length", length).id if length else None,
                            color_id=c.id if c else None, stock=stock, price_override=override, is_active=active)
    db.session.add(v)
    db.session.flush()
    return v


def q(**kw):
    md = MultiDict()
    for k, v in kw.items():
        md.setlist(k, v if isinstance(v, list) else [v])
    return sf.query_catalog(M, md)


def names(res):
    return sorted(p.name for p in res["products"])


@pytest.fixture()
def shopdata(ctx):
    A = product("A Nike tee", brand="Nike", material="Бавовна", gender="чоловічий", price=2000)
    variant(A, "M", "Чорний", 3, override=1500)
    variant(A, "L", "Білий", 0)
    B = product("B Adidas shirt", category="Сорочки", brand="Adidas", material="Льон", gender="жіночий", price=3000)
    variant(B, "M", "Білий", 2)
    C = product("C legacy", brand_str="Massimo Dutti", price=2200, stock=2, sizes="L:1,XL:0", color="Чорний",
                legacy_material="бавовна", gender="унісекс")
    D = product("D sold out", brand="Nike", price=1000)
    variant(D, "M", "Чорний", 0)
    E = product("E new no variants", price=500)          # created in 2A, no variants, stock 0
    db.session.commit()
    return dict(A=A.id, B=B.id, C=C.id, D=D.id, E=E.id)


# ------------------------------------------------------------------ availability semantics
def test_availability_rules(shopdata):
    g = lambda k: db.session.get(shop.Product, shopdata[k])
    assert g("A").availability["state"] == "low" and g("A").availability["price"] == 1500 and g("A").availability["price_from"] is False
    assert g("D").availability["state"] == "out" and not g("D").is_available
    assert g("C").availability["managed"] is False and g("C").is_available            # legacy: stock > 0
    assert g("E").availability["state"] == "out"                                       # nothing invented
    assert g("A").main_image == "" and g("A").get_images() == []


def test_gallery_wins_over_legacy_images(shopdata):
    p = db.session.get(shop.Product, shopdata["C"])
    p.image_url, p.images = "old.jpg", "o2.jpg"
    db.session.commit()
    assert p.get_images() == ["old.jpg", "o2.jpg"]
    db.session.add_all([shop.ProductImage(product_id=p.id, url="/n2.png", position=1),
                        shop.ProductImage(product_id=p.id, url="/n1.png", position=0, is_primary=True)])
    db.session.commit()
    db.session.refresh(p)
    assert p.get_images() == ["/n1.png", "/n2.png"] and p.main_image == "/n1.png"
    assert p.image_url == "old.jpg"                                                    # legacy untouched


# ------------------------------------------------------------------ filters
def test_no_filters_returns_everything(shopdata):
    assert q()["total"] == 5


def test_category_root_child_and_unknown(shopdata):
    assert names(q(category="clothing")) == sorted(["A Nike tee", "B Adidas shirt", "C legacy", "D sold out", "E new no variants"])
    assert names(q(category="shirts")) == ["B Adidas shirt"]
    assert names(q(category="t-shirts-polos")) == ["A Nike tee", "C legacy", "D sold out", "E new no variants"]
    assert q(category="no-such")["total"] == 0


def test_brand_entity_legacy_and_multi(shopdata):
    assert names(q(brand="nike")) == ["A Nike tee", "D sold out"]
    assert names(q(brand="massimo-dutti")) == ["C legacy"]                           # legacy string, no Brand row
    assert names(q(brand=["nike", "adidas"])) == ["A Nike tee", "B Adidas shirt", "D sold out"]
    assert names(q(brand="nike,adidas")) == ["A Nike tee", "B Adidas shirt", "D sold out"]


def test_price_uses_effective_variant_price(shopdata):
    assert names(q(price_min="1400", price_max="1600")) == ["A Nike tee"]             # A base 2000, variant 1500
    assert "A Nike tee" not in names(q(price_min="1800"))
    assert names(q(price_max="600")) == ["E new no variants"]
    assert q(price_min="abc", price_max="-5")["total"] == 5                           # garbage ignored


def test_size_filter_only_matches_available_sizes(shopdata):
    assert names(q(size="M")) == ["A Nike tee", "B Adidas shirt"]
    assert names(q(size="L")) == ["C legacy"]                                         # A's L is out of stock; legacy L:1 counts
    assert names(q(size="XL")) == []                                                  # legacy XL:0
    assert names(q(size="m")) == ["A Nike tee", "B Adidas shirt"]


def test_size_and_color_must_match_the_same_variant(shopdata):
    assert names(q(size="M", color=BLACK)) == ["A Nike tee"]
    assert names(q(size="M", color=WHITE)) == ["B Adidas shirt"]                    # A's white is L (out) -> not A
    assert names(q(size="L", color=WHITE)) == []


def test_color_filter_includes_legacy_color_string(shopdata):
    assert names(q(color=BLACK)) == ["A Nike tee", "C legacy"]


def test_material_filter_entity_and_legacy(shopdata):
    assert names(q(material="bavovna")) == ["A Nike tee", "C legacy"]
    assert names(q(material="lon")) == ["B Adidas shirt"]


def test_gender_filter_and_availability(shopdata):
    assert names(q(gender="men")) == ["A Nike tee", "C legacy", "D sold out", "E new no variants"]
    assert names(q(gender="women")) == ["B Adidas shirt", "C legacy", "D sold out", "E new no variants"]
    assert names(q(gender="жіночий")) == ["B Adidas shirt"]
    assert names(q(availability="in_stock")) == ["A Nike tee", "B Adidas shirt", "C legacy"]


def test_filters_combined(shopdata):
    r = q(category="clothing", brand="nike", availability="in_stock", size="M", price_max="1600", gender="men", material="bavovna", color=BLACK)
    assert names(r) == ["A Nike tee"]
    assert q(brand="adidas", gender="men")["total"] == 0


def test_sorting(shopdata):
    assert [p.name for p in q(sort="price_asc")["products"]][:2] == ["E new no variants", "D sold out"]
    assert [p.name for p in q(sort="price_desc")["products"]][0] == "B Adidas shirt"
    assert q(sort="bogus")["filters"]["sort"] == "newest"


def test_pagination_covers_all_products_with_filters(ctx):
    for i in range(30):
        p = product(f"Nike {i:02d}", brand="Nike", price=1000 + i)
        variant(p, "M", "Чорний", 1)
    for i in range(7):
        product(f"Other {i}", brand="Puma")
    db.session.commit()
    r1, r2, r3 = q(brand="nike"), q(brand="nike", page="2"), q(brand="nike", page="3")
    assert (r1["total"], r1["pages"], len(r1["products"]), len(r2["products"])) == (30, 2, 24, 6)
    assert r3["page"] == 2                                                              # out-of-range clamps
    assert q(page="-1")["page"] == 1 and q(page="abc")["page"] == 1
    ids = [p.id for p in r1["products"]] + [p.id for p in r2["products"]]
    assert len(ids) == len(set(ids)) == 30                                             # no overlap, none missing
    assert q(brand="nike", size="M", price_min="1010", sort="price_asc", page="2")["total"] == 20
    assert q()["total"] == 37 and q(page="2")["page"] == 2


def test_facets_list_only_existing_values(shopdata):
    f = sf.facets(M)
    assert {b["slug"] for b in f["brands"]} == {"nike", "adidas", "massimo-dutti", "clever"}
    assert "M" in f["sizes"] and "L" in f["sizes"] and "XL" not in f["sizes"]
    assert {c["slug"] for c in f["colors"]} == {BLACK, WHITE}
    assert {m["slug"] for m in f["materials"]} == {"bavovna", "lon"}
    assert [c["slug"] for c in f["categories"]][:1] == ["clothing"]


# ------------------------------------------------------------------ routes (HTTP)
def test_catalog_routes(client, shopdata):
    assert client.get("/").status_code == 200
    assert client.get("/?brand=nike&size=M&page=9&price_min=x").status_code == 200
    assert client.get("/c/shirts").status_code == 200
    assert client.get("/c/nope").status_code == 404
    assert client.get("/brand/nike").status_code == 200
    with shop.app.app_context():
        cid = cat("Сорочки").id
    r = client.get(f"/category/{cid}")
    assert r.status_code == 301 and r.headers["Location"].endswith("/c/shirts")
    assert client.get("/category/999999").status_code == 404


def test_catalog_page_lists_only_filtered_products_across_pages(client, ctx):
    for i in range(30):
        variant(product(f"Nike {i:02d}", brand="Nike"), "M", "Чорний", 1)
    for i in range(5):
        product(f"Puma {i}", brand="Puma")
    db.session.commit()
    h1 = client.get("/?brand=nike").get_data(as_text=True)
    h2 = client.get("/?brand=nike&page=2").get_data(as_text=True)
    assert h1.count('<article class="card') == 24 and h2.count('<article class="card') == 6
    assert "Puma 0" not in h1 and "Puma 0" not in h2 and "Показано 25–30 з 30" in h2


# ------------------------------------------------------------------ checkout / reservation
def checkout(client, items, **extra):
    body = {"name": "Synthetic Buyer", "phone": PHONE, "delivery": "Вінниця, відділення 1", "payment_method": "cod", "items": items}
    body.update(extra)
    return client.post("/checkout", json=body)


def vstock(vid):
    db.session.expire_all()
    return db.session.get(shop.ProductVariant, vid).stock


@pytest.fixture()
def tee(ctx):
    p = product("Tee", brand="Nike", price=2000)
    vm = variant(p, "M", "Чорний", 5, override=1750)
    vl = variant(p, "L", "Чорний", 1)
    vx = variant(p, "XL", "Білий", 0)
    db.session.commit()
    return p.id, vm.id, vl.id, vx.id


def test_checkout_variant_uses_server_price_and_snapshots_details(client, tee):
    pid, vm, vl, vx = tee
    r = checkout(client, [{"id": pid, "variant_id": vm, "quantity": 2, "price": 1, "size": "XXL", "name": "tampered"}], total=1)
    assert r.status_code == 200, r.get_data(as_text=True)
    o = db.session.get(shop.Order, r.get_json()["order_id"])
    assert float(o.total_price) == 3500.0
    line = json.loads(o.items)[0]
    assert (line["variant_id"], line["name"], line["brand"], line["size"], line["color"], line["price"], line["quantity"]) == \
           (vm, "Tee", "Nike", "M", "Чорний", 1750.0, 2)
    assert vstock(vm) == 3


def test_checkout_base_price_when_no_override(client, tee):
    pid, vm, vl, vx = tee
    r = checkout(client, [{"id": pid, "variant_id": vl, "quantity": 1}])
    assert float(db.session.get(shop.Order, r.get_json()["order_id"]).total_price) == 2000.0


@pytest.mark.parametrize("case", ["too_many", "zero_stock", "no_variant", "bad_variant", "inactive", "merged_over"])
def test_checkout_rejections_do_not_touch_stock_or_create_orders(client, tee, case):
    pid, vm, vl, vx = tee
    other = product("Other", brand="Nike")
    ov = variant(other, "M", "Чорний", 9)
    inactive = variant(other, "L", "Чорний", 9, active=False)
    db.session.commit()
    items = {"too_many": [{"id": pid, "variant_id": vl, "quantity": 2}],
             "zero_stock": [{"id": pid, "variant_id": vx, "quantity": 1}],
             "no_variant": [{"id": pid, "quantity": 1, "size": "M"}],
             "bad_variant": [{"id": pid, "variant_id": ov.id, "quantity": 1}],                       # variant of ANOTHER product
             "inactive": [{"id": other.id, "variant_id": inactive.id, "quantity": 1}],
             "merged_over": [{"id": pid, "variant_id": vl, "quantity": 1}, {"id": pid, "variant_id": vl, "quantity": 1}]}[case]
    before = shop.Order.query.count()
    r = checkout(client, items)
    assert r.status_code == 400 and shop.Order.query.count() == before
    assert (vstock(vm), vstock(vl), vstock(vx), vstock(ov.id)) == (5, 1, 0, 9)


def test_variant_id_on_legacy_product_is_rejected_and_unknown_variant_too(client, tee, make_product):
    pid, vm, *_ = tee
    legacy = make_product(price=900, sizes="M,L")
    assert checkout(client, [{"id": legacy, "variant_id": vm, "quantity": 1, "size": "M"}]).status_code == 400
    assert checkout(client, [{"id": pid, "variant_id": 99999999, "quantity": 1}]).status_code == 400
    assert checkout(client, [{"id": pid, "variant_id": "abc", "quantity": 1}]).status_code == 400
    assert checkout(client, [{"id": pid, "variant_id": True, "quantity": 1}]).status_code == 400


def test_legacy_product_checkout_still_works_and_takes_units_from_the_total(client, make_product):
    pid = make_product(price=2200, sizes="S:0,M:1,L:1")
    assert checkout(client, [{"id": pid, "quantity": 2, "size": "M"}]).status_code == 200
    assert checkout(client, [{"id": pid, "quantity": 1, "size": "S"}]).status_code == 400
    with shop.app.app_context():
        assert db.session.get(shop.Product, pid).stock == 3                            # 5 - 2; the rejected line took nothing (see test_oversell.py)


def test_stock_failure_rolls_back_order_and_promo(client, tee, monkeypatch):
    pid, vm, *_ = tee
    db.session.add(shop.PromoCode(code="TEST10", discount_type="percent", discount_value=10, active=True))
    db.session.commit()

    def boom(db_, m_, lines):
        raise sf.StockError("race lost")
    monkeypatch.setattr(sf, "reserve_stock", boom)
    r = checkout(client, [{"id": pid, "variant_id": vm, "quantity": 1}], promo_code="TEST10")
    assert r.status_code == 409 and r.get_json()["code"] == "stock_changed"
    assert shop.Order.query.count() == 0 and shop.PromoCode.query.filter_by(code="TEST10").one().current_uses in (0, None)


def test_reserve_stock_is_all_or_nothing(tee):
    pid, vm, vl, vx = tee
    with pytest.raises(sf.StockError):
        sf.reserve_stock(db, M, [{"variant_id": vm, "quantity": 2}, {"variant_id": vl, "quantity": 5}])
    db.session.rollback()
    assert (vstock(vm), vstock(vl)) == (5, 1)


def _race(flask_app, vid, pid, n_threads, qty):
    results, barrier = [], threading.Barrier(n_threads)

    def worker():
        c = flask_app.test_client()
        barrier.wait()
        r = checkout(c, [{"id": pid, "variant_id": vid, "quantity": qty}])
        results.append(r.status_code)
    ts = [threading.Thread(target=worker) for _ in range(n_threads)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    return results


def test_concurrent_checkouts_never_oversell_last_item(flask_app, ctx):
    p = product("Last one", brand="Nike")
    v = variant(p, "M", "Чорний", 1)
    db.session.commit()
    pid, vid = p.id, v.id
    res = _race(flask_app, vid, pid, 8, 1)
    assert sorted(res).count(200) == 1 and all(c in (200, 400, 409) for c in res)
    assert vstock(vid) == 0
    sold = sum(json.loads(o.items)[0]["quantity"] for o in shop.Order.query.all())
    assert sold == 1


def test_concurrent_checkouts_partial_stock(flask_app, ctx):
    p = product("Five pcs", brand="Nike")
    v = variant(p, "M", "Чорний", 5)
    db.session.commit()
    pid, vid = p.id, v.id
    res = _race(flask_app, vid, pid, 6, 2)                  # 6 buyers x 2 pcs, only 5 in stock
    assert res.count(200) == 2 and vstock(vid) == 1
    assert sum(json.loads(o.items)[0]["quantity"] for o in shop.Order.query.all()) == 4


# ------------------------------------------------------------------ quick order / cart validation
def test_quick_order_variant_rules(client, tee):
    pid, vm, vl, vx = tee
    body = {"name": "Synthetic", "phone": PHONE, "product_id": pid}
    assert client.post("/api/quick-order", json=body).status_code == 400                    # managed product needs a variant
    assert client.post("/api/quick-order", json={**body, "variant_id": vx}).status_code == 400
    r = client.post("/api/quick-order", json={**body, "variant_id": vl})
    assert r.status_code == 200 and vstock(vl) == 0
    assert client.post("/api/quick-order", json={**body, "variant_id": vl}).status_code == 400


def test_quick_order_legacy_product_still_works(client, make_product):
    pid = make_product(price=900, sizes="M")
    assert client.post("/api/quick-order", json={"name": "S", "phone": PHONE, "product_id": pid, "size": "M"}).status_code == 200


def test_cart_validate_returns_server_prices_and_errors(client, tee):
    pid, vm, vl, vx = tee
    j = client.post("/api/cart/validate", json={"items": [{"id": pid, "variant_id": vm, "quantity": 2, "price": 1}]}).get_json()
    assert j["ok"] and j["total"] == 3500.0 and j["lines"][0]["price"] == 1750.0
    j = client.post("/api/cart/validate", json={"items": [{"id": pid, "variant_id": vx, "quantity": 1}]}).get_json()
    assert j["ok"] is False and "Немає в наявності" in j["error"]
    assert client.post("/api/cart/validate", data="junk").get_json()["ok"] is False


# ------------------------------------------------------------------ cancel / restore
def _admin_status(client, oid, status):
    from tests.conftest import admin_headers
    return client.post(f"/api/orders/{oid}/status", json={"status": status}, headers=admin_headers(client))


def test_cancel_restores_stock_once_and_uncancel_reserves_again(client, tee):
    pid, vm, vl, vx = tee
    oid = checkout(client, [{"id": pid, "variant_id": vm, "quantity": 2}]).get_json()["order_id"]
    assert vstock(vm) == 3
    assert _admin_status(client, oid, "скасовано").status_code == 200 and vstock(vm) == 5
    assert _admin_status(client, oid, "скасовано").status_code == 200 and vstock(vm) == 5        # idempotent
    assert _admin_status(client, oid, "підтверджено").status_code == 200 and vstock(vm) == 3     # re-reserved
    assert _admin_status(client, oid, "відправлено").status_code == 200 and vstock(vm) == 3      # no change between active states


def test_uncancel_refused_when_stock_was_sold_meanwhile(client, tee):
    pid, vm, vl, vx = tee
    oid = checkout(client, [{"id": pid, "variant_id": vl, "quantity": 1}]).get_json()["order_id"]
    _admin_status(client, oid, "скасовано")
    assert checkout(client, [{"id": pid, "variant_id": vl, "quantity": 1}]).status_code == 200    # someone else buys it
    r = _admin_status(client, oid, "нове")
    assert r.status_code == 409 and db.session.get(shop.Order, oid).status == "скасовано" and vstock(vl) == 0


def test_status_endpoint_validates_and_requires_admin(client, tee):
    pid, vm, *_ = tee
    oid = checkout(client, [{"id": pid, "variant_id": vm, "quantity": 1}]).get_json()["order_id"]
    assert client.post(f"/api/orders/{oid}/status", json={"status": "скасовано"}).status_code in (400, 401)   # 2E: CSRF first, then auth
    assert _admin_status(client, oid, "bogus").status_code == 400


# ------------------------------------------------------------------ legacy orders & pages
LEGACY_ORDERS = ['[{"id": 1, "name": "Футболка", "price": 2200, "quantity": 1, "size": "L"}]', "Футболка, L x1", "", "[]", "null", '{"a":1}']


@pytest.mark.parametrize("raw", LEGACY_ORDERS)
def test_legacy_orders_survive_status_changes_and_pages(client, ctx, raw):
    o = shop.Order(customer_name="Legacy", customer_phone="+380000000000", total_price=2200, items=raw, status="нове")
    db.session.add(o)
    db.session.commit()
    assert _admin_status(client, o.id, "скасовано").status_code == 200
    assert _admin_status(client, o.id, "нове").status_code == 200
    assert client.get(f"/thank-you/{o.id}").status_code == 404          # 2E: old numeric URLs never render an order
    assert client.get("/admin").status_code == 200


# ------------------------------------------------------------------ legacy admin & import guards
def test_old_admin_cannot_change_legacy_fields_of_variant_managed_products(client, tee):
    pid, vm, *_ = tee
    from tests.conftest import admin_headers
    r = client.put(f"/api/products/{pid}", headers=admin_headers(client), json={"name": "Tee 2", "price": 2100, "stock": 99, "sizes": "XS", "brand": "Hack"})
    assert r.status_code == 200 and set(r.get_json()["ignored_fields"]) == {"stock", "sizes", "brand"}
    p = db.session.get(shop.Product, pid)
    db.session.refresh(p)
    assert (p.name, p.price, p.stock, p.sizes, p.brand) == ("Tee 2", 2100, 0, "", "Nike")


def test_old_admin_still_edits_legacy_products(client, make_product):
    pid = make_product(price=900, sizes="M")
    from tests.conftest import admin_headers
    r = client.put(f"/api/products/{pid}", headers=admin_headers(client), json={"stock": 7, "sizes": "M,L", "brand": "Zed"})
    assert r.get_json()["ignored_fields"] == []
    with shop.app.app_context():
        p = db.session.get(shop.Product, pid)
        assert (p.stock, p.sizes, p.brand) == (7, "M,L", "Zed")


def test_import_does_not_touch_legacy_fields_of_managed_products(tee):
    import product_import as pi
    pid, *_ = tee
    p = db.session.get(shop.Product, pid)
    p.sku = "SKU-T"
    p.brand = "Nike"
    db.session.commit()
    rows = [{"row_num": 1, "name": "Tee", "sku": "SKU-T", "price": 2500, "sizes": "XS", "stock": 50, "brand": "Hack",
             "material": "", "country": "", "color": "", "category": ""}]
    pi.execute_import(rows, db.session, shop.Product, shop.Category)
    db.session.expire_all()
    p = db.session.get(shop.Product, pid)
    assert (p.price, p.stock, p.sizes, p.brand) == (2500, 0, "", "Nike")              # price may update, legacy fields may not


# ------------------------------------------------------------------ storefront HTML
def test_product_page_exposes_only_active_variants_with_stock_flags(client, ctx):
    p = product("PDP tee", brand="Nike")
    variant(p, "M", "Чорний", 3)
    variant(p, "L", "Чорний", 0)
    hidden = variant(p, "XL", "Чорний", 9)
    hidden.is_active = False
    db.session.commit()
    h = client.get(f"/product/{p.id}", follow_redirects=True).get_data(as_text=True)
    assert 'id="pv-root"' in h and "window.PV" in h
    import re, json
    data = json.loads(re.search(r"window\.PV = \{ variants: (\[.*?\]), selected", h, re.S).group(1))
    assert {(v["label"], v["in_stock"]) for v in data} == {("M", True), ("L", False)}
    assert all("sku" in v and "price" in v for v in data)


def test_legacy_product_page_and_empty_catalog_render(client, ctx):
    p = product("Legacy tee", stock=4, sizes="M,L:0")
    db.session.commit()
    h = client.get(f"/product/{p.id}", follow_redirects=True).get_data(as_text=True)
    assert 'id="pv-root"' not in h and "Legacy tee" in h
    empty = client.get("/?price_min=999999").get_data(as_text=True)
    assert "Нічого не знайдено" in empty and "Скинути все" in empty
    assert client.get("/c/unknown-slug").status_code == 404


def test_cards_show_brand_price_sizes_and_stock_state(client, ctx):
    p = product("Card tee", brand="Nike", price=2000)
    variant(p, "M", "Чорний", 2)
    variant(p, "L", "Чорний", 0)
    db.session.commit()
    h = client.get("/").get_data(as_text=True)
    assert "Card tee" in h and "Nike" in h and "2 000 грн" in h
    assert "card-stock--low" in h and 'class="is-off">L<' in h
    assert h.count("data-add=") == 1 and "&#34;size&#34;: &#34;M&#34;" in h          # quick add offers only the size that is in stock
