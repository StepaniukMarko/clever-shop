"""Phase 2A: admin catalog API (auth, CSRF, CRUD, delete protection, variants, images, legacy data safety)."""
import json
import re

import pytest
from tests.conftest import sign_in

import app as shop
from catalog.cli import run_seed

db = shop.db
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
API = "/admin/catalog/api"


class Admin:
    def __init__(self, client, token):
        self.c, self.token = client, token

    def _do(self, method, url, **kw):
        headers = dict(kw.pop("headers", {}))
        if self.token:
            headers["X-CSRFToken"] = self.token
        return getattr(self.c, method)(API + url, headers=headers, **kw)

    def get(self, url, **kw): return self._do("get", url, **kw)
    def post(self, url, data=None, **kw): return self._do("post", url, json=data, **kw)
    def put(self, url, data=None, **kw): return self._do("put", url, json=data, **kw)
    def delete(self, url, **kw): return self._do("delete", url, **kw)


@pytest.fixture()
def adm(client):
    sign_in(client)
    page = client.get("/admin/catalog/")
    assert page.status_code == 200
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.get_data(as_text=True)).group(1)
    return Admin(client, token)


@pytest.fixture()
def tax(flask_app):
    with flask_app.app_context():
        run_seed(db, shop.Category, shop.catalog_models, True)
    return None


def cat_id(flask_app, name):
    with flask_app.app_context():
        return shop.Category.query.filter(shop.Category.parent_id.isnot(None), shop.Category.name == name).one().id


def scale_values(flask_app, code):
    with flask_app.app_context():
        return {v.label: v.id for v in shop.SizeScale.query.filter_by(code=code).one().values}


def mk_product(adm, flask_app, cat="Сорочки", **kw):
    r = adm.post("/products", dict(name=kw.pop("name", "TEST Сорочка"), price=kw.pop("price", 2000),
                                   category_id=cat_id(flask_app, cat), **kw))
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()


# ------------------------------------------------------------------ auth / CSRF
def test_api_requires_admin_session(client):
    for url in ("/brands", "/products", "/categories", "/size-scales", "/colors", "/materials"):
        assert client.get(API + url).status_code == 401
    # mutations: rejected either by CSRF (400) or by auth (401) -- never processed
    for method, url in (("post", "/brands"), ("delete", "/variants/1"), ("put", "/products/1")):
        assert getattr(client, method)(API + url).status_code in (400, 401)


def test_page_redirects_anonymous_to_login(client):
    r = client.get("/admin/catalog/")
    assert r.status_code == 302 and "/admin/login" in r.headers["Location"]


def test_mutations_without_csrf_token_are_rejected(adm, client):
    r = client.post(API + "/brands", json={"name": "Nike"})          # admin session, no token
    assert r.status_code == 400
    assert adm.get("/brands").get_json() == []


def test_wrong_csrf_token_rejected(client, adm):
    r = client.post(API + "/brands", json={"name": "Nike"}, headers={"X-CSRFToken": "forged"})
    assert r.status_code == 400


# ------------------------------------------------------------------ brands / colors / materials
def test_brand_crud_and_duplicates(adm):
    r = adm.post("/brands", {"name": "Nike"})
    assert r.status_code == 201
    b = r.get_json()
    assert b["slug"] == "nike" and b["usage"] == 0
    assert adm.post("/brands", {"name": " NIKE "}).status_code == 409
    assert adm.post("/brands", {"name": "  "}).status_code == 400
    assert adm.post("/brands", {}).status_code == 400
    adm.post("/brands", {"name": "Adidas"})
    assert adm.put(f"/brands/{b['id']}", {"name": "adidas"}).status_code == 409
    assert adm.put(f"/brands/{b['id']}", {"name": "Nike Inc", "is_active": False}).get_json()["is_active"] is False
    assert adm.put("/brands/99999", {"name": "x"}).status_code == 404
    assert adm.delete(f"/brands/{b['id']}").status_code == 200
    assert [x["name"] for x in adm.get("/brands").get_json()] == ["Adidas"]


