"""New catalog models. Category/Product stay in app.py (legacy) and only gain nullable columns.

define_models(db) is a factory so this module never imports app.py (no circular import).
attach_key_logic(model) fills name_key/slug automatically so no code path can forget them.
"""
from types import SimpleNamespace

from sqlalchemy import CheckConstraint, Index, event, func, inspect as sa_inspect, select, text
from sqlalchemy.orm import Session, object_session

from .keys import normalize_key, slugify


_PENDING = "_catalog_pending_slugs"


def _unique_slug(connection, table, base, session):
    """Rows of ONE flush are INSERTed together, so slugs handed out inside this flush must be remembered.
    The memo lives on the Session and is dropped right after the flush (see _clear_pending)."""
    pending = session.info.setdefault(_PENDING, {}).setdefault(table.name, set())
    taken = {r[0] for r in connection.execute(select(table.c.slug).where(table.c.slug.like(base + "%")))} | pending
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    pending.add(slug)
    return slug


@event.listens_for(Session, "after_flush_postexec")
def _clear_pending(session, flush_context):
    session.info.pop(_PENDING, None)


@event.listens_for(Session, "after_rollback")
def _clear_pending_rb(session):
    session.info.pop(_PENDING, None)


def attach_key_logic(model):
    """Always derive name_key from name; derive a slug once (never changed on rename -> stable URLs)."""
    table = model.__table__

    @event.listens_for(model, "before_insert")
    def _before_insert(mapper, connection, target):
        if target.name is not None:
            target.name_key = normalize_key(target.name)
        if "slug" in table.c and not target.slug:
            target.slug = _unique_slug(connection, table, slugify(target.name, fallback=table.name), object_session(target))

    @event.listens_for(model, "before_update")
    def _before_update(mapper, connection, target):
        if sa_inspect(target).attrs.name.history.has_changes() and target.name is not None:
            target.name_key = normalize_key(target.name)
        if "slug" in table.c and not target.slug:
            target.slug = _unique_slug(connection, table, slugify(target.name, fallback=table.name), object_session(target))


def attach_category_indexes(Category):
    t = Category.__table__
    Index("uq_category_parent_name_key", func.coalesce(t.c.parent_id, 0), t.c.name_key, unique=True)
    Index("uq_category_slug", t.c.slug, unique=True)
    attach_key_logic(Category)


