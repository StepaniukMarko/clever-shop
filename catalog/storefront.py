"""Storefront logic: variant-aware availability, server-side catalog filters, order reservation.

Legacy rule (products WITHOUT any variant row): available iff Product.stock > 0, sizes come from the legacy `sizes` string.
Their only known quantity is the TOTAL `Product.stock`, so an order takes its units from that total (across all sizes): the total
is never oversold, but a single size can be, because the legacy data does not say how many units each size has.
Managed rule (product has >=1 variant): only active variants with stock > 0 are available; legacy fields are ignored.
"""
import json
import re
from decimal import Decimal

from sqlalchemy import and_, exists, func, or_, select, update

from .keys import normalize_key, slugify

PER_PAGE = 24
LOW_STOCK = 5
MAX_LINE_QTY = 10
GENDER_FILTERS = {"men": ("чоловічий", "унісекс"), "women": ("жіночий", "унісекс"),
                  "unisex": ("унісекс",), "чоловічий": ("чоловічий",), "жіночий": ("жіночий",), "унісекс": ("унісекс",)}


class StockError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _money(v):
    return float(v) if v is not None else None


# ---------------------------------------------------------------- per-product view helpers
def active_variants(product):
    return [v for v in product.variants if v.is_active]


def is_managed(product):
    return bool(product.variants)


def variant_label(v):
    size = v.size_value.label if v.size_value else ""
    if v.length_value:
        size = f"{size}/{v.length_value.label}" if size else v.length_value.label
    return size


def variants_payload(product):
    """Public JSON for the product page. Never exposes more than the shopper needs."""
    out = []
    for v in sorted(active_variants(product), key=lambda v: ((v.size_value.position if v.size_value else 0),
                                                              (v.length_value.position if v.length_value else 0), v.id)):
        out.append({"id": v.id, "size": v.size_value.label if v.size_value else "",
                    "length": v.length_value.label if v.length_value else "",
                    "label": variant_label(v),
                    "color": v.color.name if v.color else "", "color_id": v.color_id,
                    "hex": (v.color.hex_code if v.color else None),
                    "stock": v.stock, "in_stock": v.stock > 0, "price": float(v.effective_price if v.price_override is not None else product.price),
                    "sku": v.sku or ""})
    return out


def availability(product):
    """-> dict(state, managed, price, price_from, label). state in in_stock|low|out."""
    if is_managed(product):
        avs = [v for v in active_variants(product) if v.stock > 0]
        prices = [float(v.price_override) if v.price_override is not None else float(product.price) for v in (avs or active_variants(product))]
        price = min(prices) if prices else float(product.price)
        total = sum(v.stock for v in avs)
        state = "out" if not avs else ("low" if total <= LOW_STOCK else "in_stock")
        return {"managed": True, "state": state, "price": price, "price_from": len(set(prices)) > 1, "total": total}
    stock = product.stock or 0
    state = "out" if stock <= 0 else ("low" if stock <= LOW_STOCK else "in_stock")
    return {"managed": False, "state": state, "price": float(product.price), "price_from": False, "total": stock}


# ---------------------------------------------------------------- catalog query
def _csv(args, key):
    vals = []
    for raw in args.getlist(key) if hasattr(args, "getlist") else [args.get(key)]:
        for part in str(raw or "").split(","):
            part = part.strip()
            if part:
                vals.append(part)
    return vals[:30]


def _num(v):
    try:
        d = Decimal(str(v).replace(",", ".").strip())
        return d if d.is_finite() and d >= 0 else None
    except Exception:
        return None


def parse_filters(args):
    return {
        "q": " ".join((args.get("q") or "").split())[:80],
        "category": (args.get("category") or "").strip(),
        "brand": _csv(args, "brand"), "size": [s.upper() for s in _csv(args, "size")], "color": _csv(args, "color"),
        "material": _csv(args, "material"),
        "gender": (args.get("gender") or "").strip(),
        "availability": "in_stock" if (args.get("availability") or "") == "in_stock" else "",
        "price_min": _num(args.get("price_min")), "price_max": _num(args.get("price_max")),
        "sort": args.get("sort") if args.get("sort") in ("newest", "price_asc", "price_desc") else "newest",
        "page": max(1, int(args.get("page"))) if str(args.get("page") or "").isdigit() else 1,
    }