def test_brand_slug_rules(adm):
    a = adm.post("/brands", {"name": "Puma"}).get_json()
    b = adm.post("/brands", {"name": "Reebok"}).get_json()
    assert adm.put(f"/brands/{b['id']}", {"slug": "puma"}).status_code == 409
    assert adm.put(f"/brands/{b['id']}", {"slug": "Bad Slug!"}).status_code == 400
    assert adm.put(f"/brands/{b['id']}", {"slug": "reebok-classic"}).get_json()["slug"] == "reebok-classic"
    assert a["slug"] == "puma"


def test_brand_in_use_cannot_be_deleted(adm, flask_app, tax):
    b = adm.post("/brands", {"name": "Nike"}).get_json()
    mk_product(adm, flask_app, brand_id=b["id"])
    r = adm.delete(f"/brands/{b['id']}")
    assert r.status_code == 409 and r.get_json()["usage"]["used_by"] == 1


def test_color_crud_hex_and_protection(adm, flask_app, tax):
    assert adm.post("/colors", {"name": "Чорний", "hex_code": "#111111"}).status_code == 201
    assert adm.post("/colors", {"name": "чорний"}).status_code == 409
    assert adm.post("/colors", {"name": "Red", "hex_code": "red"}).status_code == 400
    col = adm.post("/colors", {"name": "Зелений", "hex_code": "#39b526"}).get_json()
    assert col["hex_code"] == "#39B526"
    assert adm.put(f"/colors/{col['id']}", {"hex_code": None}).get_json()["hex_code"] is None
    p = mk_product(adm, flask_app)
    sz = scale_values(flask_app, "apparel")["M"]
    assert adm.post(f"/products/{p['id']}/variants", {"size_value_id": sz, "color_id": col["id"]}).status_code == 201
    assert adm.delete(f"/colors/{col['id']}").status_code == 409


def test_material_crud_and_protection(adm, flask_app, tax):
    m = adm.post("/materials", {"name": "Бавовна"}).get_json()
    assert adm.post("/materials", {"name": "БАВОВНА"}).status_code == 409
    mk_product(adm, flask_app, material_id=m["id"])
    assert adm.delete(f"/materials/{m['id']}").status_code == 409
    m2 = adm.post("/materials", {"name": "Льон"}).get_json()
    assert adm.delete(f"/materials/{m2['id']}").status_code == 200


# ------------------------------------------------------------------ categories
def test_category_tree_rules(adm, flask_app):
    root = adm.post("/categories", {"name": "Спорт-test"}).get_json()
    child = adm.post("/categories", {"name": "Бігові", "parent_id": root["id"]}).get_json()
    assert child["parent_id"] == root["id"] and child["slug"]
    assert adm.post("/categories", {"name": "Третій", "parent_id": child["id"]}).status_code == 422   # depth limit
    assert adm.post("/categories", {"name": "  СПОРТ-TEST "}).status_code == 409                        # dup at root
    assert adm.post("/categories", {"name": "бігові", "parent_id": root["id"]}).status_code == 409
    other = adm.post("/categories", {"name": "Інший-test"}).get_json()
    assert adm.post("/categories", {"name": "Бігові", "parent_id": other["id"]}).status_code == 201   # same name elsewhere
    assert adm.put(f"/categories/{root['id']}", {"parent_id": root["id"]}).status_code == 422
    assert adm.put(f"/categories/{root['id']}", {"parent_id": other["id"]}).status_code == 422       # has children
    assert adm.post("/categories", {"name": "X", "parent_id": 99999}).status_code == 404


