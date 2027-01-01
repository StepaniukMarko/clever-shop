"""Data for the V3 storefront templates (CLEVER Smart Wear): branded placeholder silhouettes, card data, home page facts.

Everything shown to a shopper comes from the database. When a product has no photo the template draws a branded silhouette chosen from
the product's own category/type: it is clearly a placeholder ("Фото буде додано"), never a fake picture of the goods.
"""
from sqlalchemy import func

# silhouette name -> words looked up in the product's category, type and name (first match wins, most specific first)
_KINDS = [
    ("polo", ("поло", "polo")),
    ("shoe", ("кросів", "кеди", "взутт", "черевик", "чобот", "сандал", "сланц", "туфл", "sneaker", "shoe", "boot")),
    ("cap", ("кепк", "бейсбол", "шапк", "cap", "hat")),
    ("bag", ("сумк", "рюкзак", "гаман", "bag", "wallet")),
    ("dress", ("сукн", "dress")),
    ("shorts", ("шорт", "shorts")),
    ("trousers", ("джинс", "штан", "джогер", "брюк", "jeans", "pants", "trousers")),
    ("jacket", ("куртк", "пальт", "верхній", "жилет", "пухов", "jacket", "coat")),
    ("hoodie", ("худі", "світшот", "светр", "кардиган", "толстовк", "hoodie", "sweat", "knit")),
    ("shirt", ("сорочк", "shirt")),
    ("tee", ("футболк", "майк", "t-shirt", "tee")),
    ("item", ("аксесуар", "ремен", "ремін", "шкарпетк", "окуляр", "belt", "sock", "glasses")),
]


def garment_kind(product):
    cat = getattr(product, "category", None)
    for text in (product.type, product.name, cat.name if cat else ""):
        low = (text or "").lower()
        for kind, words in _KINDS:
            # "t-shirt" contains "shirt": the tee must win there
            if kind == "shirt" and "t-shirt" in low:
                continue
            if any(w in low for w in words):
                return kind
    return "item" if cat and "аксесуар" in (cat.name or "").lower() else "tee"


def quick_sizes(product):
    """Sizes that can be added straight from a card: [{label, variant_id, price}]. Empty when the shopper must choose more (colour/length)."""
    if product.managed:
        vs = [v for v in product.variants if v.is_active]
        if len({v.color_id for v in vs}) > 1 or any(v.length_value_id for v in vs):
            return []
        vs = sorted((v for v in vs if v.stock > 0 and v.size_value), key=lambda v: (v.size_value.position, v.id))
        return [{"label": v.size_value.label, "variant_id": v.id,
                 "price": float(v.price_override if v.price_override is not None else product.price),
                 "color": v.color.name if v.color else ""} for v in vs][:6]
    if (product.stock or 0) <= 0:
        return []
    return [{"label": s, "variant_id": None, "price": float(product.price), "color": ""} for s, ok in product.get_sizes_with_stock() if ok][:6]


def brand_name(product):
    return product.brand_ref.name if product.brand_ref else (product.brand or "")


def home_data(M, brands_list):
    """Facts and products for the home page. Counts are real; sections without data are simply not rendered by the template."""
    from catalog import storefront as sf
    from catalog.keys import normalize_key
    P = M.Product
    newest = P.query.order_by(P.created_at.desc(), P.id.desc()).limit(40).all()
    available = [p for p in newest if p.is_available]
    picks = (available or newest)[:8]
    fc = sf.facets(M)
    have = {normalize_key(b["name"]): b for b in fc["brands"]}
    listed = [{"name": b["name"], "slug": have[normalize_key(b["name"])]["slug"] if normalize_key(b["name"]) in have else None} for b in brands_list]
    known = {normalize_key(b["name"]) for b in brands_list}
    brands = [{"name": b["name"], "slug": b["slug"]} for k, b in have.items() if k not in known] + listed
    brands.sort(key=lambda b: (b["slug"] is None, b["name"].lower()))

    def sample(genders):
        q = P.query.filter(P.gender.in_(genders)).order_by((func.coalesce(P.image_url, "") == ""), P.created_at.desc(), P.id.desc())
        return q.first()
    return {"picks": picks, "hero": picks[:2], "brands": brands, "in_catalog": [b["name"] for b in brands if b["slug"]],
            "total": P.query.count(), "men": sample(("чоловічий",)) or sample(("унісекс",)), "women": sample(("жіночий",)) or sample(("унісекс",)),
            "categories": fc["categories"]}


def nav_categories(M):
    cats = M.Category.query.filter_by(is_active=True).order_by(M.Category.position, M.Category.id).all()
    return [{"name": r.name, "slug": r.slug} for r in cats if r.parent_id is None and r.slug]