def define_models(db, Category, Product):
    """Create the new tables' models. Returns a namespace with the classes."""

    class SizeScale(db.Model):
        __tablename__ = "size_scale"
        id = db.Column(db.Integer, primary_key=True)
        code = db.Column(db.String(40), nullable=False, unique=True)
        name = db.Column(db.String(100), nullable=False)
        is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text("true"))
        values = db.relationship("SizeValue", backref="scale", cascade="all, delete-orphan",
                                 passive_deletes=True, order_by="SizeValue.position")

    class SizeValue(db.Model):
        __tablename__ = "size_value"
        id = db.Column(db.Integer, primary_key=True)
        scale_id = db.Column(db.Integer, db.ForeignKey("size_scale.id", ondelete="CASCADE"), nullable=False)
        label = db.Column(db.String(20), nullable=False)
        label_key = db.Column(db.String(20), nullable=False)
        position = db.Column(db.Integer, nullable=False, default=0, server_default=text("0"))
        __table_args__ = (db.UniqueConstraint("scale_id", "label_key", name="uq_size_value_scale_label"),)

    class Brand(db.Model):
        __tablename__ = "brand"
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(100), nullable=False)
        name_key = db.Column(db.String(120), nullable=False, unique=True)
        slug = db.Column(db.String(120), nullable=False, unique=True)
        is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text("true"))
        position = db.Column(db.Integer, nullable=False, default=0, server_default=text("0"))
        created_at = db.Column(db.DateTime, nullable=False, server_default=func.now())
        products = db.relationship(Product, backref="brand_ref", lazy=True, passive_deletes="all",
                                   foreign_keys=lambda: [Product.brand_id])

    class Color(db.Model):
        __tablename__ = "color"
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(60), nullable=False)
        name_key = db.Column(db.String(80), nullable=False, unique=True)
        slug = db.Column(db.String(80), nullable=False, unique=True)
        hex_code = db.Column(db.String(7), nullable=True)
        position = db.Column(db.Integer, nullable=False, default=0, server_default=text("0"))
        is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text("true"))
        __table_args__ = (CheckConstraint(
            "hex_code IS NULL OR (length(hex_code) = 7 AND hex_code LIKE '#%')", name="ck_color_hex_format"),)

    class Material(db.Model):
        __tablename__ = "material"
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(100), nullable=False)
        name_key = db.Column(db.String(120), nullable=False, unique=True)
        slug = db.Column(db.String(120), nullable=False, unique=True)
        is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text("true"))
        products = db.relationship(Product, backref="material_ref", lazy=True, passive_deletes="all",
                                   foreign_keys=lambda: [Product.material_id])

    class ProductVariant(db.Model):
        __tablename__ = "product_variant"
        id = db.Column(db.Integer, primary_key=True)
        product_id = db.Column(db.Integer, db.ForeignKey("product.id", ondelete="CASCADE"), nullable=False)
        size_value_id = db.Column(db.Integer, db.ForeignKey("size_value.id", ondelete="RESTRICT"), nullable=True)
        length_value_id = db.Column(db.Integer, db.ForeignKey("size_value.id", ondelete="RESTRICT"), nullable=True)
        color_id = db.Column(db.Integer, db.ForeignKey("color.id", ondelete="RESTRICT"), nullable=True)
        sku = db.Column(db.String(100), nullable=True, unique=True)
        stock = db.Column(db.Integer, nullable=False, default=0, server_default=text("0"))
        price_override = db.Column(db.Numeric(10, 2), nullable=True)   # NULL -> use Product.price
        is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text("true"))
        created_at = db.Column(db.DateTime, nullable=False, server_default=func.now())
        updated_at = db.Column(db.DateTime, nullable=False, server_default=func.now(), onupdate=func.now())
        product = db.relationship(Product, backref=db.backref("variants", cascade="all, delete-orphan",
                                                              passive_deletes=True))
        size_value = db.relationship(SizeValue, foreign_keys=[size_value_id])
        length_value = db.relationship(SizeValue, foreign_keys=[length_value_id])
        color = db.relationship(Color)
        __table_args__ = (
            CheckConstraint("stock >= 0", name="ck_product_variant_stock_nonneg"),
            CheckConstraint("price_override IS NULL OR price_override > 0", name="ck_product_variant_price_positive"),
            Index("uq_product_variant_combo", "product_id", func.coalesce(size_value_id, 0),
                  func.coalesce(length_value_id, 0), func.coalesce(color_id, 0), unique=True),
            Index("ix_product_variant_color_id", "color_id"),
            Index("ix_product_variant_size_value_id", "size_value_id"),
        )

        @property
        def effective_price(self):
            return self.price_override if self.price_override is not None else self.product.price

    class ProductImage(db.Model):
        __tablename__ = "product_image"
        id = db.Column(db.Integer, primary_key=True)
        product_id = db.Column(db.Integer, db.ForeignKey("product.id", ondelete="CASCADE"), nullable=False)
        url = db.Column(db.String(500), nullable=False)
        alt = db.Column(db.String(200), nullable=True)
        position = db.Column(db.Integer, nullable=False, default=0, server_default=text("0"))
        is_primary = db.Column(db.Boolean, nullable=False, default=False, server_default=text("false"))
        color_id = db.Column(db.Integer, db.ForeignKey("color.id", ondelete="SET NULL"), nullable=True)
        product = db.relationship(Product, backref=db.backref("gallery", cascade="all, delete-orphan",
                                                              passive_deletes=True,
                                                              order_by="ProductImage.position"))
        __table_args__ = (
            db.UniqueConstraint("product_id", "url", name="uq_product_image_url"),
            Index("uq_product_image_primary", "product_id", unique=True,
                  postgresql_where=text("is_primary"), sqlite_where=text("is_primary")),
        )

    for m in (Brand, Color, Material):
        attach_key_logic(m)

    return SimpleNamespace(SizeScale=SizeScale, SizeValue=SizeValue, Brand=Brand, Color=Color,
                           Material=Material, ProductVariant=ProductVariant, ProductImage=ProductImage)