def test_category_delete_protection(adm, flask_app, tax):
    root = adm.post("/categories", {"name": "Тимчасова-test"}).get_json()
    child = adm.post("/categories", {"name": "Діт", "parent_id": root["id"]}).get_json()
    r = adm.delete(f"/categories/{root['id']}")
    assert r.status_code == 409 and r.get_json()["usage"]["children"] == 1
    mk_product(adm, flask_app)                               # product in «Сорочки»
    assert adm.delete(f"/categories/{cat_id(flask_app, 'Сорочки')}").status_code == 409
    assert adm.delete(f"/categories/{child['id']}").status_code == 200
    assert adm.delete(f"/categories/{root['id']}").status_code == 200


def test_category_scale_assignment_and_visibility(adm, flask_app, tax):
    c = adm.post("/categories", {"name": "Нова-test"}).get_json()
    sid = next(s["id"] for s in adm.get("/size-scales").get_json() if s["code"] == "apparel")
    r = adm.put(f"/categories/{c['id']}", {"size_scale_id": sid, "is_active": False, "position": 5})
    j = r.get_json()
    assert (j["size_scale_id"], j["is_active"], j["position"]) == (sid, False, 5)
    assert adm.put(f"/categories/{c['id']}", {"size_scale_id": 99999}).status_code == 404
    assert adm.put(f"/categories/{c['id']}", {"position": -1}).status_code == 400


# ------------------------------------------------------------------ size scales
def test_size_scales_crud_and_protection(adm, flask_app, tax):
    s = adm.post("/size-scales", {"code": "kids_eu", "name": "Дитячі"}).get_json()
    assert adm.post("/size-scales", {"code": "kids_eu", "name": "dup"}).status_code == 409
    assert adm.post("/size-scales", {"code": "Bad Code!", "name": "x"}).status_code == 400
    r = adm.post(f"/size-scales/{s['id']}/values", {"label": "104"})
    assert r.status_code == 201
    assert adm.post(f"/size-scales/{s['id']}/values", {"label": "104"}).status_code == 409
    vid = r.get_json()["values"][0]["id"]
    assert adm.put(f"/size-values/{vid}", {"label": "110"}).get_json()["values"][0]["label"] == "110"
    # extend an approved scale (owner: "with ability to add others")
    apparel = next(x for x in adm.get("/size-scales").get_json() if x["code"] == "apparel")
    assert adm.post(f"/size-scales/{apparel['id']}/values", {"label": "3XL"}).status_code == 201
    # used value / used scale cannot be deleted
    p = mk_product(adm, flask_app)
    m = scale_values(flask_app, "apparel")["M"]
    adm.post(f"/products/{p['id']}/variants", {"size_value_id": m})
    assert adm.delete(f"/size-values/{m}").status_code == 409
    assert adm.delete(f"/size-scales/{apparel['id']}").status_code == 409
    assert adm.delete(f"/size-values/{vid}").status_code == 200
    assert adm.delete(f"/size-scales/{s['id']}").status_code == 200


# ------------------------------------------------------------------ products
def test_product_create_links_brand_material_category_and_keeps_legacy_fields_empty(adm, flask_app, tax):
    b = adm.post("/brands", {"name": "Nike"}).get_json()
    m = adm.post("/materials", {"name": "Бавовна"}).get_json()
    p = mk_product(adm, flask_app, cat="Футболки та поло", brand_id=b["id"], material_id=m["id"], gender="чоловічий", sku="NK-1")
    assert (p["brand"], p["category"], p["gender"], p["sku"]) == ("Nike", "Футболки та поло", "чоловічий", "NK-1")
    assert p["slug"] and p["variants"] == [] and p["images"] == []
    with flask_app.app_context():
        row = db.session.get(shop.Product, p["id"])
        assert (row.brand, row.material, row.stock, row.sizes) == ("Nike", "Бавовна", 0, "")   # no invented stock/sizes


@pytest.mark.parametrize("payload", [{"price": 0}, {"price": -5}, {"price": "abc"}, {"price": 1e9}, {"name": ""},
                                      {"gender": "x"}, {"category_id": 99999}, {"brand_id": 99999}])
def test_product_validation(adm, flask_app, tax, payload):
    base = dict(name="TEST", price=100, category_id=cat_id(flask_app, "Шорти"))
    base.update(payload)
    assert adm.post("/products", base).status_code in (400, 404)