def _category_ids(M, slug):
    cat = M.Category.query.filter_by(slug=slug).first()
    if cat is None:
        return None
    ids = [cat.id] + [c.id for c in M.Category.query.filter_by(parent_id=cat.id).all()]
    return cat, ids


def _legacy_size_match(M, labels):
    """sizes like 'XS,S:0,M:1': token equals label, or label:1 (in stock)."""
    norm = func.concat(",", func.replace(func.upper(M.Product.sizes), " ", ""), ",")
    conds = []
    for lab in labels:
        conds += [norm.like(f"%,{lab.upper()},%"), norm.like(f"%,{lab.upper()}:1,%")]
    return or_(*conds)


def _brand_names(M, slugs):
    """slug -> (brand ids, lower-cased legacy names). Legacy slugs come from distinct Product.brand strings."""
    ids, names = set(), set()
    slugs = list(dict.fromkeys(x for s in slugs for x in (s, slugify(s))))      # old links carry the brand NAME
    for b in M.Brand.query.filter(M.Brand.slug.in_(slugs)).all():
        ids.add(b.id)
        names.add(b.name.lower())
    legacy = {slugify(r[0]): r[0] for r in M.db.session.query(M.Product.brand).distinct() if r[0]}
    for s in slugs:
        if s in legacy:
            names.add(legacy[s].lower())
    return ids, names


def apply_filters(M, q, f):
    P, V = M.Product, M.ProductVariant
    info = {"category": None}
    for word in f["q"].split()[:6]:                 # every word must match somewhere (name, brand, article, type)
        like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        q = q.filter(or_(*(c.ilike(like, escape="\\") for c in (P.name, P.brand, P.sku, P.type)),
                         P.brand_id.in_(select(M.Brand.id).where(M.Brand.name.ilike(like, escape="\\")))))
    if f["category"]:
        found = _category_ids(M, f["category"])
        if found is None:
            return q.filter(False), info
        info["category"] = found[0]
        q = q.filter(P.category_id.in_(found[1]))
    if f["gender"] in GENDER_FILTERS:
        q = q.filter(P.gender.in_(GENDER_FILTERS[f["gender"]]))
    if f["brand"]:
        ids, names = _brand_names(M, f["brand"])
        q = q.filter(or_(P.brand_id.in_(list(ids) or [-1]), and_(P.brand_id.is_(None), func.lower(P.brand).in_(list(names) or ["__no_match__"]))))
    if f["material"]:
        mats = M.Material.query.filter(M.Material.slug.in_(f["material"])).all()
        q = q.filter(or_(P.material_id.in_([m.id for m in mats] or [-1]),
                         and_(P.material_id.is_(None), func.lower(P.material).in_([m.name.lower() for m in mats] or ["__no_match__"]))))
    # size / color / availability: one EXISTS so that size AND color must be satisfied by the SAME variant
    need_variant = bool(f["size"] or f["color"])
    if need_variant:
        vc = [V.product_id == P.id, V.is_active.is_(True), V.stock > 0]
        if f["size"]:
            sizes = select(M.SizeValue.id).where(func.upper(M.SizeValue.label).in_(f["size"]))
            vc.append(V.size_value_id.in_(sizes))
        if f["color"]:
            cols = select(M.Color.id).where(M.Color.slug.in_(f["color"]))
            vc.append(V.color_id.in_(cols))
        managed_match = exists().where(*vc)
        has_variants = exists().where(V.product_id == P.id)
        legacy = [~has_variants]
        if f["size"]:
            legacy.append(_legacy_size_match(M, f["size"]))
        if f["color"]:
            names = [c.name.lower() for c in M.Color.query.filter(M.Color.slug.in_(f["color"])).all()]
            legacy.append(func.lower(P.color).in_(names or ["__no_match__"]))
        legacy.append(P.stock > 0)
        q = q.filter(or_(managed_match, and_(*legacy)))
    if f["availability"]:
        has_variants = exists().where(V.product_id == P.id)
        q = q.filter(or_(exists().where(V.product_id == P.id, V.is_active.is_(True), V.stock > 0),
                         and_(~has_variants, P.stock > 0)))
    pe = price_expr(M)
    if f["price_min"] is not None:
        q = q.filter(pe >= float(f["price_min"]))
    if f["price_max"] is not None:
        q = q.filter(pe <= float(f["price_max"]))
    return q, info


