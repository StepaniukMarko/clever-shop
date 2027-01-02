"""Multibrand catalog schema (Phase 1): brands, colors, materials, size scales, variants, images.

Nothing here touches payments or orders. Import-safe: no database access at import time.
"""
from .keys import normalize_key, slugify  # noqa: F401