def test_product_update_ignores_legacy_and_unknown_fields(adm, flask_app, tax):
    with flask_app.app_context():
        legacy = shop.Product(name="LEGACY", price=1800, category_id=shop.Category.query.first().id, stock=7,
                              sizes="L:1,XL:1", brand="Massimo Dutti", images="a.jpg,b.jpg", image_url="c.jpg")
        db.session.add(legacy)
        db.session.commit()
        pid = legacy.id
    r = adm.put(f"/products/{pid}", {"name": "LEGACY renamed", "stock": 999, "sizes": "XS", "images": "x", "image_url": "y"})
    assert r.status_code == 200
    with flask_app.app_context():
        row = db.session.get(shop.Product, pid)
        assert row.name == "LEGACY renamed"
        assert (row.stock, row.sizes, row.brand, row.images, row.image_url) == (7, "L:1,XL:1", "Massimo Dutti", "a.jpg,b.jpg", "c.jpg")


def test_product_list_search_and_paging(adm, flask_app, tax):
    for i in range(3):
        mk_product(adm, flask_app, name=f"TEST Пальто {i}")
    mk_product(adm, flask_app, name="TEST Шарф")
    j = adm.get("/products?q=пальто&per_page=2").get_json()
    assert j["total"] == 3 and len(j["items"]) == 2
    assert len(adm.get("/products?q=пальто&per_page=2&page=2").get_json()["items"]) == 1
    assert adm.get("/products?q=%25").get_json()["total"] == 0           # % is literal, not a wildcard


def test_cannot_change_category_when_variants_belong_to_other_scale(adm, flask_app, tax):
    p = mk_product(adm, flask_app, cat="Сорочки")
    adm.post(f"/products/{p['id']}/variants", {"size_value_id": scale_values(flask_app, "apparel")["M"]})
    r = adm.put(f"/products/{p['id']}", {"category_id": cat_id(flask_app, "Кросівки")})
    assert r.status_code == 409
    with flask_app.app_context():                                         # rolled back
        assert db.session.get(shop.Product, p["id"]).category.name == "Сорочки"
    assert adm.put(f"/products/{p['id']}", {"category_id": cat_id(flask_app, "Шорти")}).status_code == 200


# ------------------------------------------------------------------ variants
def test_variant_defaults_price_fallback_and_override(adm, flask_app, tax):
    p = mk_product(adm, flask_app, price=2000)
    m = scale_values(flask_app, "apparel")
    v = adm.post(f"/products/{p['id']}/variants", {"size_value_id": m["M"]}).get_json()
    assert (v["stock"], v["price_override"], v["effective_price"], v["is_active"]) == (0, None, 2000.0, True)
    v2 = adm.put(f"/variants/{v['id']}", {"stock": 4, "price_override": "1750.50"}).get_json()
    assert (v2["stock"], v2["price_override"], v2["effective_price"]) == (4, 1750.5, 1750.5)
    v3 = adm.put(f"/variants/{v['id']}", {"price_override": None}).get_json()
    assert (v3["price_override"], v3["effective_price"]) == (None, 2000.0)
    assert adm.put(f"/variants/{v['id']}", {"price_override": ""}).get_json()["price_override"] is None


@pytest.mark.parametrize("bad", [{"stock": -1}, {"stock": "x"}, {"stock": 1.5}, {"stock": 10**9}, {"stock": True},
                                  {"price_override": 0}, {"price_override": -3}, {"price_override": "1.234"}])
def test_variant_invalid_values(adm, flask_app, tax, bad):
    p = mk_product(adm, flask_app)
    v = adm.post(f"/products/{p['id']}/variants", {"size_value_id": scale_values(flask_app, "apparel")["L"]}).get_json()
    assert adm.put(f"/variants/{v['id']}", bad).status_code == 400