def price_expr(M):
    P, V = M.Product, M.ProductVariant
    vmin = select(func.min(func.coalesce(V.price_override, P.price))).where(V.product_id == P.id, V.is_active.is_(True)).scalar_subquery()
    return func.coalesce(vmin, P.price)


def query_catalog(M, args, per_page=PER_PAGE):
    f = parse_filters(args)
    q, info = apply_filters(M, M.Product.query, f)
    total = q.order_by(None).count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(f["page"], pages)
    pe = price_expr(M)
    order = {"price_asc": [pe.asc(), M.Product.id.desc()], "price_desc": [pe.desc(), M.Product.id.desc()]}.get(
        f["sort"], [M.Product.created_at.desc(), M.Product.id.desc()])
    products = q.order_by(*order).offset((page - 1) * per_page).limit(per_page).all()
    return {"products": products, "total": total, "page": page, "pages": pages, "per_page": per_page, "filters": f,
            "category": info["category"]}


def facets(M):
    """Options for the filter UI (only values that exist)."""
    P, V = M.Product, M.ProductVariant
    brands = {}
    for b in M.Brand.query.filter_by(is_active=True).order_by(M.Brand.name_key).all():
        if M.Product.query.filter_by(brand_id=b.id).first():
            brands[normalize_key(b.name)] = {"slug": b.slug, "name": b.name}
    for (name,) in M.db.session.query(P.brand).filter(P.brand_id.is_(None)).distinct():
        if name and normalize_key(name) not in brands:
            brands[normalize_key(name)] = {"slug": slugify(name), "name": name}
    sizes = []
    rows = (M.db.session.query(M.SizeValue.label, func.min(M.SizeValue.position), M.SizeScale.code)
            .join(V, V.size_value_id == M.SizeValue.id).join(M.SizeScale, M.SizeScale.id == M.SizeValue.scale_id)
            .filter(V.is_active.is_(True), V.stock > 0).group_by(M.SizeValue.label, M.SizeScale.code).all())
    order = {"apparel": 0, "footwear_eu": 1, "jeans_waist": 2}
    seen = set()
    for label, pos, code in sorted(rows, key=lambda r: (order.get(r[2], 9), r[1])):
        if label not in seen:
            seen.add(label)
            sizes.append(label)
    for (s,) in M.db.session.query(P.sizes).filter(P.stock > 0, ~exists().where(V.product_id == P.id)):
        for tok in (s or "").split(","):
            t = tok.split(":")[0].strip().upper()
            if t and t not in seen and (":" not in tok or tok.split(":")[1].strip() == "1"):
                seen.add(t)
                sizes.append(t)
    colors = [{"slug": c.slug, "name": c.name, "hex": c.hex_code} for c in M.Color.query.filter_by(is_active=True).order_by(M.Color.position, M.Color.name_key).all()
              if M.ProductVariant.query.filter_by(color_id=c.id, is_active=True).filter(V.stock > 0).first()]
    materials = [{"slug": m.slug, "name": m.name} for m in M.Material.query.filter_by(is_active=True).order_by(M.Material.name_key).all()
                 if M.Product.query.filter_by(material_id=m.id).first()]
    cats = M.Category.query.filter_by(is_active=True).order_by(M.Category.position, M.Category.id).all()
    tree = [{"slug": r.slug, "name": r.name, "children": [{"slug": c.slug, "name": c.name} for c in cats if c.parent_id == r.id]}
            for r in cats if r.parent_id is None and r.slug]
    return {"brands": sorted(brands.values(), key=lambda b: b["name"].lower()), "sizes": sizes, "colors": colors,
            "materials": materials, "categories": tree}


