# Catalog migrations (Alembic via Flask-Migrate) — local instructions and rollback

Everything below is for a **local dev database**. Never point these commands at production without
a separate written approval, a verified backup and the rollback rehearsed on a copy.

## Fresh local database
Start the app once (`DATABASE_URL` → empty local DB). It creates the schema at head and stamps it.
Then optionally seed the approved categories/size scales:

    flask --app app catalog seed-taxonomy            # dry-run, writes nothing
    flask --app app catalog seed-taxonomy --apply    # idempotent; creates NO brands/colors/products/stock

## Legacy database (schema from before the catalog work)
The app **refuses to start** on an outdated schema (clear message) so it never half-works.

    pg_dump -Fc -f backup-$(date +%F-%H%M).dump "$DATABASE_URL"       # 1. backup, verify with pg_restore -l
    CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db upgrade            # 2. additive migration 0001
    flask --app app catalog seed-taxonomy && flask --app app catalog seed-taxonomy --apply   # 3. optional

`CLEVER_SKIP_STARTUP_TASKS=1` turns off import-time `create_all`, seeds and ad-hoc `ALTER TABLE`s
(they would query columns that do not exist yet). Use it **only** for `flask db ...`.

What 0001 changes: new tables `size_scale, size_value, brand, color, material, product_variant, product_image`;
new nullable/defaulted columns on `category` (`parent_id, slug, name_key, position, is_active, size_scale_id,
length_scale_id`) and `product` (`brand_id, material_id, legacy_stock, legacy_sizes`).
Back-filled: `category.name_key/slug` (from names) and `product.legacy_stock/legacy_sizes` (frozen copies of
`stock`/`sizes`). **Unchanged: every pre-existing column and row.** Legacy duplicate categories (same normalized
name at the same level) keep `name_key = NULL` and are reported in the output for manual resolution.

## Rollback
1. Preferred (nothing new entered yet, or new data may be discarded):

       CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db downgrade base

   Drops the new tables/columns/indexes; legacy data is untouched (covered by a byte-for-byte test).
   **Data entered into the new tables (variants, stock, brands, images) is lost** — export it first if needed.
2. Full restore: `pg_restore --clean --if-exists -d "$DATABASE_URL" backup-….dump` (from step 1 of the upgrade).
3. Code rollback: redeploy the previous release. The previous code ignores the new columns/tables, so it keeps
   working on an upgraded database (additive design), **except** that it would not stamp/guard anything.

## Deploy-order caveat (important)
New code + old schema = startup error by design. On Railway run the upgrade as a **pre-deploy command**
(`CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db upgrade`) or run it once manually before switching traffic.
`Product.stock` / `sizes` are still used by the current storefront; variants are not read by it yet (Phase 2+).

## Tests
    export TEST_DATABASE_URL=postgresql://USER:PASS@127.0.0.1:5432/clever_test   # must be local and end in _test
    python -m pytest tests          # the role needs CREATEDB (migration tests create/drop scratch *_test DBs)

## Later revisions

`0002_payment_state`, `0003_order_tokens_audit`, `0004_admin_accounts` are additive too and are applied by the same `db upgrade`.
After 0004 create the first administrator (`flask --app app admin create-owner <login>`): until then nobody can sign in to /admin.