def test_variant_size_must_match_category_scale(adm, flask_app, tax):
    shirt = mk_product(adm, flask_app, cat="Сорочки")
    shoes = mk_product(adm, flask_app, cat="Кросівки", name="TEST Кросівки")
    ap, fw = scale_values(flask_app, "apparel"), scale_values(flask_app, "footwear_eu")
    assert adm.post(f"/products/{shirt['id']}/variants", {"size_value_id": fw["42"]}).status_code == 422
    assert adm.post(f"/products/{shoes['id']}/variants", {"size_value_id": ap["M"]}).status_code == 422
    assert adm.post(f"/products/{shirt['id']}/variants", {}).status_code == 422                        # size required
    assert adm.post(f"/products/{shoes['id']}/variants", {"size_value_id": fw["42"]}).status_code == 201


def test_jeans_need_waist_and_length(adm, flask_app, tax):
    j = mk_product(adm, flask_app, cat="Джинси", name="TEST Jeans")
    w, ln = scale_values(flask_app, "jeans_waist"), scale_values(flask_app, "jeans_length")
    assert adm.post(f"/products/{j['id']}/variants", {"size_value_id": w["32"]}).status_code == 422
    assert adm.post(f"/products/{j['id']}/variants", {"size_value_id": w["32"], "length_value_id": ln["32"]}).status_code == 201
    assert adm.post(f"/products/{j['id']}/variants", {"size_value_id": w["32"], "length_value_id": ln["32"]}).status_code == 409
    assert adm.post(f"/products/{j['id']}/variants", {"size_value_id": w["32"], "length_value_id": ln["34"]}).status_code == 201
    assert adm.post(f"/products/{j['id']}/variants", {"size_value_id": w["32"], "length_value_id": w["32"]}).status_code == 422


def test_accessory_without_scale_is_one_size_only(adm, flask_app, tax):
    cap = mk_product(adm, flask_app, cat="Кепки та бейсболки", name="TEST Cap")
    ap = scale_values(flask_app, "apparel")
    assert adm.post(f"/products/{cap['id']}/variants", {"size_value_id": ap["M"]}).status_code == 422
    assert adm.post(f"/products/{cap['id']}/variants", {}).status_code == 201
    assert adm.post(f"/products/{cap['id']}/variants", {}).status_code == 409


def test_generate_variants_matrix_is_idempotent_and_starts_at_zero(adm, flask_app, tax):
    p = mk_product(adm, flask_app)
    ap = scale_values(flask_app, "apparel")
    black = adm.post("/colors", {"name": "Чорний"}).get_json()["id"]
    white = adm.post("/colors", {"name": "Білий"}).get_json()["id"]
    body = {"size_value_ids": [ap["S"], ap["M"], ap["L"]], "color_ids": [black, white]}
    r = adm.post(f"/products/{p['id']}/variants/generate", body).get_json()
    assert (r["created"], r["skipped"]) == (6, 0) and all(v["stock"] == 0 for v in r["variants"])
    adm.put(f"/variants/{r['variants'][0]['id']}", {"stock": 5})
    r2 = adm.post(f"/products/{p['id']}/variants/generate", body).get_json()
    assert (r2["created"], r2["skipped"]) == (0, 6)
    assert sum(v["stock"] for v in r2["variants"]) == 5                       # existing stock untouched
    assert adm.post(f"/products/{p['id']}/variants/generate", {"size_value_ids": "M"}).status_code == 400
    assert adm.post(f"/products/{p['id']}/variants/generate", {"size_value_ids": [99999]}).status_code == 404


def test_variant_duplicate_and_reactivation(adm, flask_app, tax):
    p = mk_product(adm, flask_app)
    m = scale_values(flask_app, "apparel")["M"]
    a = adm.post(f"/products/{p['id']}/variants", {"size_value_id": m}).get_json()
    assert adm.post(f"/products/{p['id']}/variants", {"size_value_id": m}).status_code == 409
    assert adm.put(f"/variants/{a['id']}", {"is_active": False}).get_json()["is_active"] is False


