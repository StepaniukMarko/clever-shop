"""catalog schema phase 1: categories tree, brands, colors, materials, size scales, variants, images

Purely ADDITIVE. No legacy column or row is modified, except that NEW columns are back-filled:
  category.name_key / category.slug   (derived from existing names)
  product.legacy_stock / legacy_sizes (frozen copies of stock / sizes)
Idempotent: safe if db.create_all() already created some of these objects.
Does NOT create brands, colors, products, variants or stock, and does not classify products.

Revision ID: 0001_catalog_schema
Revises:
"""
import re
import unicodedata

import sqlalchemy as sa
from alembic import op

revision = "0001_catalog_schema"
down_revision = None
branch_labels = None
depends_on = None

_APOS = "'’ʼ‘`´"
ROOT_SLUGS = {"одяг": "clothing", "взуття": "footwear", "аксесуари": "accessories"}


def _key(v):  # frozen copy of catalog.keys.normalize_key (migrations must not depend on app code)
    s = unicodedata.normalize("NFKC", str(v)).casefold()
    s = "".join(c for c in s if c not in _APOS)
    return re.sub(r"\s+", " ", s).strip()


def _insp():
    return sa.inspect(op.get_bind())


def _has_table(name):
    return name in _insp().get_table_names()


def _has_col(table, col):
    return col in {c["name"] for c in _insp().get_columns(table)}


def _has_index(table, name):
    return name in {i["name"] for i in _insp().get_indexes(table)}


def _create(name, *cols_and_constraints):
    if not _has_table(name):
        op.create_table(name, *cols_and_constraints)


