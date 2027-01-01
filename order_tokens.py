"""Unguessable access tokens for customer order pages (Phase 2E).

* The token is 256 random bits (secrets.token_urlsafe(32) -> 43 URL-safe chars). It is shown ONCE (in the checkout response /
  payment return URL); only its SHA-256 is stored, so a database leak does not yield working links.
* A 256-bit random value does not need a slow hash; the lookup is by the hash of the presented token (no early-exit string compare
  on a secret).
* Orders created before this phase have no token and therefore NO public page (no shared fallback).
"""
import hashlib
import re
import secrets
from datetime import datetime, timedelta

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
TOKEN_TTL_DAYS = 30


def new_token():
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token):
    # NOTE: non-ASCII characters are dropped by "ignore", so format validation (find_order) MUST run before hashing, otherwise
    # "<token>é" would hash like "<token>". Tested by test_junk_around_a_valid_token_is_never_accepted.
    return hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()


def find_order(Order, token, now=None):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):   # fullmatch: "$" would also accept a trailing newline
        return None
    order = Order.query.filter_by(access_token_hash=hash_token(token)).first()
    if order is None:
        return None
    now = now or datetime.utcnow()
    if order.created_at and now - order.created_at > timedelta(days=TOKEN_TTL_DAYS):
        return None
    return order