def test_variant_delete_blocked_when_referenced_by_an_order(adm, flask_app, tax):
    p = mk_product(adm, flask_app)
    v = adm.post(f"/products/{p['id']}/variants", {"size_value_id": scale_values(flask_app, "apparel")["M"]}).get_json()
    free = adm.post(f"/products/{p['id']}/variants", {"size_value_id": scale_values(flask_app, "apparel")["L"]}).get_json()
    with flask_app.app_context():
        db.session.add(shop.Order(customer_name="Synthetic", customer_phone="+380000000000", total_price=1,
                                  items=json.dumps([{"product_id": p["id"], "variant_id": v["id"], "qty": 1}])))
        db.session.add(shop.Order(customer_name="Legacy", customer_phone="+380000000000", total_price=1,
                                  items="Футболка, L x1"))              # legacy free-text items must not break the check
        db.session.commit()
    assert adm.delete(f"/variants/{v['id']}").status_code == 409
    assert adm.delete(f"/variants/{free['id']}").status_code == 200
    assert adm.put(f"/variants/{v['id']}", {"is_active": False}).status_code == 200


# ------------------------------------------------------------------ images
@pytest.fixture()
def uploads(flask_app, tmp_path, monkeypatch):
    monkeypatch.setitem(flask_app.config, "UPLOAD_FOLDER", str(tmp_path))
    return tmp_path


def up(adm, pid, *files):
    from io import BytesIO
    data = {"images": [(BytesIO(b), n) for n, b in files]}
    return adm.post(f"/products/{pid}/images", None, data=data, content_type="multipart/form-data") if False else \
        adm.c.post(f"{API}/products/{pid}/images", data=data, content_type="multipart/form-data",
                   headers={"X-CSRFToken": adm.token})


def test_upload_multiple_images_first_is_primary_and_order_kept(adm, flask_app, tax, uploads):
    p = mk_product(adm, flask_app)
    r = up(adm, p["id"], ("a.png", PNG), ("b.jpg", JPG))
    assert r.status_code == 201
    imgs = r.get_json()
    assert [i["is_primary"] for i in imgs] == [True, False] and [i["position"] for i in imgs] == [0, 1]
    assert len(list(uploads.iterdir())) == 2
    assert all(re.fullmatch(r"/static/uploads/[0-9a-f]{32}\.(png|jpg)", i["url"]) for i in imgs)


@pytest.mark.parametrize("name,content", [("x.jpg", b"<?php echo 1; ?>"), ("x.png", b"not an image at all"), ("x.svg", b"<svg onload=alert(1)/>"),
                                          ("x.jpg", b"")])
def test_upload_rejects_non_images_regardless_of_name(adm, flask_app, tax, uploads, name, content):
    p = mk_product(adm, flask_app)
    assert up(adm, p["id"], (name, content)).status_code in (400,)
    assert list(uploads.iterdir()) == []


def test_upload_uses_content_not_client_filename(adm, flask_app, tax, uploads):
    p = mk_product(adm, flask_app)
    r = up(adm, p["id"], ("../../evil.php", PNG))
    assert r.status_code == 201 and r.get_json()[0]["url"].endswith(".png")
    assert [f.suffix for f in uploads.iterdir()] == [".png"]


def test_upload_limits(adm, flask_app, tax, uploads):
    p = mk_product(adm, flask_app)
    assert up(adm, p["id"], ("big.png", PNG + b"\x00" * (8 * 1024 * 1024))).status_code == 413
    for i in range(3):
        assert up(adm, p["id"], (f"{i}.png", PNG + bytes([i]))).status_code == 201
    assert up(adm, p["id"], *[(f"n{i}.png", PNG) for i in range(10)]).status_code == 400    # 3 + 10 > 12
    assert len(list(uploads.iterdir())) == 3                                               # nothing half-written


