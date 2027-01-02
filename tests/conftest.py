"""Test harness. SAFETY: refuses to run unless TEST_DATABASE_URL is a LOCAL database whose name ends in _test.
Never reads or touches production settings."""
import os, sys
import pytest
from flask.testing import FlaskClient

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
    LIQPAY_PUBLIC_KEY="sandbox_test_public",
    LIQPAY_PRIVATE_KEY="sandbox_test_private",
)
for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(k, None)

import app as shop  # noqa: E402


class BrowserClient(FlaskClient):
    """Does what static/csrf.js does in the browser, for STOREFRONT endpoints only: adds the CSRF token to unsafe requests.
    Admin endpoints are never helped (their tests pass the token explicitly). `client.csrf_js = False` = a caller without our script."""
    csrf_js = True
    STOREFRONT = ("/checkout", "/api/quick-order", "/api/cart/validate", "/api/promo/validate", "/api/subscribe", "/api/notify",
                  "/login", "/register", "/logout")

    def open(self, *args, **kw):
        path = args[0] if args and isinstance(args[0], str) else kw.get("path", "")
        if (self.csrf_js and isinstance(path, str) and kw.get("method", "GET") not in ("GET", "HEAD")
                and (path.split("?")[0] in self.STOREFRONT or path.endswith("/reviews"))):
            headers = dict(kw.get("headers") or {})
            if "X-CSRFToken" not in headers:
                headers["X-CSRFToken"] = fetch_csrf(self)
                kw["headers"] = headers
        return super().open(*args, **kw)


def fetch_csrf(client):
    import flask
    if flask.has_app_context():           # a long app context in a test shares flask.g between requests
        flask.g.pop("csrf_token", None)
    tok = client.get("/api/csrf-token").get_json()["token"]
    if flask.has_app_context():
        flask.g.pop("csrf_token", None)
    return tok


@pytest.fixture(scope="session")
def flask_app():
    shop.app.config.update(TESTING=True)
    shop.app.test_client_class = BrowserClient
    if getattr(shop, "limiter", None) is not None:
        shop.limiter.enabled = False
    return shop.app


@pytest.fixture(autouse=True)
def clean_db(flask_app):
    with flask_app.app_context():
        for model in (shop.AdminSession, shop.AdminLoginAttempt, shop.AdminUser, shop.ProductVariant, shop.ProductImage, shop.PaymentEvent, shop.Order, shop.PromoCode, shop.Review, shop.NotificationSubscriber,
                      shop.UserBonus, shop.User, shop.EmailSubscriber, shop.Product,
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


_HASHES = {}


def engine():
    with shop.app.app_context():
        return shop.db.engine


def make_admin(username="admin", password=TEST_ADMIN_PASSWORD, role="owner", active=True, must_change=False):
    """Insert an administrator account (the scrypt hash is computed once per password to keep the suite fast). -> id"""
    import admin_accounts
    h = _HASHES.setdefault(password, None) or _HASHES.update({password: admin_accounts.hash_password(password)}) or _HASHES[password]
    with engine().begin() as c:
        t = shop.AdminUser.__table__
        from datetime import datetime
        row = c.execute(t.select().where(t.c.username == username)).first()
        if row:
            return row.id
        from sqlalchemy.dialects.postgresql import insert       # parallel tests may create the same account at the same moment
        c.execute(insert(t).values(username=username, password_hash=h, role=role, is_active=active, must_change_password=must_change,
                                   created_at=datetime.utcnow()).on_conflict_do_nothing())
        return c.execute(shop.db.select(t.c.id).where(t.c.username == username)).scalar()


def sign_in(client, username="admin", **kw):
    """Give `client` a real server-side administrator session (the same rows the login form creates). -> session token"""
    import secrets
    from datetime import datetime
    import admin_accounts
    uid, token, now = make_admin(username, **kw), secrets.token_urlsafe(32), datetime.utcnow()
    with engine().begin() as c:
        c.execute(shop.AdminSession.__table__.insert().values(token_hash=admin_accounts._hash(token), admin_id=uid, created_at=now, last_seen_at=now))
    with client.session_transaction() as sess:
        sess["admin_token"] = token
    return token


def admin_headers(client):
    """Sign `client` in as an administrator (once) and return the CSRF header the admin pages send (CSRF stays ON in tests)."""
    with client.session_transaction() as sess:
        signed_in = "admin_token" in sess
    if not signed_in:
        sign_in(client)
    return {"X-CSRFToken": fetch_csrf(client)}
