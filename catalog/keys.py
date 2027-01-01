"""Normalisation helpers used to prevent duplicate categories/brands/colors/materials.

name_key rule (must stay identical in migrations): NFKC -> casefold -> drop apostrophes/quotes
-> collapse whitespace -> strip.  'Levi’s', "levi's", ' LEVIS ' all give 'levis'.
"""
import re
import unicodedata

_APOSTROPHES = "'’ʼ‘`´"
_WS = re.compile(r"\s+")

_TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'h', 'ґ': 'g', 'д': 'd', 'е': 'e', 'є': 'ye', 'ж': 'zh',
    'з': 'z', 'и': 'y', 'і': 'i', 'ї': 'yi', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n',
    'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'kh', 'ц': 'ts',
    'ч': 'ch', 'ш': 'sh', 'щ': 'shch', 'ь': '', 'ю': 'yu', 'я': 'ya', 'ъ': '', 'ы': 'y', 'э': 'e',
}


def normalize_key(value):
    """Return the canonical comparison key for a human name (never None for a non-empty name)."""
    if value is None:
        return None
    s = unicodedata.normalize("NFKC", str(value)).casefold()
    s = "".join(ch for ch in s if ch not in _APOSTROPHES)
    return _WS.sub(" ", s).strip()


def slugify(value, fallback="item"):
    """ASCII URL slug. Ukrainian is transliterated; everything else non [a-z0-9] becomes '-'."""
    s = normalize_key(value) or ""
    out = []
    for ch in s:
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-{2,}", "-", "".join(out)).strip("-")
    return slug[:100] or fallback
