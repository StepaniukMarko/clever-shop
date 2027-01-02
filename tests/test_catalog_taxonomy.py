"""Approved taxonomy seed: idempotent, dry-run by default, creates no commercial data."""
import pytest

import app as shop
from catalog.cli import run_seed
from catalog.keys import normalize_key
from catalog.taxonomy import LEGACY_TYPE_MAP, SIZE_SCALES, TAXONOMY

db = shop.db

# Literal list from the owner's brief (kept independent of taxonomy.py on purpose)
OWNER_LIST = {
    "Одяг": ["Футболки та поло", "Сорочки", "Худі та світшоти", "Светри та кардигани", "Джинси",
             "Штани та джогери", "Шорти", "Куртки та верхній одяг"],
    "Взуття": ["Кросівки", "Кеди", "Повсякденне взуття", "Черевики та чоботи", "Сандалі та сланці"],
    "Аксесуари": ["Кепки та бейсболки", "Шапки", "Сумки та рюкзаки", "Гаманці", "Ремені", "Шкарпетки", "Окуляри"],
}


@pytest.fixture()
def ctx(flask_app):
    with flask_app.app_context():
        yield


def seed(apply_=True):
    return run_seed(db, shop.Category, shop.catalog_models, apply_)


def counts():
    return {k: getattr(shop, k).query.count() for k in
            ("Category", "SizeScale", "SizeValue", "Brand", "Color", "Material", "Product", "ProductVariant", "ProductImage")}


def test_dry_run_writes_nothing(ctx):
    before = counts()
    r = seed(apply_=False)
    assert r["created"] > 0 and counts() == before


def test_apply_creates_exactly_owner_list_plus_dresses(ctx):
    seed()
    roots = shop.Category.query.filter_by(parent_id=None).all()
    assert sorted(r.name for r in roots) == sorted(OWNER_LIST)
    for r in roots:
        names = {c.name for c in r.children}
        expected = set(OWNER_LIST[r.name]) | ({"Сукні"} if r.name == "Одяг" else set())
        assert names == expected, r.name
    assert shop.Category.query.count() == 3 + 21


def test_idempotent(ctx):
    seed()
    snap = counts()
    r = seed()
    assert counts() == snap and r["created"] == 0


def test_existing_legacy_roots_are_reused_not_duplicated(ctx):
    ids = {c.name: c.id for c in shop.Category.query.filter_by(parent_id=None)}
    seed()
    assert {c.name: c.id for c in shop.Category.query.filter_by(parent_id=None)} == ids


def test_no_commercial_data_invented(ctx):
    seed()
    c = counts()
    assert (c["Brand"], c["Color"], c["Material"], c["Product"], c["ProductVariant"], c["ProductImage"]) == (0,) * 6


def test_size_scales_match_owner_decisions(ctx):
    seed()
    lab = lambda code: [v.label for v in shop.SizeScale.query.filter_by(code=code).one().values]
    assert lab("apparel") == ["XS", "S", "M", "L", "XL", "XXL"]
    assert lab("footwear_eu") == [str(n) for n in range(36, 48)]
    assert lab("jeans_waist") and lab("jeans_length")


def _sub(name):
    return shop.Category.query.filter(shop.Category.parent_id.isnot(None), shop.Category.name == name).one()


def test_scale_assignment(ctx):
    seed()
    jeans = _sub("Джинси")
    assert (jeans.size_scale.code, jeans.length_scale.code) == ("jeans_waist", "jeans_length")
    assert _sub("Кросівки").size_scale.code == "footwear_eu"
    assert _sub("Сорочки").size_scale.code == "apparel" and _sub("Сорочки").length_scale is None
    assert _sub("Гаманці").size_scale is None          # accessories: no scale defined by owner


def test_seed_never_overwrites_admin_changes(ctx):
    seed()
    shirts = _sub("Сорочки")
    shirts.position = 99
    shirts.is_active = False
    shirts.size_scale_id = shop.SizeScale.query.filter_by(code="footwear_eu").one().id
    db.session.commit()
    seed()
    shirts = _sub("Сорочки")
    assert (shirts.position, shirts.is_active, shirts.size_scale.code) == (99, False, "footwear_eu")


def test_slugs_unique_and_keys_present(ctx):
    seed()
    cats = shop.Category.query.all()
    assert len({c.slug for c in cats}) == len(cats) and all(c.slug and c.name_key for c in cats)
    assert len({(c.parent_id or 0, c.name_key) for c in cats}) == len(cats)


def test_taxonomy_constants_are_consistent():
    slugs = [s for _r, s, ch in TAXONOMY] + [c[1] for _r, _s, ch in TAXONOMY for c in ch]
    assert len(slugs) == len(set(slugs))
    child_slugs = {c[1] for _r, _s, ch in TAXONOMY for c in ch}
    assert {v for v in LEGACY_TYPE_MAP.values() if v} <= child_slugs
    assert LEGACY_TYPE_MAP["аксесуари"] is None and LEGACY_TYPE_MAP["інше"] is None   # manual classification
    assert LEGACY_TYPE_MAP["сукня"] == "dresses"
    assert len({normalize_key(n) for r, _s, ch in TAXONOMY for n in [r] + [c[0] for c in ch]}) == 3 + 21


def test_cli_dry_run_and_apply(flask_app, ctx):
    runner = flask_app.test_cli_runner()
    r = runner.invoke(args=["catalog", "seed-taxonomy"])
    assert r.exit_code == 0 and "DRY-RUN" in r.output and shop.Category.query.count() == 3
    r = runner.invoke(args=["catalog", "seed-taxonomy", "--apply"])
    assert r.exit_code == 0 and "APPLIED" in r.output and shop.Category.query.count() == 24
