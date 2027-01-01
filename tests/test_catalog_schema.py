"""Schema constraints of the catalog (local *_test DB only)."""
import pytest
from sqlalchemy.exc import IntegrityError

import app as shop
from catalog import schema as cschema

db = shop.db


def add(*objs):
    db.session.add_all(objs)
    db.session.commit()
    return objs[0] if len(objs) == 1 else objs


def must_fail(*objs):
    with pytest.raises(IntegrityError):
        db.session.add_all(objs)
        db.session.commit()
    db.session.rollback()


@pytest.fixture()
def ctx(flask_app):
    with flask_app.app_context():
        yield


@pytest.fixture()
def product(ctx):
    cat = shop.Category.query.filter_by(name="Одяг").first()
    return add(shop.Product(name="TEST product", price=2000, category_id=cat.id))


def test_fresh_database_is_created_at_head_and_stamped(ctx):
    assert cschema.schema_state(db.engine) == "current"


@pytest.mark.parametrize("Model", ["Brand", "Color", "Material"])
@pytest.mark.parametrize("second", ["nike", "NIKE", "  Nike  ", "Ｎike"])
def test_named_entities_reject_duplicates(ctx, Model, second):
    M = getattr(shop, Model)
    add(M(name="Nike"))
    must_fail(M(name=second))


def test_apostrophe_variants_are_the_same_brand(ctx):
    add(shop.Brand(name="Levi’s"))
    must_fail(shop.Brand(name="Levi's"))
    must_fail(shop.Brand(name="LEVIS"))


def test_distinct_brands_allowed_and_keys_derived(ctx):
    a, b = add(shop.Brand(name="The North Face"), shop.Brand(name="North Face"))
    assert a.name_key == "the north face" and b.name_key == "north face"


def test_slug_collisions_get_suffix(ctx):
    a, b = add(shop.Brand(name="A B"), shop.Brand(name="A-B"))
    assert (a.slug, b.slug) == ("a-b", "a-b-2")


def test_rename_updates_key_and_keeps_slug(ctx):
    b = add(shop.Brand(name="Puma"))
    slug = b.slug
    b.name = "PUMA SE"
    db.session.commit()
    assert b.name_key == "puma se" and b.slug == slug


def test_rename_into_existing_brand_rejected(ctx):
    add(shop.Brand(name="Puma"))
    b = add(shop.Brand(name="Reebok"))
    b.name = "PUMA"
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_color_hex_format(ctx):
    add(shop.Color(name="Чорний", hex_code="#111111"), shop.Color(name="Без коду"))
    must_fail(shop.Color(name="Bad", hex_code="red"))


# ---------- categories ----------
def test_root_category_duplicates_rejected_despite_null_parent(ctx):
    must_fail(shop.Category(name="одяг"))
    must_fail(shop.Category(name="  Одяг  "))


def test_same_name_under_different_parents_allowed_but_not_twice_under_one(ctx):
    r1 = shop.Category.query.filter_by(name="Одяг").one()
    r2 = shop.Category.query.filter_by(name="Взуття").one()
    add(shop.Category(name="Інше-test", parent_id=r1.id), shop.Category(name="Інше-test", parent_id=r2.id))
    must_fail(shop.Category(name="ІНШЕ-TEST", parent_id=r1.id))


def test_category_slug_unique_and_generated(ctx):
    r1 = shop.Category.query.filter_by(name="Одяг").one()
    a, b = add(shop.Category(name="Тест А", parent_id=r1.id), shop.Category(name="Тест-А", parent_id=r1.id))
    assert a.slug and b.slug and a.slug != b.slug
    must_fail(shop.Category(name="Інша", slug=a.slug))


def test_parent_with_children_cannot_be_deleted(ctx):
    r1 = shop.Category.query.filter_by(name="Одяг").one()
    add(shop.Category(name="Child-test", parent_id=r1.id))
    with pytest.raises(IntegrityError):
        db.session.delete(r1)
        db.session.commit()
    db.session.rollback()


def test_category_with_products_cannot_be_deleted(ctx, product):
    with pytest.raises(Exception):
        shop.Category.query.filter_by(id=product.category_id).delete()
        db.session.commit()
    db.session.rollback()


# ---------- size scales ----------
def test_size_value_label_unique_per_scale_only(ctx):
    s1, s2 = add(shop.SizeScale(code="t1", name="t1"), shop.SizeScale(code="t2", name="t2"))
    add(shop.SizeValue(scale_id=s1.id, label="M", label_key="m"), shop.SizeValue(scale_id=s2.id, label="M", label_key="m"))
    must_fail(shop.SizeValue(scale_id=s1.id, label="m", label_key="m"))
    must_fail(shop.SizeScale(code="t1", name="dup"))