# ---------------------------------------------------------------- order lines & stock reservation
def build_lines(M, raw_items):
    """Lines come ONLY from the database. Client price/name/total/stock are ignored.
    Returns (lines, error). Variant lines are merged per variant; legacy lines per (product, size)."""
    if not isinstance(raw_items, list) or not raw_items:
        return None, "Кошик порожній"
    merged = {}
    for it in raw_items:
        if not isinstance(it, dict):
            return None, "Некоректна позиція кошика"
        pid, qty, vid = it.get("id"), it.get("quantity"), it.get("variant_id")
        if any(isinstance(x, bool) for x in (pid, qty, vid)):
            return None, "Некоректна позиція кошика"
        try:
            pid = int(pid) if isinstance(pid, (int, str)) else None
            qty = qty if isinstance(qty, int) else (int(qty) if isinstance(qty, str) and qty.strip().isdigit() else None)
            vid = None if vid in (None, "") else (int(vid) if isinstance(vid, (int, str)) else "bad")
        except (TypeError, ValueError):
            pid = qty = None
        if pid is None or qty is None or vid == "bad":
            return None, "Некоректна позиція кошика"
        key = (pid, vid, str(it.get("size") or "").strip()[:20] if vid is None else "")
        merged[key] = merged.get(key, 0) + qty
    if any(q < 1 or q > MAX_LINE_QTY for q in merged.values()):
        return None, "Некоректна кількість (1–%d)" % MAX_LINE_QTY
    products = {p.id: p for p in M.Product.query.filter(M.Product.id.in_({k[0] for k in merged})).all()}
    variants = {v.id: v for v in M.ProductVariant.query.filter(M.ProductVariant.id.in_({k[1] for k in merged if k[1]})).all()} if any(k[1] for k in merged) else {}
    lines = []
    for (pid, vid, size), qty in merged.items():
        product = products.get(pid)
        if product is None:
            return None, "Товар не знайдено"
        if is_managed(product):
            if vid is None:
                return None, "Оберіть розмір і колір для «%s»" % product.name
            v = variants.get(vid)
            if v is None or v.product_id != product.id:          # variant of another product = tampering
                return None, "Варіант недоступний для «%s»" % product.name
            if not v.is_active or v.stock <= 0:
                return None, "Немає в наявності: «%s» %s" % (product.name, variant_label(v))
            if qty > v.stock:
                return None, "Недостатньо на складі: «%s» %s (доступно %d)" % (product.name, variant_label(v), v.stock)
            price = float(v.price_override) if v.price_override is not None else float(product.price)
            lines.append({"id": product.id, "variant_id": v.id, "name": product.name, "brand": product.brand_ref.name if product.brand_ref else (product.brand or ""),
                          "sku": v.sku or product.sku or "", "price": price, "quantity": qty, "size": variant_label(v),
                          "color": v.color.name if v.color else ""})
        else:
            if vid is not None:
                return None, "Варіант недоступний для «%s»" % product.name
            have = product.stock or 0
            if have <= 0:
                return None, "Немає в наявності: «%s»" % product.name
            sizes = product.get_sizes_with_stock()
            if sizes:
                if size not in {s for s, in_stock in sizes if in_stock}:
                    return None, "Розмір недоступний для «%s»" % product.name
            else:
                size = ""
            if sum(q for (p_, v_, _), q in merged.items() if p_ == pid and v_ is None) > have:      # all sizes share one total
                return None, "Недостатньо на складі: «%s» (доступно %d)" % (product.name, have)
            # stock_from marks that these units were taken from Product.stock. Orders made before this rule have no mark and
            # never took anything, so cancelling them must not add stock.
            lines.append({"id": product.id, "name": product.name, "brand": product.brand or "", "sku": product.sku or "",
                          "price": float(product.price), "quantity": qty, "size": size, "stock_from": "product"})
    return lines, None


