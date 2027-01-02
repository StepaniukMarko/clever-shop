"""Migration tests on throw-away LOCAL databases (name ends in _test) built from the ORIGINAL (e9fdb05) schema
plus SYNTHETIC rows. Never touches real data."""
import os
import subprocess
import sys
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

import app as shop
from catalog import schema as cschema

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures")
BASE_URL = os.environ["TEST_DATABASE_URL"]
LEGACY_TABLES = ["blog_post", "category", "email_subscriber", "notification_subscriber", "order",
                 "product", "promo_code", "review", "user", "user_bonus"]
NEW_TABLES = {"size_scale", "size_value", "brand", "color", "material", "product_variant", "product_image"}


def _url_for(dbname):
    p = urlsplit(BASE_URL)
    return urlunsplit(p._replace(path="/" + dbname))


def _admin(sql, dbname="postgres"):
    eng = sa.create_engine(_url_for(dbname), isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(sa.text(sql))
    eng.dispose()


LEAKED_CONNECTIONS = []      # names of databases whose teardown found a connection that OUR code forgot to close


def _sqlstate(exc):
    o = getattr(exc, "orig", None)
    return getattr(o, "sqlstate", None) or getattr(o, "pgcode", None)


def _drop_db(name, deadline=30.0):
    """Drop a throw-away database without relying on DROP ... WITH (FORCE).

    Root cause of the former flaky teardown (reproduced 30/30 with autovacuum_naptime=1s): FORCE must terminate every
    other backend, but an autovacuum worker belongs to the superuser and the test role may not terminate it
    ('permission denied to terminate process'). So:
      1. wait (condition-based, not a blind sleep) until OUR role has no backend left on the database; stragglers are
         recorded as leaks (a real leak of our own code must be visible, not silently force-killed) and terminated;
      2. plain DROP DATABASE, retried only while the server says the database is in use / a foreign worker is
         attached (SQLSTATE 55006 / 42501), until a deadline. Any other error is raised at once.
    """
    import time
    own = ("SELECT pid FROM pg_stat_activity WHERE datname = :d AND usename = current_user "
           "AND pid <> pg_backend_pid()")
    end = time.monotonic() + 3.0
    while True:
        eng = sa.create_engine(_url_for("postgres"), isolation_level="AUTOCOMMIT")
        try:
            with eng.connect() as c:
                pids = [r[0] for r in c.execute(sa.text(own), {"d": name})]
                if pids and time.monotonic() >= end:
                    LEAKED_CONNECTIONS.append(name)
                    for pid in pids:
                        c.execute(sa.text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                    pids = []
        finally:
            eng.dispose()
        if not pids:
            break
        time.sleep(0.05)
    stop = time.monotonic() + deadline
    while True:
        try:
            _admin(f'DROP DATABASE IF EXISTS "{name}"')
            return
        except sa.exc.DBAPIError as e:
            if _sqlstate(e) not in ("55006", "42501") or time.monotonic() > stop:
                raise
            time.sleep(0.1)


def run_flask(url, *args, skip=True):
    env = dict(os.environ, DATABASE_URL=url, APP_ENV="testing", SECRET_KEY="x" * 40)
    env.pop("CLEVER_SKIP_STARTUP_TASKS", None)
    if skip:
        env["CLEVER_SKIP_STARTUP_TASKS"] = "1"
    return subprocess.run([sys.executable, "-m", "flask", "--app", "app", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def psql_file(url, *files):
    for f in files:
        r = subprocess.run(["psql", "-q", "-v", "ON_ERROR_STOP=1", url, "-f", os.path.join(FIX, f)],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


@pytest.fixture()
def legacy_db():
    name = "clever_mig_" + uuid.uuid4().hex[:8] + "_test"
    assert name.endswith("_test")
    _admin(f'CREATE DATABASE "{name}"')
    url = _url_for(name)
    psql_file(url, "legacy_schema.sql", "legacy_rows.sql")
    eng = sa.create_engine(url)
    yield url, eng
    eng.dispose()
    _drop_db(name)


def legacy_digest(eng, columns_by_table):
    """md5 of every legacy column of every legacy row, table by table."""
    out = {}
    with eng.connect() as c:
        for t, cols in columns_by_table.items():
            collist = ", ".join(f'"{x}"' for x in cols)
            out[t] = c.execute(sa.text(
                f'SELECT count(*), md5(coalesce(string_agg(r::text, \'|\' ORDER BY r::text), \'\')) '
                f'FROM (SELECT {collist} FROM "{t}") r')).one()
    return out


def columns(eng):
    insp = sa.inspect(eng)
    return {t: [c["name"] for c in insp.get_columns(t)] for t in LEGACY_TABLES}


def tables(eng):
    return set(sa.inspect(eng).get_table_names())


def test_fixture_is_really_the_legacy_schema(legacy_db):
    url, eng = legacy_db
    assert not (NEW_TABLES & tables(eng))
    assert "brand_id" not in columns(eng)["product"] and "parent_id" not in columns(eng)["category"]
    assert "alembic_version" not in tables(eng)


def test_upgrade_preserves_every_legacy_value(legacy_db):
    url, eng = legacy_db
    before_cols = columns(eng)
    before = legacy_digest(eng, before_cols)
    r = run_flask(url, "db", "upgrade")
    assert r.returncode == 0, r.stderr
    assert NEW_TABLES <= tables(eng)
    assert legacy_digest(eng, before_cols) == before           # byte-for-byte for all pre-existing columns
    with eng.connect() as c:
        rows = c.execute(sa.text("SELECT stock, legacy_stock, sizes, legacy_sizes FROM product ORDER BY id")).all()
        assert all(r.stock == r.legacy_stock and r.sizes == r.legacy_sizes for r in rows)
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == cschema.head_revision()


def test_upgrade_creates_no_commercial_data(legacy_db):
    url, eng = legacy_db
    with eng.connect() as c:
        n_products = c.execute(sa.text("SELECT count(*) FROM product")).scalar()
        n_cats = c.execute(sa.text("SELECT count(*) FROM category")).scalar()
    assert run_flask(url, "db", "upgrade").returncode == 0
    with eng.connect() as c:
        for t in ("brand", "color", "material", "product_variant", "product_image", "size_scale", "size_value"):
            assert c.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar() == 0, t
        assert c.execute(sa.text("SELECT count(*) FROM product")).scalar() == n_products
        assert c.execute(sa.text("SELECT count(*) FROM category")).scalar() == n_cats
        assert c.execute(sa.text("SELECT count(*) FROM product WHERE brand_id IS NOT NULL OR material_id IS NOT NULL")).scalar() == 0


def test_category_backfill_and_duplicate_handling(legacy_db):
    url, eng = legacy_db
    r = run_flask(url, "db", "upgrade")
    assert "duplicates another category" in (r.stdout + r.stderr)
    with eng.connect() as c:
        rows = {r.id: r for r in c.execute(sa.text("SELECT id, name, name_key, slug, parent_id FROM category"))}
    assert (rows[1].name_key, rows[1].slug) == ("одяг", "clothing")
    assert rows[2].slug == "footwear" and rows[3].slug == "accessories"
    assert rows[4].name == "Одяг " and rows[4].name_key is None and rows[4].slug == "category-4"   # reported, not merged
    assert all(r.parent_id is None for r in rows.values())


def test_upgrade_is_idempotent(legacy_db):
    url, eng = legacy_db
    assert run_flask(url, "db", "upgrade").returncode == 0
    snap = legacy_digest(eng, columns(eng))
    assert run_flask(url, "db", "upgrade").returncode == 0
    # force the revision to re-run against an already-migrated schema
    with eng.begin() as c:
        c.execute(sa.text("DELETE FROM alembic_version"))
    r = run_flask(url, "db", "upgrade")
    assert r.returncode == 0, r.stderr
    assert legacy_digest(eng, columns(eng)) == snap


def test_upgrade_after_create_all_already_made_some_new_tables(legacy_db):
    url, eng = legacy_db
    with eng.begin() as c:       # what db.create_all() at import time could have done first
        c.execute(sa.text("CREATE TABLE brand (id serial primary key, name varchar(100) not null, "
                          "name_key varchar(120) not null unique, slug varchar(120) not null unique, "
                          "is_active boolean not null default true, position int not null default 0, "
                          "created_at timestamp not null default now())"))
        c.execute(sa.text("INSERT INTO brand (name,name_key,slug) VALUES ('Keep','keep','keep')"))
    r = run_flask(url, "db", "upgrade")
    assert r.returncode == 0, r.stderr
    with eng.connect() as c:
        assert c.execute(sa.text("SELECT name FROM brand")).scalar() == "Keep"


def test_downgrade_restores_legacy_schema_and_data(legacy_db):
    url, eng = legacy_db
    cols0 = columns(eng)
    d0 = legacy_digest(eng, cols0)
    assert run_flask(url, "db", "upgrade").returncode == 0
    r = run_flask(url, "db", "downgrade", "base")
    assert r.returncode == 0, r.stderr
    assert columns(eng) == cols0
    assert not (NEW_TABLES & tables(eng))
    assert legacy_digest(eng, cols0) == d0


def test_migrated_schema_matches_models(legacy_db):
    """Alembic autogenerate sees no difference for the catalog objects."""
    url, eng = legacy_db
    assert run_flask(url, "db", "upgrade").returncode == 0
    mine = NEW_TABLES | {"category", "product"}
    with eng.connect() as conn:
        mc = MigrationContext.configure(conn, opts={"compare_type": True})
        diffs = compare_metadata(mc, shop.db.metadata)

    def touches(d):
        d = d if isinstance(d, list) else [d]
        out = []
        for x in d:
            kind = x[0]
            obj = x[1]
            tname = getattr(obj, "table", None)
            tname = tname.name if tname is not None else getattr(obj, "name", None)
            if kind in ("add_table", "remove_table"):
                tname = obj.name
            if kind in ("add_column", "remove_column"):
                tname = x[2]
            out.append((kind, tname, x))
        return out

    relevant = []
    new_cols = {"parent_id", "slug", "name_key", "position", "is_active", "size_scale_id", "length_scale_id",
                "brand_id", "material_id", "legacy_stock", "legacy_sizes"}
    for d in diffs:
        for kind, tname, x in touches(d):
            text_ = repr(x)
            if tname in NEW_TABLES or (tname in ("category", "product") and any(c in text_ for c in new_cols)):
                relevant.append(text_[:200])
    assert relevant == [], relevant


def test_app_refuses_to_start_on_outdated_schema_with_clear_message(legacy_db):
    url, _ = legacy_db
    r = run_flask(url, "routes", skip=False)
    assert r.returncode != 0
    assert "flask --app app db upgrade" in r.stderr and "Back up the database" in r.stderr


def test_app_starts_after_upgrade_without_duplicating_roots(legacy_db):
    url, eng = legacy_db
    assert run_flask(url, "db", "upgrade").returncode == 0
    r = run_flask(url, "routes", skip=False)
    assert r.returncode == 0, r.stderr
    with eng.connect() as c:
        names = [x[0] for x in c.execute(sa.text("SELECT name FROM category WHERE parent_id IS NULL ORDER BY id"))]
    assert names == ["Одяг", "Взуття", "Аксесуари", "Одяг "]          # nothing auto-created, nothing removed


def test_fresh_database_gets_head_schema_and_stamp():
    name = "clever_mig_" + uuid.uuid4().hex[:8] + "_test"
    _admin(f'CREATE DATABASE "{name}"')
    try:
        url = _url_for(name)
        r = run_flask(url, "routes", skip=False)
        assert r.returncode == 0, r.stderr
        eng = sa.create_engine(url)
        assert NEW_TABLES <= tables(eng)
        assert cschema.schema_state(eng) == "current"
        eng.dispose()
    finally:
        _drop_db(name)


def test_upgrade_on_empty_database_explains_itself():
    name = "clever_mig_" + uuid.uuid4().hex[:8] + "_test"
    _admin(f'CREATE DATABASE "{name}"')
    try:
        r = run_flask(_url_for(name), "db", "upgrade")
        assert r.returncode != 0 and "Legacy tables" in (r.stderr + r.stdout)
    finally:
        _drop_db(name)


# ---------------------------------------------------------------- 0002_payment_state (Phase 2D)
PAY_COLS = {"payment_method", "stock_state", "reserved_until", "paid_at", "liqpay_payment_id", "payment_note"}


def test_0002_is_additive_keeps_existing_orders_untouched_and_is_reversible(legacy_db):
    url, eng = legacy_db
    with eng.begin() as c:                                   # synthetic legacy orders (no real customer data)
        for i, (st, ps) in enumerate([("нове", "pending"), ("оплачено", "paid"), ("скасовано", "pending")], 1):
            c.execute(sa.text('INSERT INTO "order" (customer_name, customer_phone, customer_email, delivery, items, total_price, status, payment_status) '
                              "VALUES (:n, '+380500000000', 'synthetic@example.invalid', 'Тест', '[]', :t, :s, :p)"),
                      dict(n=f"Synthetic {i}", t=1000.0 * i, s=st, p=ps))
    order_cols = [c for c in columns(eng)["order"]]
    d0 = legacy_digest(eng, {"order": order_cols})
    assert d0["order"][0] >= 3
    assert run_flask(url, "db", "upgrade", "0001_catalog_schema").returncode == 0
    assert not (PAY_COLS & set(columns(eng)["order"])) and "payment_event" not in tables(eng)
    r = run_flask(url, "db", "upgrade", "0002_payment_state")
    assert r.returncode == 0, r.stderr
    assert PAY_COLS <= set(columns(eng)["order"]) and "payment_event" in tables(eng)
    assert legacy_digest(eng, {"order": order_cols}) == d0                  # existing order data is byte-identical
    with eng.connect() as c:
        assert c.execute(sa.text(f'SELECT count(*) FROM "order" WHERE {" OR ".join(x + " IS NOT NULL" for x in sorted(PAY_COLS))}')).scalar() == 0
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0002_payment_state"
    assert run_flask(url, "db", "upgrade", "0002_payment_state").returncode == 0     # idempotent
    r = run_flask(url, "db", "downgrade", "0001_catalog_schema")
    assert r.returncode == 0, r.stderr
    assert not (PAY_COLS & set(columns(eng)["order"])) and "payment_event" not in tables(eng)
    assert legacy_digest(eng, {"order": order_cols}) == d0


def test_0002_tolerates_columns_that_create_all_already_added(legacy_db):
    url, eng = legacy_db
    assert run_flask(url, "db", "upgrade", "0001_catalog_schema").returncode == 0
    with eng.begin() as c:
        c.execute(sa.text('ALTER TABLE "order" ADD COLUMN payment_method VARCHAR(20)'))
    assert run_flask(url, "db", "upgrade").returncode == 0
    assert PAY_COLS <= set(columns(eng)["order"])


# ---------------------------------------------------------------- 0003_order_tokens_audit (Phase 2E)
def test_0003_is_additive_leaves_old_orders_without_a_page_token_and_is_reversible(legacy_db):
    url, eng = legacy_db
    with eng.begin() as c:
        for i in (1, 2, 3):
            c.execute(sa.text('INSERT INTO "order" (customer_name, customer_phone, customer_email, delivery, items, total_price, status, payment_status) '
                              "VALUES (:n, '+380500000000', 'synthetic@example.invalid', 'Тест', '[]', 1000, 'нове', 'pending')"), dict(n=f"Synthetic {i}"))
    order_cols = columns(eng)["order"]
    d0 = legacy_digest(eng, {"order": order_cols})
    assert run_flask(url, "db", "upgrade", "0002_payment_state").returncode == 0
    assert "access_token_hash" not in columns(eng)["order"] and "admin_audit_log" not in tables(eng)
    d1 = legacy_digest(eng, {"order": order_cols})
    r = run_flask(url, "db", "upgrade", "0003_order_tokens_audit")
    assert r.returncode == 0, r.stderr
    assert "access_token_hash" in {c["name"] for c in sa.inspect(eng).get_columns("order")} and "admin_audit_log" in tables(eng)
    assert legacy_digest(eng, {"order": order_cols}) == d1                    # existing order data untouched
    with eng.connect() as c:
        assert c.execute(sa.text('SELECT count(*) FROM "order" WHERE access_token_hash IS NOT NULL')).scalar() == 0   # no shared fallback token
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0003_order_tokens_audit"
    idx = {i["name"]: i for i in sa.inspect(eng).get_indexes("order")}
    assert idx["ix_order_access_token_hash"]["unique"]
    assert run_flask(url, "db", "upgrade", "0003_order_tokens_audit").returncode == 0                   # idempotent
    r = run_flask(url, "db", "downgrade", "0002_payment_state")
    assert r.returncode == 0, r.stderr
    assert "access_token_hash" not in {c["name"] for c in sa.inspect(eng).get_columns("order")} and "admin_audit_log" not in tables(eng)
    assert legacy_digest(eng, {"order": order_cols}) == d1


# ---------------------------------------------------------------- 0004_admin_accounts (Phase 2F)
def test_0004_is_additive_creates_no_account_keeps_the_audit_log_and_is_reversible(legacy_db):
    url, eng = legacy_db
    assert run_flask(url, "db", "upgrade", "0003_order_tokens_audit").returncode == 0
    with eng.begin() as c:
        c.execute(sa.text("INSERT INTO admin_audit_log (created_at, actor, action, result) VALUES (now(), 'admin', 'old', 'ok')"))
    before = {t: [c["name"] for c in sa.inspect(eng).get_columns(t)] for t in tables(eng) if t != "alembic_version"}
    d1 = legacy_digest(eng, before)
    for _ in range(2):                                                       # second run: idempotent
        r = run_flask(url, "db", "upgrade")
        assert r.returncode == 0, r.stderr
    assert {"admin_user", "admin_session", "admin_login_attempt"} <= tables(eng)
    assert legacy_digest(eng, before) == d1
    with eng.connect() as c:
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == cschema.head_revision() == "0004_admin_accounts"
        assert c.execute(sa.text("SELECT count(*) FROM admin_user")).scalar() == 0          # no default administrator
    r = run_flask(url, "db", "downgrade", "0003_order_tokens_audit")
    assert r.returncode == 0, r.stderr
    assert not ({"admin_user", "admin_session", "admin_login_attempt"} & tables(eng))
    assert {t: [c["name"] for c in sa.inspect(eng).get_columns(t)] for t in tables(eng) if t != "alembic_version"} == before
    assert legacy_digest(eng, before) == d1


def test_teardown_reports_a_connection_leak_and_still_drops_the_database():
    """The teardown must not hide a leak: a forgotten connection is recorded, terminated, and the database dropped."""
    name = "clever_leak_" + uuid.uuid4().hex[:8] + "_test"
    _admin(f'CREATE DATABASE "{name}"')
    eng = sa.create_engine(_url_for(name))
    eng.connect().close()                      # pooled connection stays open on purpose (no dispose)
    held = eng.connect()
    try:
        _drop_db(name)
        assert LEAKED_CONNECTIONS == [name]
        with sa.create_engine(_url_for("postgres"), isolation_level="AUTOCOMMIT").connect() as c:
            assert c.execute(sa.text("SELECT count(*) FROM pg_database WHERE datname = :d"), {"d": name}).scalar() == 0
    finally:
        LEAKED_CONNECTIONS.clear()
        try:
            held.close()
        except Exception:
            pass
        eng.dispose()


def test_zz_no_test_leaked_a_database_connection():
    """Last test of the module: a connection our own code forgot to close fails the run instead of being silently
    force-killed at teardown (teardown of the final fixture is not covered, the others are)."""
    assert LEAKED_CONNECTIONS == []