def test_reorder_primary_and_delete_images(adm, flask_app, tax, uploads):
    p = mk_product(adm, flask_app)
    imgs = up(adm, p["id"], *[(f"{i}.png", PNG + bytes([i])) for i in range(3)]).get_json()
    ids = [i["id"] for i in imgs]
    r = adm.put(f"/products/{p['id']}/images/order", {"ids": [ids[2], ids[0], ids[1]]}).get_json()
    assert [i["id"] for i in r] == [ids[2], ids[0], ids[1]]
    assert adm.put(f"/products/{p['id']}/images/order", {"ids": ids[:2]}).status_code == 422
    assert adm.put(f"/products/{p['id']}/images/order", {"ids": ids + ids}).status_code == 422
    assert adm.put(f"/images/{ids[1]}", {"is_primary": True}).get_json()["is_primary"] is True
    full = adm.get(f"/products/{p['id']}").get_json()["images"]
    assert [i["is_primary"] for i in full].count(True) == 1 and full[0]["id"] == ids[1]
    assert adm.put(f"/images/{ids[1]}", {"is_primary": False}).status_code == 422
    assert adm.delete(f"/images/{ids[1]}").status_code == 200                              # delete primary -> next promoted
    full = adm.get(f"/products/{p['id']}").get_json()["images"]
    assert len(full) == 2 and full[0]["is_primary"] is True and [i["position"] for i in full] == [0, 1]


def test_gallery_never_overwrites_legacy_image_fields(adm, flask_app, tax, uploads):
    with flask_app.app_context():
        row = shop.Product(name="LEG", price=1, category_id=cat_id(flask_app, "Сорочки"), image_url="old.jpg", images="o1.jpg,o2.jpg")
        db.session.add(row)
        db.session.commit()
        pid = row.id
    up(adm, pid, ("n.png", PNG))
    with flask_app.app_context():
        r = db.session.get(shop.Product, pid)
        assert (r.image_url, r.images) == ("old.jpg", "o1.jpg,o2.jpg")


def test_image_color_link_and_alt(adm, flask_app, tax, uploads):
    p = mk_product(adm, flask_app)
    iid = up(adm, p["id"], ("a.png", PNG)).get_json()[0]["id"]
    col = adm.post("/colors", {"name": "Сірий"}).get_json()["id"]
    j = adm.put(f"/images/{iid}", {"alt": "Вигляд спереду", "color_id": col}).get_json()
    assert (j["alt"], j["color_id"]) == ("Вигляд спереду", col)
    assert adm.put(f"/images/{iid}", {"color_id": 99999}).status_code == 404


# ------------------------------------------------------------------ fix_shoe_sizes must not touch variant-managed products
def test_fix_shoe_sizes_skips_variant_products_but_still_fixes_legacy(adm, flask_app, tax):
    with flask_app.app_context():
        cid = cat_id(flask_app, "Кросівки")
        legacy = shop.Product(name="LEG shoes", price=1, category_id=cid, type="кросівки", sizes="S,M", gender="жіночий")
        managed = shop.Product(name="NEW shoes", price=1, category_id=cid, type="кросівки", sizes="S,M", gender="жіночий")
        db.session.add_all([legacy, managed])
        db.session.commit()
        lid, mid = legacy.id, managed.id
    adm.post(f"/products/{mid}/variants", {"size_value_id": scale_values(flask_app, "footwear_eu")["38"]})
    with flask_app.app_context():
        shop.fix_shoe_sizes()
        assert db.session.get(shop.Product, lid).sizes == "36,37,38,39,40,41"      # legacy behaviour preserved
        assert db.session.get(shop.Product, mid).sizes == "S,M"                    # variant-managed: untouched
        assert len(db.session.get(shop.Product, mid).variants) == 1


def test_admin_page_renders_and_is_linked_from_dashboard(client, adm):
    html = client.get("/admin/catalog/").get_data(as_text=True)
    assert "Керування каталогом" in html and "csrf-token" in html
    assert "/admin/catalog/" in client.get("/admin").get_data(as_text=True)