# ---------- variants ----------
@pytest.fixture()
def sizes(ctx):
    sc = add(shop.SizeScale(code="t-apparel", name="t"))
    vals = [shop.SizeValue(scale_id=sc.id, label=l, label_key=l.lower(), position=i) for i, l in enumerate(["M", "L"])]
    add(*vals)
    return vals


def test_variant_defaults_zero_stock_and_base_price(ctx, product, sizes):
    v = add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id))
    assert v.stock == 0 and v.price_override is None and v.is_active is True
    assert v.effective_price == 2000
    v.price_override = 2500
    db.session.commit()
    assert float(v.effective_price) == 2500.0


@pytest.mark.parametrize("stock", [-1, -100])
def test_negative_stock_rejected(ctx, product, sizes, stock):
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, stock=stock))


@pytest.mark.parametrize("price", [0, -1, -0.01])
def test_non_positive_price_override_rejected(ctx, product, sizes, price):
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, price_override=price))


def test_variant_uniqueness_including_null_parts(ctx, product, sizes):
    black = add(shop.Color(name="Чорний"))
    # no color, no length, same size twice -> duplicate even though NULLs
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id))
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id))
    # same size with a color is a different variant; twice is a duplicate
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, color_id=black.id))
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, color_id=black.id))
    # other size fine; length distinguishes (jeans)
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[1].id))
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, length_value_id=sizes[1].id))
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, length_value_id=sizes[1].id))


def test_one_size_variant_without_size_and_color_is_unique_too(ctx, product):
    add(shop.ProductVariant(product_id=product.id))
    must_fail(shop.ProductVariant(product_id=product.id))


def test_sku_unique(ctx, product, sizes):
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, sku="SKU-1"))
    must_fail(shop.ProductVariant(product_id=product.id, size_value_id=sizes[1].id, sku="SKU-1"))
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[1].id, sku=None))


def test_used_color_and_size_cannot_be_deleted(ctx, product, sizes):
    black = add(shop.Color(name="Чорний"))
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id, color_id=black.id))
    for obj in (black, sizes[0]):
        with pytest.raises(IntegrityError):
            db.session.delete(obj)
            db.session.commit()
        db.session.rollback()


def test_deleting_product_removes_its_variants_and_images(ctx, product, sizes):
    add(shop.ProductVariant(product_id=product.id, size_value_id=sizes[0].id),
        shop.ProductImage(product_id=product.id, url="/static/x.jpg", is_primary=True))
    pid = product.id
    shop.Product.query.filter_by(id=pid).delete()     # bulk delete: DB-level ON DELETE CASCADE
    db.session.commit()
    assert shop.ProductVariant.query.filter_by(product_id=pid).count() == 0
    assert shop.ProductImage.query.filter_by(product_id=pid).count() == 0


# ---------- images ----------
def test_multiple_images_one_primary(ctx, product):
    add(shop.ProductImage(product_id=product.id, url="/a.jpg", is_primary=True, position=0),
        shop.ProductImage(product_id=product.id, url="/b.jpg", position=1),
        shop.ProductImage(product_id=product.id, url="/c.jpg", position=2))
    must_fail(shop.ProductImage(product_id=product.id, url="/d.jpg", is_primary=True))
    must_fail(shop.ProductImage(product_id=product.id, url="/b.jpg"))      # same url twice
    assert [i.url for i in db.session.get(shop.Product, product.id).gallery] == ["/a.jpg", "/b.jpg", "/c.jpg"]


def test_each_product_may_have_its_own_primary(ctx, product):
    other = add(shop.Product(name="TEST 2", price=10, category_id=product.category_id))
    add(shop.ProductImage(product_id=product.id, url="/a.jpg", is_primary=True),
        shop.ProductImage(product_id=other.id, url="/a.jpg", is_primary=True))


def test_deleting_color_keeps_image(ctx, product):
    c = add(shop.Color(name="Зелений"))
    img = add(shop.ProductImage(product_id=product.id, url="/g.jpg", color_id=c.id))
    db.session.delete(c)
    db.session.commit()
    assert db.session.get(shop.ProductImage, img.id).color_id is None


# ---------- product links & legacy fields ----------
def test_brand_in_use_cannot_be_deleted_and_legacy_brand_string_is_untouched(ctx, product):
    b = add(shop.Brand(name="Nike"))
    product.brand = "Massimo Dutti"
    product.brand_id = b.id
    product.stock = 7
    db.session.commit()
    with pytest.raises(IntegrityError):
        db.session.delete(b)
        db.session.commit()
    db.session.rollback()
    p = db.session.get(shop.Product, product.id)
    assert (p.brand, p.stock, p.brand_ref.name) == ("Massimo Dutti", 7, "Nike")


def test_legacy_columns_still_exist_with_unchanged_names(ctx):
    cols = {c.name for c in shop.Product.__table__.columns}
    assert {"stock", "sizes", "brand", "color", "material", "type", "images", "image_url", "gender"} <= cols
