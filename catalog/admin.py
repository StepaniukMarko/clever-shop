"""Admin JSON API + page for the catalog (/admin/catalog). CSRF-protected (X-CSRFToken header), admin-session only.

Rules enforced here (not only in the UI):
  * nothing used by products / variants / orders can be deleted (409 with usage counts);
  * variants must match the product category's size scales;
  * legacy Product.stock / sizes are never written by this module;
  * picking a brand/material also copies its name into the legacy Product.brand / material strings (still shown
    by the current storefront); legacy image_url / images are NEVER overwritten -- the new gallery is the
    source of truth and the storefront falls back to the legacy fields (phase 2B).
"""
import json
import os
import re
import uuid
from functools import wraps

from flask import Blueprint, jsonify, render_template, request, url_for, redirect, current_app
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from admin_accounts import is_admin

from .keys import normalize_key
from .taxonomy import GENDERS

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES_PER_PRODUCT = 12


class ApiError(Exception):
    def __init__(self, message, status=400, **extra):
        self.message, self.status, self.extra = message, status, extra


def sniff_image(head):
    """Return a safe extension from magic bytes, never from the client-supplied name."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def register_admin(app, db, M):
    bp = Blueprint("catalog_admin", __name__, url_prefix="/admin/catalog")

    # ------------------------------------------------------------------ helpers
    def admin_api(fn):
        @wraps(fn)
        def wrapper(*a, **k):
            if not is_admin():
                return jsonify(error="Unauthorized"), 401
            try:
                return fn(*a, **k)
            except ApiError as e:
                db.session.rollback()
                return jsonify(error=e.message, **e.extra), e.status
            except IntegrityError:
                db.session.rollback()
                return jsonify(error="Конфлікт унікальності (такий запис уже існує)"), 409
        return wrapper

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError("Очікується JSON-об'єкт")
        return data

    def text(data, key, maxlen, required=False, default=None):
        if key not in data:
            if required:
                raise ApiError(f"Поле «{key}» обов'язкове")
            return default
        v = data[key]
        if v is None and not required:
            return None
        if not isinstance(v, str):
            raise ApiError(f"Поле «{key}» має бути текстом")
        v = re.sub(r"\s+", " ", v).strip()
        if required and not v:
            raise ApiError(f"Поле «{key}» не може бути порожнім")
        if len(v) > maxlen:
            raise ApiError(f"Поле «{key}» задовге (макс. {maxlen})")
        return v

    def integer(data, key, lo, hi, required=False, default=None):
        if key not in data:
            if required:
                raise ApiError(f"Поле «{key}» обов'язкове")
            return default
        v = data[key]
        if v is None and not required:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, str)) or (isinstance(v, str) and not re.fullmatch(r"-?\d+", v.strip())):
            raise ApiError(f"Поле «{key}» має бути цілим числом")
        v = int(v)
        if not lo <= v <= hi:
            raise ApiError(f"Поле «{key}» поза межами {lo}..{hi}")
        return v

    def boolean(data, key, default=None):
        if key not in data:
            return default
        if not isinstance(data[key], bool):
            raise ApiError(f"Поле «{key}» має бути true/false")
        return data[key]

    def money(data, key, required=False):
        if key not in data or data[key] in (None, ""):
            if required:
                raise ApiError(f"Поле «{key}» обов'язкове")
            return None
        v = data[key]
        try:
            from decimal import Decimal, InvalidOperation
            d = Decimal(str(v))
        except Exception:
            raise ApiError(f"Поле «{key}» має бути числом")
        if isinstance(v, bool) or not d.is_finite() or d <= 0 or d > 1_000_000 or d.as_tuple().exponent < -2:
            raise ApiError(f"Поле «{key}» має бути додатним числом до 1 000 000 (макс. 2 знаки після коми)")
        return d

    def slug_value(data, current_id, model):
        s = text(data, "slug", 120)
        if s is None:
            return None
        if not SLUG_RE.match(s):
            raise ApiError("slug: лише a-z, 0-9 та дефіс")
        clash = model.query.filter(model.slug == s, model.id != current_id).first()
        if clash:
            raise ApiError("Такий slug уже використовується", 409)
        return s

    def get_or_404(model, pk, label):
        obj = db.session.get(model, pk)
        if obj is None:
            raise ApiError(f"{label} не знайдено", 404)
        return obj

    def conflict_in_use(label, **counts):
        raise ApiError(f"{label} використовується і не може бути видалений", 409, usage=counts)

    def commit():
        db.session.commit()

    # ------------------------------------------------------------------ page
    @bp.route("/")
    def page():
        if not is_admin():
            return redirect(url_for("admin_login_page"))
        return render_template("admin_catalog.html", genders=list(GENDERS))

    # ------------------------------------------------------------------ brands / colors / materials
    def named_crud(path, model, label, extra_fields, usage_fn, serialize_extra):
        def ser(o):
            d = dict(id=o.id, name=o.name, slug=o.slug, is_active=o.is_active, usage=usage_fn(o.id))
            d.update(serialize_extra(o))
            return d

        def apply(o, data, creating):
            if "name" in data or creating:
                name = text(data, "name", 100 if model is not M.Color else 60, required=True)
                key = normalize_key(name)
                clash = model.query.filter(model.name_key == key, model.id != (o.id or 0)).first()
                if clash:
                    raise ApiError(f"{label} «{clash.name}» уже існує", 409)
                o.name = name
            s = slug_value(data, o.id or 0, model)
            if s:
                o.slug = s
            ia = boolean(data, "is_active")
            if ia is not None:
                o.is_active = ia
            extra_fields(o, data)

        @bp.route(f"/api/{path}", methods=["GET"], endpoint=f"{path}_list")
        @admin_api
        def lst():
            return jsonify([ser(o) for o in model.query.order_by(model.name_key).all()])

        @bp.route(f"/api/{path}", methods=["POST"], endpoint=f"{path}_create")
        @admin_api
        def create():
            o = model()
            apply(o, body(), True)
            db.session.add(o)
            commit()
            return jsonify(ser(o)), 201

        @bp.route(f"/api/{path}/<int:pk>", methods=["PUT"], endpoint=f"{path}_update")
        @admin_api
        def update(pk):
            o = get_or_404(model, pk, label)
            apply(o, body(), False)
            commit()
            return jsonify(ser(o))

        @bp.route(f"/api/{path}/<int:pk>", methods=["DELETE"], endpoint=f"{path}_delete")
        @admin_api
        def delete(pk):
            o = get_or_404(model, pk, label)
            u = usage_fn(pk)
            if u:
                conflict_in_use(label, **{"used_by": u})
            db.session.delete(o)
            commit()
            return jsonify(success=True)

    def _no_extra(o, data):
        pass

    def _color_extra(o, data):
        if "hex_code" in data:
            h = data["hex_code"]
            if h in (None, ""):
                o.hex_code = None
            elif isinstance(h, str) and HEX_RE.match(h):
                o.hex_code = h.upper()
            else:
                raise ApiError("hex_code має вигляд #RRGGBB")
        p = integer(data, "position", 0, 100000)
        if p is not None:
            o.position = p

    def _brand_extra(o, data):
        p = integer(data, "position", 0, 100000)
        if p is not None:
            o.position = p

    named_crud("brands", M.Brand, "Бренд", _brand_extra,
               lambda i: M.Product.query.filter_by(brand_id=i).count(), lambda o: {"position": o.position})
    named_crud("colors", M.Color, "Колір", _color_extra,
               lambda i: M.ProductVariant.query.filter_by(color_id=i).count() + M.ProductImage.query.filter_by(color_id=i).count(),
               lambda o: {"hex_code": o.hex_code, "position": o.position})
    named_crud("materials", M.Material, "Матеріал", _no_extra,
               lambda i: M.Product.query.filter_by(material_id=i).count(), lambda o: {})

    # ------------------------------------------------------------------ categories
    def ser_cat(c):
        return dict(id=c.id, name=c.name, slug=c.slug, parent_id=c.parent_id, position=c.position, is_active=c.is_active,
                    size_scale_id=c.size_scale_id, length_scale_id=c.length_scale_id,
                    products=M.Product.query.filter_by(category_id=c.id).count(),
                    children=M.Category.query.filter_by(parent_id=c.id).count())

    def scale_or_none(data, key):
        v = integer(data, key, 1, 2**31 - 1)
        if v is not None and db.session.get(M.SizeScale, v) is None:
            raise ApiError("Розмірну сітку не знайдено", 404)
        return v

    @bp.route("/api/categories", methods=["GET"])
    @admin_api
    def categories_list():
        cats = M.Category.query.order_by(M.Category.parent_id.is_(None).desc(), M.Category.position, M.Category.id).all()
        return jsonify([ser_cat(c) for c in cats])

    def apply_category(c, data, creating):
        if "name" in data or creating:
            name = text(data, "name", 100, required=True)
            pid = data.get("parent_id", c.parent_id) if not creating else data.get("parent_id")
            clash = M.Category.query.filter(M.Category.parent_id.is_(None) if pid is None else M.Category.parent_id == pid,
                                            M.Category.name_key == normalize_key(name), M.Category.id != (c.id or 0)).first()
            if clash:
                raise ApiError(f"Категорія «{clash.name}» уже існує на цьому рівні", 409)
            c.name = name
        if "parent_id" in data:
            pid = integer(data, "parent_id", 1, 2**31 - 1)
            if pid is not None:
                parent = get_or_404(M.Category, pid, "Батьківська категорія")
                if parent.parent_id is not None:
                    raise ApiError("Допускається лише 2 рівні: корінь → підкатегорія", 422)
                if c.id and pid == c.id:
                    raise ApiError("Категорія не може бути власним батьком", 422)
                if c.id and M.Category.query.filter_by(parent_id=c.id).count():
                    raise ApiError("Категорія з підкатегоріями не може стати підкатегорією", 422)
            c.parent_id = pid
        s = slug_value(data, c.id or 0, M.Category)
        if s:
            c.slug = s
        for k, attr in (("position", "position"),):
            v = integer(data, k, 0, 100000)
            if v is not None:
                setattr(c, attr, v)
        ia = boolean(data, "is_active")
        if ia is not None:
            c.is_active = ia
        for key in ("size_scale_id", "length_scale_id"):
            if key in data:
                setattr(c, key, scale_or_none(data, key))

    @bp.route("/api/categories", methods=["POST"])
    @admin_api
    def categories_create():
        c = M.Category()
        apply_category(c, body(), True)
        db.session.add(c)
        commit()
        return jsonify(ser_cat(c)), 201

    @bp.route("/api/categories/<int:pk>", methods=["PUT"])
    @admin_api
    def categories_update(pk):
        c = get_or_404(M.Category, pk, "Категорія")
        apply_category(c, body(), False)
        commit()
        return jsonify(ser_cat(c))

    @bp.route("/api/categories/<int:pk>", methods=["DELETE"])
    @admin_api
    def categories_delete(pk):
        c = get_or_404(M.Category, pk, "Категорія")
        children = M.Category.query.filter_by(parent_id=pk).count()
        products = M.Product.query.filter_by(category_id=pk).count()
        if children or products:
            conflict_in_use("Категорія", children=children, products=products)
        db.session.delete(c)
        commit()
        return jsonify(success=True)

    # ------------------------------------------------------------------ size scales
    def ser_scale(s):
        used_values = {v.id: _value_usage(v.id) for v in s.values}
        return dict(id=s.id, code=s.code, name=s.name, is_active=s.is_active,
                    used_by_categories=M.Category.query.filter(
                        (M.Category.size_scale_id == s.id) | (M.Category.length_scale_id == s.id)).count(),
                    values=[dict(id=v.id, label=v.label, position=v.position, usage=used_values[v.id]) for v in s.values])

    def _value_usage(vid):
        return M.ProductVariant.query.filter((M.ProductVariant.size_value_id == vid) | (M.ProductVariant.length_value_id == vid)).count()

    @bp.route("/api/size-scales", methods=["GET"])
    @admin_api
    def scales_list():
        return jsonify([ser_scale(s) for s in M.SizeScale.query.order_by(M.SizeScale.id).all()])

    @bp.route("/api/size-scales", methods=["POST"])
    @admin_api
    def scales_create():
        d = body()
        code = text(d, "code", 40, required=True).lower()
        if not SLUG_RE.match(code.replace("_", "-")):
            raise ApiError("code: лише a-z, 0-9, дефіс, підкреслення")
        if M.SizeScale.query.filter_by(code=code).first():
            raise ApiError("Сітка з таким code уже існує", 409)
        s = M.SizeScale(code=code, name=text(d, "name", 100, required=True))
        db.session.add(s)
        commit()
        return jsonify(ser_scale(s)), 201

    @bp.route("/api/size-scales/<int:pk>", methods=["PUT"])
    @admin_api
    def scales_update(pk):
        s = get_or_404(M.SizeScale, pk, "Розмірну сітку")
        d = body()
        if "name" in d:
            s.name = text(d, "name", 100, required=True)
        ia = boolean(d, "is_active")
        if ia is not None:
            s.is_active = ia
        commit()
        return jsonify(ser_scale(s))

    @bp.route("/api/size-scales/<int:pk>", methods=["DELETE"])
    @admin_api
    def scales_delete(pk):
        s = get_or_404(M.SizeScale, pk, "Розмірну сітку")
        cats = M.Category.query.filter((M.Category.size_scale_id == pk) | (M.Category.length_scale_id == pk)).count()
        variants = sum(_value_usage(v.id) for v in s.values)
        if cats or variants:
            conflict_in_use("Розмірна сітка", categories=cats, variants=variants)
        db.session.delete(s)
        commit()
        return jsonify(success=True)

    @bp.route("/api/size-scales/<int:pk>/values", methods=["POST"])
    @admin_api
    def values_create(pk):
        s = get_or_404(M.SizeScale, pk, "Розмірну сітку")
        label = text(body(), "label", 20, required=True)
        key = normalize_key(label)
        if M.SizeValue.query.filter_by(scale_id=pk, label_key=key).first():
            raise ApiError("Такий розмір уже є в цій сітці", 409)
        pos = (db.session.query(func.max(M.SizeValue.position)).filter_by(scale_id=pk).scalar() or 0) + 1
        v = M.SizeValue(scale_id=pk, label=label, label_key=key, position=pos)
        db.session.add(v)
        commit()
        return jsonify(ser_scale(s)), 201

    @bp.route("/api/size-values/<int:pk>", methods=["PUT"])
    @admin_api
    def values_update(pk):
        v = get_or_404(M.SizeValue, pk, "Розмір")
        d = body()
        if "label" in d:
            label = text(d, "label", 20, required=True)
            key = normalize_key(label)
            if M.SizeValue.query.filter(M.SizeValue.scale_id == v.scale_id, M.SizeValue.label_key == key, M.SizeValue.id != pk).first():
                raise ApiError("Такий розмір уже є в цій сітці", 409)
            v.label, v.label_key = label, key
        p = integer(d, "position", 0, 100000)
        if p is not None:
            v.position = p
        commit()
        return jsonify(ser_scale(v.scale))

    @bp.route("/api/size-values/<int:pk>", methods=["DELETE"])
    @admin_api
    def values_delete(pk):
        v = get_or_404(M.SizeValue, pk, "Розмір")
        u = _value_usage(pk)
        if u:
            conflict_in_use("Розмір", variants=u)
        scale = v.scale
        db.session.delete(v)
        commit()
        return jsonify(ser_scale(scale))

    # ------------------------------------------------------------------ products
    def ser_variant(v):
        base = float(v.product.price)
        return dict(id=v.id, product_id=v.product_id, size_value_id=v.size_value_id,
                    size=v.size_value.label if v.size_value else None,
                    length_value_id=v.length_value_id, length=v.length_value.label if v.length_value else None,
                    color_id=v.color_id, color=v.color.name if v.color else None, sku=v.sku, stock=v.stock,
                    price_override=float(v.price_override) if v.price_override is not None else None,
                    effective_price=float(v.effective_price) if v.price_override is not None else base, is_active=v.is_active)

    def ser_image(i):
        return dict(id=i.id, url=i.url, alt=i.alt, position=i.position, is_primary=i.is_primary, color_id=i.color_id)

    def ser_product(p, full=False):
        d = dict(id=p.id, name=p.name, price=p.price, category_id=p.category_id,
                 category=p.category.name if p.category else None, brand_id=p.brand_id,
                 brand=p.brand_ref.name if p.brand_ref else None, legacy_brand=p.brand, material_id=p.material_id,
                 gender=p.gender, sku=p.sku, slug=p.slug, variants_count=len(p.variants),
                 stock_total=sum(v.stock for v in p.variants), images_count=len(p.gallery),
                 legacy_stock=p.legacy_stock, legacy_sizes=p.legacy_sizes)
        if full:
            d.update(description=p.description or "",
                     variants=[ser_variant(v) for v in sorted(p.variants, key=lambda v: v.id)],
                     images=[ser_image(i) for i in p.gallery])
        return d

    @bp.route("/api/products", methods=["GET"])
    @admin_api
    def products_list():
        q = M.Product.query
        s = (request.args.get("q") or "").strip()
        if s:
            q = q.filter(M.Product.name.ilike("%" + s.replace("%", r"\%").replace("_", r"\_") + "%"))
        for arg, col in (("category_id", M.Product.category_id), ("brand_id", M.Product.brand_id)):
            if request.args.get(arg, "").isdigit():
                q = q.filter(col == int(request.args[arg]))
        page = max(1, int(request.args.get("page", 1)) if request.args.get("page", "1").isdigit() else 1)
        per = min(100, int(request.args.get("per_page", 25)) if request.args.get("per_page", "25").isdigit() else 25)
        total = q.count()
        items = q.order_by(M.Product.id.desc()).offset((page - 1) * per).limit(per).all()
        return jsonify(items=[ser_product(p) for p in items], total=total, page=page, per_page=per)

    @bp.route("/api/products/<int:pk>", methods=["GET"])
    @admin_api
    def products_get(pk):
        return jsonify(ser_product(get_or_404(M.Product, pk, "Товар"), full=True))

    def apply_product(p, d, creating):
        if "name" in d or creating:
            p.name = text(d, "name", 200, required=True)
        if "price" in d or creating:
            p.price = float(money(d, "price", required=True))
        if "category_id" in d or creating:
            cid = integer(d, "category_id", 1, 2**31 - 1, required=True)
            get_or_404(M.Category, cid, "Категорія")
            p.category_id = cid
        if "brand_id" in d:
            bid = integer(d, "brand_id", 1, 2**31 - 1)
            if bid is None:
                p.brand_id = None
            else:
                b = get_or_404(M.Brand, bid, "Бренд")
                p.brand_id, p.brand = b.id, b.name          # keep legacy display string in sync
        if "material_id" in d:
            mid = integer(d, "material_id", 1, 2**31 - 1)
            if mid is None:
                p.material_id = None
            else:
                m = get_or_404(M.Material, mid, "Матеріал")
                p.material_id, p.material = m.id, m.name
        if "gender" in d:
            g = text(d, "gender", 20, default="")
            if g and g not in GENDERS:
                raise ApiError("gender: " + ", ".join(GENDERS))
            p.gender = g or "унісекс"
        if "description" in d:
            p.description = text({"description": d["description"]}, "description", 20000, default="") if d["description"] else ""
        if "sku" in d:
            p.sku = text(d, "sku", 100) or None

    @bp.route("/api/products", methods=["POST"])
    @admin_api
    def products_create():
        p = M.Product(stock=0, sizes="")   # legacy columns: no invented stock or sizes
        apply_product(p, body(), True)
        db.session.add(p)
        db.session.flush()
        p.slug = f"{p.generate_slug()}-{p.id}"
        commit()
        return jsonify(ser_product(p, full=True)), 201

    @bp.route("/api/products/<int:pk>", methods=["PUT"])
    @admin_api
    def products_update(pk):
        p = get_or_404(M.Product, pk, "Товар")
        d = body()
        apply_product(p, d, False)
        db.session.flush()
        db.session.refresh(p)
        if p.variants:
            _assert_variants_match_category(p)
        commit()
        return jsonify(ser_product(p, full=True))

    def _assert_variants_match_category(p):
        cat = p.category
        for v in p.variants:
            if v.size_value_id and v.size_value.scale_id != cat.size_scale_id:
                raise ApiError("Категорію не можна змінити: розміри наявних варіантів не належать до сітки нової категорії", 409)
            if v.length_value_id and v.length_value.scale_id != cat.length_scale_id:
                raise ApiError("Категорію не можна змінити: довжини наявних варіантів не належать до сітки нової категорії", 409)

    # ------------------------------------------------------------------ variants
    def _variant_in_orders(vid):
        rows = M.Order.query.filter(M.Order.items.like("%variant_id%")).with_entities(M.Order.items).all()
        for (raw,) in rows:
            try:
                for it in json.loads(raw or "[]"):
                    if isinstance(it, dict) and it.get("variant_id") == vid:
                        return True
            except (ValueError, TypeError):
                continue
        return False

    def apply_variant(v, p, d, creating):
        cat = p.category
        if "size_value_id" in d or creating:
            sid = integer(d, "size_value_id", 1, 2**31 - 1)
            if sid is not None:
                sv = get_or_404(M.SizeValue, sid, "Розмір")
                if sv.scale_id != cat.size_scale_id:
                    raise ApiError("Розмір не належить до розмірної сітки категорії товару", 422)
            elif cat.size_scale_id:
                raise ApiError("Для цієї категорії розмір обов'язковий", 422)
            v.size_value_id = sid
        if "length_value_id" in d or creating:
            lid = integer(d, "length_value_id", 1, 2**31 - 1)
            if lid is not None:
                lv = get_or_404(M.SizeValue, lid, "Довжина")
                if lv.scale_id != cat.length_scale_id:
                    raise ApiError("Довжина не належить до сітки довжин категорії товару", 422)
            elif cat.length_scale_id:
                raise ApiError("Для цієї категорії довжина обов'язкова", 422)
            v.length_value_id = lid
        if "color_id" in d:
            cid = integer(d, "color_id", 1, 2**31 - 1)
            if cid is not None:
                get_or_404(M.Color, cid, "Колір")
            v.color_id = cid
        if "stock" in d:
            new = integer(d, "stock", 0, 1_000_000, required=True)
            if "stock_was" in d and not creating:       # the number the administrator saw when typing
                current = M.ProductVariant.query.filter_by(id=v.id).populate_existing().with_for_update().one().stock
                if current != integer(d, "stock_was", 0, 1_000_000, required=True):
                    raise ApiError("Залишок щойно змінився через замовлення: зараз %d. Оновіть сторінку й перевірте кількість." % current, 409)
            v.stock = new
        if "price_override" in d:
            pr = money(d, "price_override")
            v.price_override = pr                      # None -> fall back to Product.price
        if "sku" in d:
            v.sku = text(d, "sku", 100) or None
        ia = boolean(d, "is_active")
        if ia is not None:
            v.is_active = ia

    def _dup_check(v):
        q = M.ProductVariant.query.filter(
            M.ProductVariant.product_id == v.product_id,
            M.ProductVariant.size_value_id.is_(None) if v.size_value_id is None else M.ProductVariant.size_value_id == v.size_value_id,
            M.ProductVariant.length_value_id.is_(None) if v.length_value_id is None else M.ProductVariant.length_value_id == v.length_value_id,
            M.ProductVariant.color_id.is_(None) if v.color_id is None else M.ProductVariant.color_id == v.color_id,
            M.ProductVariant.id != (v.id or 0))
        if q.first():
            raise ApiError("Такий варіант (розмір/довжина/колір) уже існує", 409)

    @bp.route("/api/products/<int:pk>/variants", methods=["POST"])
    @admin_api
    def variants_create(pk):
        p = get_or_404(M.Product, pk, "Товар")
        d = body()
        v = M.ProductVariant(product_id=pk, stock=0)
        apply_variant(v, p, d, True)
        _dup_check(v)
        db.session.add(v)
        commit()
        return jsonify(ser_variant(v)), 201

    @bp.route("/api/products/<int:pk>/variants/generate", methods=["POST"])
    @admin_api
    def variants_generate(pk):
        """sizes x colors (x lengths) -> missing variants with stock 0; existing ones are left untouched."""
        p = get_or_404(M.Product, pk, "Товар")
        d = body()
        for key in ("size_value_ids", "length_value_ids", "color_ids"):
            if key in d and not isinstance(d[key], list):
                raise ApiError(f"«{key}» має бути списком")
        sizes = d.get("size_value_ids") or [None]
        lengths = d.get("length_value_ids") or [None]
        colors = d.get("color_ids") or [None]
        if len(sizes) * len(lengths) * len(colors) > 200:
            raise ApiError("Забагато комбінацій (макс. 200 за раз)")
        created = skipped = 0
        for s in sizes:
            for l in lengths:
                for c in colors:
                    v = M.ProductVariant(product_id=pk, stock=0)
                    apply_variant(v, p, {"size_value_id": s, "length_value_id": l, "color_id": c}, True)
                    if M.ProductVariant.query.filter(
                            M.ProductVariant.product_id == pk,
                            M.ProductVariant.size_value_id.is_(None) if v.size_value_id is None else M.ProductVariant.size_value_id == v.size_value_id,
                            M.ProductVariant.length_value_id.is_(None) if v.length_value_id is None else M.ProductVariant.length_value_id == v.length_value_id,
                            M.ProductVariant.color_id.is_(None) if v.color_id is None else M.ProductVariant.color_id == v.color_id).first():
                        skipped += 1
                        continue
                    db.session.add(v)
                    db.session.flush()
                    created += 1
        commit()
        return jsonify(created=created, skipped=skipped, variants=[ser_variant(v) for v in p.variants]), 201

    @bp.route("/api/variants/<int:vid>", methods=["PUT"])
    @admin_api
    def variants_update(vid):
        v = get_or_404(M.ProductVariant, vid, "Варіант")
        apply_variant(v, v.product, body(), False)
        _dup_check(v)
        commit()
        return jsonify(ser_variant(v))

    @bp.route("/api/variants/<int:vid>", methods=["DELETE"])
    @admin_api
    def variants_delete(vid):
        v = get_or_404(M.ProductVariant, vid, "Варіант")
        if _variant_in_orders(vid):
            raise ApiError("Варіант є в замовленнях: видалення заборонене, вимкніть його (is_active=false)", 409,
                           usage={"orders": True})
        db.session.delete(v)
        commit()
        return jsonify(success=True)

    # ------------------------------------------------------------------ images
    def _normalize_positions(p, ordered):
        for n, img in enumerate(ordered):
            img.position = n

    @bp.route("/api/products/<int:pk>/images", methods=["POST"])
    @admin_api
    def images_upload(pk):
        p = get_or_404(M.Product, pk, "Товар")
        files = [f for f in request.files.getlist("images") if f and f.filename]
        if not files:
            raise ApiError("Немає файлів (поле «images»)")
        if len(p.gallery) + len(files) > MAX_IMAGES_PER_PRODUCT:
            raise ApiError(f"Макс. {MAX_IMAGES_PER_PRODUCT} фото на товар")
        saved = []
        for f in files:
            data = f.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ApiError("Файл більший за 8 МБ", 413)
            ext = sniff_image(data[:16])
            if not ext:
                raise ApiError("Дозволені лише JPEG, PNG, WebP, GIF")
            saved.append((uuid.uuid4().hex + "." + ext, data))
        folder = current_app.config["UPLOAD_FOLDER"]
        written = []
        try:
            for name, data in saved:
                with open(os.path.join(folder, name), "wb") as fh:
                    fh.write(data)
                written.append(name)
                pos = len(p.gallery)
                img = M.ProductImage(product_id=pk, url=url_for("static", filename="uploads/" + name), position=pos,
                                     is_primary=(pos == 0))
                db.session.add(img)
                db.session.flush()
                db.session.refresh(p)
            commit()
        except Exception:
            db.session.rollback()
            for name in written:
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass
            raise
        return jsonify([ser_image(i) for i in p.gallery]), 201

    @bp.route("/api/products/<int:pk>/images/order", methods=["PUT"])
    @admin_api
    def images_reorder(pk):
        p = get_or_404(M.Product, pk, "Товар")
        ids = body().get("ids")
        if not isinstance(ids, list) or sorted(ids) != sorted(i.id for i in p.gallery):
            raise ApiError("ids має містити всі фото товару рівно по одному разу", 422)
        by_id = {i.id: i for i in p.gallery}
        _normalize_positions(p, [by_id[i] for i in ids])
        commit()
        return jsonify([ser_image(i) for i in sorted(p.gallery, key=lambda i: i.position)])

    @bp.route("/api/images/<int:iid>", methods=["PUT"])
    @admin_api
    def images_update(iid):
        img = get_or_404(M.ProductImage, iid, "Фото")
        d = body()
        if "alt" in d:
            img.alt = text(d, "alt", 200)
        if "color_id" in d:
            cid = integer(d, "color_id", 1, 2**31 - 1)
            if cid is not None:
                get_or_404(M.Color, cid, "Колір")
            img.color_id = cid
        if d.get("is_primary") is True and not img.is_primary:
            for other in img.product.gallery:
                if other.is_primary:
                    other.is_primary = False
            db.session.flush()                 # partial unique index: drop the old primary first
            img.is_primary = True
            ordered = [img] + [i for i in sorted(img.product.gallery, key=lambda i: i.position) if i.id != img.id]
            _normalize_positions(img.product, ordered)
        elif d.get("is_primary") is False and img.is_primary:
            raise ApiError("Оберіть інше фото головним", 422)
        commit()
        return jsonify(ser_image(img))

    @bp.route("/api/images/<int:iid>", methods=["DELETE"])
    @admin_api
    def images_delete(iid):
        img = get_or_404(M.ProductImage, iid, "Фото")
        p = img.product
        was_primary = img.is_primary
        db.session.delete(img)
        db.session.flush()
        db.session.refresh(p)
        rest = sorted(p.gallery, key=lambda i: i.position)
        _normalize_positions(p, rest)
        if was_primary and rest:
            rest[0].is_primary = True
        commit()
        return jsonify(success=True)

    app.register_blueprint(bp)
    return bp
