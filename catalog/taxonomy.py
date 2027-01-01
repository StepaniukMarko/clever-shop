"""Reference data approved by the shop owner (no products, brands, colors or stock are invented here).

SLUGS are editable defaults chosen by the developer. JEANS ranges are ASSUMPTIONS (owner asked for
separate waist/length parameters but did not give ranges) -- editable later in the admin.
"""

SIZE_SCALES = [
    # code, name, labels
    ("apparel", "Одяг (XS–XXL)", ["XS", "S", "M", "L", "XL", "XXL"]),
    ("footwear_eu", "Взуття (EU 36–47)", [str(n) for n in range(36, 48)]),
    ("jeans_waist", "Джинси: талія", [str(n) for n in range(28, 41)]),    # ASSUMPTION 28–40
    ("jeans_length", "Джинси: довжина", ["30", "32", "34", "36"]),       # ASSUMPTION
]

# (root name, root slug, [(child name, child slug, size_scale code | None, length_scale code | None)])
TAXONOMY = [
    ("Одяг", "clothing", [
        ("Футболки та поло", "t-shirts-polos", "apparel", None),
        ("Сорочки", "shirts", "apparel", None),
        ("Худі та світшоти", "hoodies-sweatshirts", "apparel", None),
        ("Светри та кардигани", "sweaters-cardigans", "apparel", None),
        ("Джинси", "jeans", "jeans_waist", "jeans_length"),
        ("Штани та джогери", "pants-joggers", "apparel", None),
        ("Шорти", "shorts", "apparel", None),
        ("Куртки та верхній одяг", "jackets-outerwear", "apparel", None),
        ("Сукні", "dresses", "apparel", None),           # owner decision: «Сукня» -> Одяг -> Сукні
    ]),
    ("Взуття", "footwear", [
        ("Кросівки", "sneakers", "footwear_eu", None),
        ("Кеди", "keds", "footwear_eu", None),
        ("Повсякденне взуття", "casual-shoes", "footwear_eu", None),
        ("Черевики та чоботи", "boots", "footwear_eu", None),
        ("Сандалі та сланці", "sandals-slides", "footwear_eu", None),
    ]),
    ("Аксесуари", "accessories", [
        # No size scale by default: owner did not define accessory sizes (one-size unless set in admin).
        ("Кепки та бейсболки", "caps", None, None),
        ("Шапки", "beanies", None, None),
        ("Сумки та рюкзаки", "bags-backpacks", None, None),
        ("Гаманці", "wallets", None, None),
        ("Ремені", "belts", None, None),
        ("Шкарпетки", "socks", None, None),
        ("Окуляри", "eyewear", None, None),
    ]),
]

# Legacy Product.type -> subcategory slug. NOT applied in Phase 1 (real-data migration needs separate approval).
# None = leave for manual classification in the admin («Аксесуари», «Інше»).
LEGACY_TYPE_MAP = {
    "футболка": "t-shirts-polos",
    "сорочка": "shirts",
    "джинси": "jeans",
    "куртка": "jackets-outerwear",
    "светр": "sweaters-cardigans",
    "штани": "pants-joggers",
    "кросівки": "sneakers",
    "сукня": "dresses",
    "аксесуари": None,
    "інше": None,
}

GENDERS = ("чоловічий", "жіночий", "унісекс")   # values already used by Product.gender in the legacy code