def reserve_stock(db, M, lines):
    """Atomic decrement inside the caller's transaction. `stock >= qty` is part of the UPDATE, so concurrent
    buyers serialise on the row lock and the loser gets rowcount 0. Raises StockError (caller rolls back).
    Lock order is always variants by id, then products by id (the same in take_back): no deadlocks."""
    need, need_p = line_quantities(lines)
    if any(n < 1 for n in (*need.values(), *need_p.values())):
        raise StockError("Некоректна кількість")
    V, P = M.ProductVariant, M.Product
    for vid in sorted(need):                                        # fixed order -> no deadlocks
        res = db.session.execute(update(V).where(V.id == vid, V.is_active.is_(True), V.stock >= need[vid])
                                 .values(stock=V.stock - need[vid]))
        if res.rowcount != 1:
            raise StockError("Товар щойно розпродано або кількість змінилась. Оновіть кошик.")
    for pid in sorted(need_p):
        # "no variants" is checked again here: if the product got variants meanwhile, its old total no longer counts
        res = db.session.execute(update(P).where(P.id == pid, P.stock >= need_p[pid], ~exists().where(V.product_id == P.id))
                                 .values(stock=P.stock - need_p[pid]).execution_options(synchronize_session=False))
        if res.rowcount != 1:
            raise StockError("Товар щойно розпродано або кількість змінилась. Оновіть кошик.")


def take_back(db, M, qty):
    """Return units taken by reserve_stock. The caller guarantees "once" (atomic flag on the order)."""
    need, need_p = qty
    V, P = M.ProductVariant, M.Product
    for vid in sorted(need):
        db.session.execute(update(V).where(V.id == vid).values(stock=V.stock + need[vid]))
    for pid in sorted(need_p):
        db.session.execute(update(P).where(P.id == pid).values(stock=func.coalesce(P.stock, 0) + need_p[pid])
                           .execution_options(synchronize_session=False))


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def line_quantities(lines):
    """-> ({variant id: units}, {product id: units taken from Product.stock}). Lines that took no stock are skipped."""
    by_variant, by_product = {}, {}
    for it in lines if isinstance(lines, list) else []:
        if not isinstance(it, dict) or not _int(it.get("quantity")):
            continue
        if _int(it.get("variant_id")):
            by_variant[it["variant_id"]] = by_variant.get(it["variant_id"], 0) + it["quantity"]
        elif it.get("stock_from") == "product" and _int(it.get("id")):
            by_product[it["id"]] = by_product.get(it["id"], 0) + it["quantity"]
    return by_variant, by_product


def order_quantities(order_items_json):
    try:
        return line_quantities(json.loads(order_items_json or "[]"))
    except (ValueError, TypeError):
        return {}, {}


def takes_stock(lines):
    return any(line_quantities(lines))


CANCELLED = "скасовано"


def apply_status_change(db, M, order, new_status):
    """Stock is reserved iff order.stock_state == 'reserved' (rows older than Phase 2D: iff status != cancelled).
    The flag is flipped with an atomic compare-and-set, so the stock of one order is returned / taken exactly once,
    even if two requests race. Old orders whose lines never took stock are unaffected."""
    import payments
    if any(order_quantities(order.items)):
        payments.pin_stock_state(db, M, order)
        if new_status == CANCELLED:
            payments.release_stock(db, M, order)
        elif payments.effective_stock_state(order) == payments.RELEASED:
            payments.reserve_again(db, M, order)               # raises StockError when the goods are gone
    order.status = new_status
