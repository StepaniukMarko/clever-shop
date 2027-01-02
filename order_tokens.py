"""Unguessable access tokens for customer order pages (Phase 2E).

* The token is 256 random bits (secrets.token_urlsafe(32) -> 43 URL-safe chars). It is shown ONCE (in the checkout response /
  payment return URL); only its SHA-256 is stored, so a database leak does not yield working links.
* A 256-bit random value does not need a slow hash; the lookup is by the hash of the presented token (no early-exit string compare
  on a secret).
* Repeated requests: the order pages send a random `request_id`. The token is then an HMAC (server secret) of that id and the
  submitted content, so a double click, a browser retry or a lost answer leads to the SAME token, and the unique index on
  `order.access_token_hash` guarantees one order (and one stock reservation) per submission. Changed content = another order.
* Orders created before this phase have no token and therefore NO public page (no shared fallback).
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
TOKEN_TTL_DAYS = 30


def new_token():
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9-]{16,64}$")


def token_for_request(secret, request_id, content):
    """-> (token, hash, repeatable). Without a valid request_id: a fresh random token (every request is a new order)."""
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        return (*new_token(), False)
    msg = json.dumps(["order-request", request_id, content], ensure_ascii=False, sort_keys=True, default=str).encode("utf-8", "replace")
    key = secret if isinstance(secret, bytes) else str(secret).encode("utf-8")
    token = base64.urlsafe_b64encode(hmac.new(key, msg, hashlib.sha256).digest()).rstrip(b"=").decode("ascii")
    return token, hash_token(token), True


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
