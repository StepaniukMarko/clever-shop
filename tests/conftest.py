"""Test harness. SAFETY: refuses to run unless TEST_DATABASE_URL is a LOCAL database whose name ends in _test.
Never reads or touches production settings."""
import os, sys
import pytest
from werkzeug.security import generate_password_hash

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TEST_ADMIN_PASSWORD = "test-admin-password-not-real"
url = os.environ.get("TEST_DATABASE_URL", "")
local = ("@127.0.0.1:" in url) or ("@localhost:" in url)
if not url or not local or not url.rsplit("/", 1)[-1].endswith("_test"):
    pytest.exit("Refusing to run: set TEST_DATABASE_URL to a LOCAL database named *_test", returncode=2)

os.environ.update(
    DATABASE_URL=url,
    APP_ENV="testing",
    SECRET_KEY="test-only-secret-key-" + "x" * 32,
    ADMIN_PASSWORD_HASH=generate_password_hash(TEST_ADMIN_PASSWORD),
    LIQPAY_PUBLIC_KEY="sandbox_test_public",
    LIQPAY_PRIVATE_KEY="sandbox_test_private",
)
for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(k, None)

import app as shop  # noqa: E402


@pytest.fixture(scope="session")
def flask_app():
    shop.app.config.update(TESTING=True)
    if getattr(shop, "limiter", None) is not None:
        shop.limiter.enabled = False
    return shop.app


@pytest.fixture(autouse=True)
def clean_db(flask_app):
    with flask_app.app_context():
        for model in (shop.ProductVariant, shop.ProductImage, shop.Order, shop.PromoCode, shop.Product,
                      shop.Brand, shop.Color, shop.Material):
            shop.db.session.query(model).delete()
        C = shop.Category
        C.query.update({C.size_scale_id: None, C.length_scale_id: None})
        C.query.filter(C.parent_id.isnot(None)).delete()
        C.query.filter(C.name.notin_(["Одяг", "Взуття", "Аксесуари"])).delete(synchronize_session=False)
        shop.SizeValue.query.delete()
        shop.SizeScale.query.delete()
        shop.db.session.commit()
    yield


@pytest.fixture()
def client(flask_app):
    return flask_app.test_client()


@pytest.fixture()
def make_product(flask_app):
    def _make(price=2200, sizes="S,M,L,XL", name="Футболка Test", **kw):
        with flask_app.app_context():
            cat = shop.Category.query.first()
            p = shop.Product(name=name, price=price, sizes=sizes, category_id=cat.id, stock=5, **kw)
            shop.db.session.add(p)
            shop.db.session.commit()
            return p.id
    return _make


@pytest.fixture()
def order_count(flask_app):
    def _count():
        with flask_app.app_context():
            return shop.Order.query.count()
    return _count