def upgrade():
    if not (_has_table("category") and _has_table("product")):
        raise RuntimeError("Legacy tables 'category'/'product' are missing. Start the app once on an empty DB "
                           "(it creates the schema at head and stamps it) instead of running this migration.")
    true, false, zero = sa.text("true"), sa.text("false"), sa.text("0")

    _create("size_scale",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("code", sa.String(40), nullable=False, unique=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=true))
    _create("size_value",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("scale_id", sa.Integer, sa.ForeignKey("size_scale.id", ondelete="CASCADE"), nullable=False),
            sa.Column("label", sa.String(20), nullable=False),
            sa.Column("label_key", sa.String(20), nullable=False),
            sa.Column("position", sa.Integer, nullable=False, server_default=zero),
            sa.UniqueConstraint("scale_id", "label_key", name="uq_size_value_scale_label"))
    _create("brand",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("name_key", sa.String(120), nullable=False, unique=True),
            sa.Column("slug", sa.String(120), nullable=False, unique=True),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=true),
            sa.Column("position", sa.Integer, nullable=False, server_default=zero),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()))
    _create("color",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(60), nullable=False),
            sa.Column("name_key", sa.String(80), nullable=False, unique=True),
            sa.Column("slug", sa.String(80), nullable=False, unique=True),
            sa.Column("hex_code", sa.String(7), nullable=True),
            sa.Column("position", sa.Integer, nullable=False, server_default=zero),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=true),
            sa.CheckConstraint("hex_code IS NULL OR (length(hex_code) = 7 AND hex_code LIKE '#%')",
                               name="ck_color_hex_format"))
    _create("material",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("name_key", sa.String(120), nullable=False, unique=True),
            sa.Column("slug", sa.String(120), nullable=False, unique=True),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=true))

    # ---- category: new nullable columns ----
    added_cat = False
    for col in (
        sa.Column("parent_id", sa.Integer, nullable=True),
        sa.Column("slug", sa.String(120), nullable=True),
        sa.Column("name_key", sa.String(120), nullable=True),
        sa.Column("position", sa.Integer, nullable=False, server_default=zero),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=true),
        sa.Column("size_scale_id", sa.Integer, nullable=True),
        sa.Column("length_scale_id", sa.Integer, nullable=True),
    ):
        if not _has_col("category", col.name):
            op.add_column("category", col)
            added_cat = True
    fks = {f["name"] for f in _insp().get_foreign_keys("category")}
    for name, cols, ref in (("fk_category_parent_id", ["parent_id"], "category"),
                            ("fk_category_size_scale_id", ["size_scale_id"], "size_scale"),
                            ("fk_category_length_scale_id", ["length_scale_id"], "size_scale")):
        if name not in fks and not any(f["constrained_columns"] == cols for f in _insp().get_foreign_keys("category")):
            op.create_foreign_key(name, "category", ref, cols, ["id"], ondelete="RESTRICT")
    if not _has_index("category", "ix_category_parent_id"):
        op.create_index("ix_category_parent_id", "category", ["parent_id"])

    # back-fill name_key / slug for EXISTING categories only where still NULL; duplicates are left NULL (reported)
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, name, parent_id, slug, name_key FROM category ORDER BY id")).fetchall()
    seen_keys = {(r.parent_id or 0, r.name_key) for r in rows if r.name_key}
    seen_slugs = {r.slug for r in rows if r.slug}
    for r in rows:
        key, slug = r.name_key, r.slug
        if key is None and r.name:
            k = _key(r.name)
            if (r.parent_id or 0, k) in seen_keys:
                print(f"WARNING: category id={r.id} {r.name!r} duplicates another category; name_key left NULL (resolve in admin)")
            else:
                key = k
                seen_keys.add((r.parent_id or 0, k))
        if slug is None:
            cand = ROOT_SLUGS.get(_key(r.name or "")) if r.parent_id is None else None
            if cand is None or cand in seen_slugs:
                cand = f"category-{r.id}"
            slug = cand
            seen_slugs.add(slug)
        if (key, slug) != (r.name_key, r.slug):
            bind.execute(sa.text("UPDATE category SET name_key = :k, slug = :s WHERE id = :i"),
                         {"k": key, "s": slug, "i": r.id})
    if not _has_index("category", "uq_category_parent_name_key"):
        op.execute("CREATE UNIQUE INDEX uq_category_parent_name_key ON category (COALESCE(parent_id, 0), name_key)")
    if not _has_index("category", "uq_category_slug"):
        op.create_index("uq_category_slug", "category", ["slug"], unique=True)

    # ---- product: new nullable columns + frozen snapshots ----
    added_snapshot = False
    for col in (sa.Column("brand_id", sa.Integer, nullable=True),
                sa.Column("material_id", sa.Integer, nullable=True),
                sa.Column("legacy_stock", sa.Integer, nullable=True),
                sa.Column("legacy_sizes", sa.Text, nullable=True)):
        if not _has_col("product", col.name):
            op.add_column("product", col)
            added_snapshot = added_snapshot or col.name in ("legacy_stock", "legacy_sizes")
    pfks = _insp().get_foreign_keys("product")
    for name, cols, ref in (("fk_product_brand_id", ["brand_id"], "brand"),
                            ("fk_product_material_id", ["material_id"], "material")):
        if not any(f["constrained_columns"] == cols for f in pfks):
            op.create_foreign_key(name, "product", ref, cols, ["id"], ondelete="RESTRICT")
    for name, col in (("ix_product_brand_id", "brand_id"), ("ix_product_material_id", "material_id")):
        if not _has_index("product", name):
            op.create_index(name, "product", [col])
    if added_snapshot:   # copies only; the original stock/sizes columns are not touched
        op.execute("UPDATE product SET legacy_stock = stock, legacy_sizes = sizes")

    # ---- variants & images ----
    _create("product_variant",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("product_id", sa.Integer, sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
            sa.Column("size_value_id", sa.Integer, sa.ForeignKey("size_value.id", ondelete="RESTRICT")),
            sa.Column("length_value_id", sa.Integer, sa.ForeignKey("size_value.id", ondelete="RESTRICT")),
            sa.Column("color_id", sa.Integer, sa.ForeignKey("color.id", ondelete="RESTRICT")),
            sa.Column("sku", sa.String(100), unique=True),
            sa.Column("stock", sa.Integer, nullable=False, server_default=zero),
            sa.Column("price_override", sa.Numeric(10, 2)),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=true),
            sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("stock >= 0", name="ck_product_variant_stock_nonneg"),
            sa.CheckConstraint("price_override IS NULL OR price_override > 0", name="ck_product_variant_price_positive"))
    if not _has_index("product_variant", "uq_product_variant_combo"):
        op.execute("CREATE UNIQUE INDEX uq_product_variant_combo ON product_variant "
                   "(product_id, COALESCE(size_value_id, 0), COALESCE(length_value_id, 0), COALESCE(color_id, 0))")
    for name, col in (("ix_product_variant_color_id", "color_id"), ("ix_product_variant_size_value_id", "size_value_id")):
        if not _has_index("product_variant", name):
            op.create_index(name, "product_variant", [col])

    _create("product_image",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("product_id", sa.Integer, sa.ForeignKey("product.id", ondelete="CASCADE"), nullable=False),
            sa.Column("url", sa.String(500), nullable=False),
            sa.Column("alt", sa.String(200)),
            sa.Column("position", sa.Integer, nullable=False, server_default=zero),
            sa.Column("is_primary", sa.Boolean, nullable=False, server_default=false),
            sa.Column("color_id", sa.Integer, sa.ForeignKey("color.id", ondelete="SET NULL")),
            sa.UniqueConstraint("product_id", "url", name="uq_product_image_url"))
    if not _has_index("product_image", "uq_product_image_primary"):
        op.execute("CREATE UNIQUE INDEX uq_product_image_primary ON product_image (product_id) WHERE is_primary")


def downgrade():
    """Removes everything this revision added. New catalog data (variants, images, brands...) is lost;
    legacy columns/rows are untouched. Take a backup first."""
    for t in ("product_image", "product_variant"):
        if _has_table(t):
            op.drop_table(t)
    for name in ("ix_product_material_id", "ix_product_brand_id"):
        if _has_index("product", name):
            op.drop_index(name, table_name="product")
    for fk in ("fk_product_material_id", "fk_product_brand_id"):
        if fk in {f["name"] for f in _insp().get_foreign_keys("product")}:
            op.drop_constraint(fk, "product", type_="foreignkey")
    for col in ("legacy_sizes", "legacy_stock", "material_id", "brand_id"):
        if _has_col("product", col):
            op.drop_column("product", col)
    for idx in ("uq_category_slug", "uq_category_parent_name_key", "ix_category_parent_id"):
        if _has_index("category", idx):
            op.drop_index(idx, table_name="category")
    for fk in ("fk_category_length_scale_id", "fk_category_size_scale_id", "fk_category_parent_id"):
        if fk in {f["name"] for f in _insp().get_foreign_keys("category")}:
            op.drop_constraint(fk, "category", type_="foreignkey")
    for col in ("length_scale_id", "size_scale_id", "is_active", "position", "name_key", "slug", "parent_id"):
        if _has_col("category", col):
            op.drop_column("category", col)
    for t in ("material", "color", "brand", "size_value", "size_scale"):
        if _has_table(t):
            op.drop_table(t)
