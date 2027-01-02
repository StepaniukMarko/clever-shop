"""LiqPay payments (Phase 2D): configuration, signing, callback processing, expiry release.

Design rules
* Keys come ONLY from the environment (LIQPAY_PUBLIC_KEY / LIQPAY_PRIVATE_KEY). There is no fallback. Without keys online payment
  is refused before an order is created. Key values are never logged or returned.
* A callback is believed only after the signature over the RECEIVED `data` string is verified in constant time.
* Every state change happens under a row lock on the order, is guarded by the current state, and is recorded once in
  `payment_event` (unique per order / LiqPay payment id / status) -> duplicate deliveries are harmless.
* Stock is reserved once (at checkout) and released once (atomic flag `order.stock_state`); a payment never touches stock
  except when it re-reserves a released order, and only after the same atomic availability check as checkout.
See PAYMENT_PHASE2D_ARCHITECTURE.md for the transition table."""
import base64
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import requests
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

from catalog.storefront import CANCELLED, StockError, line_quantities, order_quantities, reserve_stock, take_back

log = logging.getLogger("payments")

API_CHECKOUT = "https://www.liqpay.ua/api/3/checkout"
API_REQUEST = "https://www.liqpay.ua/api/request"
CURRENCY = "UAH"
PLACEHOLDER_KEYS = {"sandbox_i00000000000", "sandbox_xxxxxxxxxxxxxxxxxxxxxxxx"}   # the old public defaults: never accepted
GRACE_MINUTES = 10

# payment_status values
PENDING, PAID, FAILED, REFUNDED, CONFLICT, EXPIRED = "pending", "paid", "failed", "refunded", "conflict", "expired"
# stock_state values
RESERVED, RELEASED = "reserved", "released"
PAID_ORDER_STATUS = "оплачено"

# Status names follow the LiqPay "Payment status" documentation (checked 2026-12, see PHASE2E_LIQPAY_SANDBOX_GUIDE.md):
# final = success, failure, error, reversed, subscribed, unsubscribed; everything else is intermediate.
SUCCESS_STATUSES = {"success"}
FAILURE_STATUSES = {"failure", "error"}
REFUND_STATUSES = {"reversed"}
IN_PROGRESS_STATUSES = {"3ds_verify", "captcha_verify", "cvv_verify", "ivr_verify", "otp_verify", "password_verify", "phone_verify",
                        "pin_verify", "senderapp_verify", "wait_qr", "p24_verify", "mp_verify",
                        "cash_wait", "hold_wait", "invoice_wait", "prepared", "processing", "wait_accept", "wait_card",
                        "wait_compensation", "wait_lc", "wait_reserve", "wait_secure", "try_again"}
SIGNATURE_ALGOS = ("sha1", "sha3_256")
RELEASE_LOCK_KEY, RECONCILE_LOCK_KEY = 7420001, 7420002     # PostgreSQL advisory locks: one run of each job at a time


class NotConfigured(Exception):
    pass


class StatusUnavailable(Exception):
    pass


# ------------------------------------------------------------------ configuration (never exposes values)
def credentials():
    pub = (os.environ.get("LIQPAY_PUBLIC_KEY") or "").strip()
    priv = (os.environ.get("LIQPAY_PRIVATE_KEY") or "").strip()
    if not pub or not priv or pub in PLACEHOLDER_KEYS or priv in PLACEHOLDER_KEYS:
        return None
    return pub, priv


def is_configured():
    return credentials() is not None


def allow_sandbox():
    """`status=sandbox` counts as success only when explicitly enabled AND the public key is a LiqPay test key (sandbox_*).
    With live keys the flag is ignored, so a forgotten LIQPAY_ALLOW_SANDBOX can never make test payments count in production."""
    flag = (os.environ.get("LIQPAY_ALLOW_SANDBOX") or "").strip().lower() in ("1", "true", "yes")
    return flag and (os.environ.get("LIQPAY_PUBLIC_KEY") or "").strip().startswith("sandbox_")


def signature_algo():
    """Algorithm for OUTGOING signatures. The LiqPay docs text says sha3-256 while its code examples and official SDKs use
    SHA-1 (inconsistent), so the default stays SHA-1 and is switchable; INCOMING signatures are accepted in either form."""
    v = (os.environ.get("LIQPAY_SIGNATURE_ALGO") or "sha1").strip().lower().replace("-", "_")
    return v if v in SIGNATURE_ALGOS else "sha1"


def api_version():
    v = (os.environ.get("LIQPAY_API_VERSION") or "3").strip()
    return int(v) if v in ("3", "7") else 3


def reserve_minutes():
    try:
        return max(15, min(1440, int(os.environ.get("LIQPAY_RESERVE_MINUTES", "60"))))
    except ValueError:
        return 60


def config_report():
    pub = (os.environ.get("LIQPAY_PUBLIC_KEY") or "").strip()
    priv = (os.environ.get("LIQPAY_PRIVATE_KEY") or "").strip()
    return {"public_key_set": bool(pub), "private_key_set": bool(priv),
            "placeholder_key_detected": pub in PLACEHOLDER_KEYS or priv in PLACEHOLDER_KEYS,
            "sandbox_style_keys": pub.startswith("sandbox_"), "online_payments_enabled": is_configured(),
            "mode": ("unconfigured" if not is_configured() else "sandbox" if pub.startswith("sandbox_") else "live"),
            "accept_sandbox_payment_status": allow_sandbox(), "reserve_minutes": reserve_minutes(),
            "signature_algorithm": signature_algo(), "api_version": api_version()}


# ------------------------------------------------------------------ LiqPay protocol
def sign(data_b64, private_key, algo=None):
    """base64(hash(private_key + data + private_key)), `data` being the base64 string itself."""
    h = hashlib.sha3_256 if (algo or signature_algo()) == "sha3_256" else hashlib.sha1
    return base64.b64encode(h((private_key + data_b64 + private_key).encode("utf-8")).digest()).decode("ascii")


def verify_signature(data_b64, signature, private_key):
    """Constant-time check of the RECEIVED data string against either documented algorithm (both are always computed)."""
    if not isinstance(data_b64, str) or not isinstance(signature, str) or not data_b64 or not signature:
        return False
    got = signature.strip().encode("utf-8", "ignore")
    results = [hmac.compare_digest(sign(data_b64, private_key, a).encode("ascii"), got) for a in SIGNATURE_ALGOS]
    return any(results)


def money(value):
    """Decimal with 2 places (half-up) from float/str/int, or None if it is not a finite number."""
    try:
        d = Decimal(str(value))
        if not d.is_finite():
            return None
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception:
        return None


def build_checkout(order, result_url, server_url, expired_at):
    creds = credentials()
    if not creds:
        raise NotConfigured("LiqPay keys are not configured")
    pub, priv = creds
    params = {"version": api_version(), "public_key": pub, "action": "pay", "amount": float(money(order.total_price)),
              "currency": CURRENCY, "description": f"Замовлення #{order.id} - Clever Shop", "order_id": str(order.id),
              "result_url": result_url, "server_url": server_url, "language": "uk",
              "expired_date": expired_at.strftime("%Y-%m-%d %H:%M:%S")}
    data = base64.b64encode(json.dumps(params).encode("utf-8")).decode("ascii")
    return {"data": data, "signature": sign(data, priv)}


def decode_payload(data_b64):
    try:
        payload = json.loads(base64.b64decode(data_b64, validate=True).decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def fetch_status(order_id):
    """Ask LiqPay for the payment status of one order (used only by the expiry job). Raises StatusUnavailable on any problem."""
    creds = credentials()
    if not creds:
        raise StatusUnavailable("not configured")
    pub, priv = creds
    data = base64.b64encode(json.dumps({"version": api_version(), "public_key": pub, "action": "status", "order_id": str(order_id)}).encode()).decode()
    try:
        r = requests.post(API_REQUEST, data={"data": data, "signature": sign(data, priv)}, timeout=10)
        if r.status_code != 200:
            raise StatusUnavailable(f"http {r.status_code}")
        body = r.json()
    except StatusUnavailable:
        raise
    except Exception as e:  # network, JSON
        raise StatusUnavailable(type(e).__name__)
    if not isinstance(body, dict):
        raise StatusUnavailable("bad body")
    return body


# ------------------------------------------------------------------ stock flag (atomic, idempotent)
def _orders(ns):
    return ns.Order.__table__


def mark_stock_state(db, ns, order, new, expect):
    """Atomic compare-and-set of order.stock_state. True only for the caller that changed it."""
    t = _orders(ns)
    res = db.session.execute(update(t).where(t.c.id == order.id, t.c.stock_state == expect).values(stock_state=new))
    db.session.refresh(order)
    return res.rowcount == 1


def effective_stock_state(order):
    """Orders created before Phase 2D have stock_state NULL: derive it from the status (the 2B rule)."""
    if order.stock_state:
        return order.stock_state
    return RELEASED if order.status == CANCELLED else RESERVED


def pin_stock_state(db, ns, order):
    """Legacy rows (stock_state NULL) get their derived state written once, so that the atomic flag can be used."""
    if order.stock_state is None:
        t = _orders(ns)
        db.session.execute(update(t).where(t.c.id == order.id, t.c.stock_state.is_(None)).values(stock_state=effective_stock_state(order)))
        db.session.refresh(order)


def release_stock(db, ns, order):
    """Return the reserved stock of `order` exactly once. Returns True if stock was returned by THIS call."""
    pin_stock_state(db, ns, order)
    if not mark_stock_state(db, ns, order, RELEASED, RESERVED):
        return False
    take_back(db, ns, order_quantities(order.items))
    return True


def reserve_again(db, ns, order):
    """Re-reserve a released order: atomic availability check first. Raises StockError (nothing changed by this call)."""
    if not any(order_quantities(order.items)):
        raise StockError("Немає позицій для автоматичного резервування")
    pin_stock_state(db, ns, order)
    with db.session.begin_nested():
        reserve_stock(db, ns, json.loads(order.items))
        if not mark_stock_state(db, ns, order, RESERVED, RELEASED):
            raise StockError("Резерв уже активний")


def all_lines_take_stock(order):
    """True when every line can be reserved again automatically (a variant, or units of Product.stock)."""
    try:
        items = json.loads(order.items or "[]")
    except (ValueError, TypeError):
        return False
    return isinstance(items, list) and bool(items) and all(any(line_quantities([i])) for i in items)


# ------------------------------------------------------------------ the single entry point for payment results
class Result:
    def __init__(self, outcome, notify=None, alert=None):
        self.outcome, self.notify, self.alert = outcome, notify, alert


# Outcomes that changed nothing. Such an event must never make a later, correct delivery of the same payment look
# like a duplicate (e.g. keys were misconfigured, LiqPay retries after the fix): the first valid one overwrites it.
UNAPPLIED_PREFIXES = ("rejected_", "ignored_", "sandbox_ignored")


def _unapplied(outcome):
    return str(outcome or "").startswith(UNAPPLIED_PREFIXES)


def _event_key(payload, data_b64):
    pid = payload.get("payment_id") or payload.get("transaction_id")
    return str(pid)[:64] if pid else "h:" + hashlib.sha256((data_b64 or json.dumps(payload, sort_keys=True)).encode()).hexdigest()[:40]


def process_notification(db, ns, order, payload, data_b64=None, source="callback"):
    """Apply one VERIFIED-SIGNATURE LiqPay result to `order` (caller holds the row lock and commits).
    Returns Result(outcome, notify, alert). Never raises for business conflicts."""
    creds = credentials()
    status = str(payload.get("status") or "").lower()
    key = _event_key(payload, data_b64)
    amount = money(payload.get("amount"))
    currency = str(payload.get("currency") or "").upper()

    ev_status = status[:30] or "?"

    def record(outcome):
        vals = dict(amount=float(amount) if amount is not None else None, currency=currency[:8] or None,
                    outcome=outcome[:40], source=source)
        existing = ns.PaymentEvent.query.filter_by(order_id=order.id, liqpay_payment_id=key, event_status=ev_status).first()
        if existing is not None:
            if _unapplied(existing.outcome):                 # replace a no-op marker by the real result
                for k, v in vals.items():
                    setattr(existing, k, v)
                return True
            return False
        try:
            with db.session.begin_nested():
                db.session.add(ns.PaymentEvent(order_id=order.id, liqpay_payment_id=key, event_status=ev_status, **vals))
                db.session.flush()
            return True
        except IntegrityError:
            return False

    # --- identity checks: the payment must belong to THIS order and THIS merchant
    if str(payload.get("order_id")) != str(order.id):
        record("rejected_order"); return Result("rejected_order")
    if creds and payload.get("public_key") not in (None, creds[0]):
        record("rejected_merchant"); return Result("rejected_merchant")
    if payload.get("action") not in (None, "pay"):
        record("ignored_action"); return Result("ignored_action")

    # --- duplicate delivery of the same event: nothing at all happens
    seen = ns.PaymentEvent.query.filter_by(order_id=order.id, liqpay_payment_id=key, event_status=ev_status).first()
    if seen is not None and not _unapplied(seen.outcome):
        return Result("duplicate")

    if status == "sandbox" and not allow_sandbox():
        record("sandbox_ignored"); return Result("sandbox_ignored")
    is_success = status in SUCCESS_STATUSES or (status == "sandbox" and allow_sandbox())

    if is_success:
        if currency != CURRENCY:
            record("rejected_currency"); return Result("rejected_currency", alert=f"⚠️ Замовлення #{order.id}: callback з іншою валютою ({currency or '—'}), оплату НЕ прийнято")
        if amount is None or amount != money(order.total_price):
            record("rejected_amount"); return Result("rejected_amount", alert=f"⚠️ Замовлення #{order.id}: сума платежу не збігається ({amount} проти {money(order.total_price)}), оплату НЕ прийнято")
        if order.payment_status == PAID:
            record("already_paid")
            same = order.liqpay_payment_id == key
            return Result("already_paid", alert=None if same else f"⚠️ Замовлення #{order.id}: отримано ДРУГИЙ успішний платіж за вже оплачене замовлення. Перевірте й поверніть кошти вручну.")
        if order.payment_status == REFUNDED:
            record("ignored_final"); return Result("ignored_final")
        cancelled = order.status == CANCELLED or effective_stock_state(order) == RELEASED
        if cancelled:
            if all_lines_take_stock(order):
                try:
                    reserve_again(db, ns, order)
                except StockError:
                    order.payment_status, order.payment_note = CONFLICT, "Оплата отримана після звільнення резерву; товару немає в наявності"
                    order.liqpay_payment_id, order.paid_at = key, datetime.utcnow()
                    record("conflict")
                    return Result("conflict", alert=f"🚨 Замовлення #{order.id}: ОПЛАТУ отримано, але замовлення було скасовано і товару вже немає. Потрібне ручне рішення (повернення коштів або дозамовлення).")
                order.status = PAID_ORDER_STATUS
                outcome = "paid_restored"
            else:
                order.payment_status, order.payment_note = CONFLICT, "Оплата отримана для скасованого замовлення; автоматична перевірка наявності неможлива"
                order.liqpay_payment_id, order.paid_at = key, datetime.utcnow()
                record("conflict")
                return Result("conflict", alert=f"🚨 Замовлення #{order.id}: ОПЛАТУ отримано для скасованого замовлення. Потрібне ручне рішення.")
        else:
            if order.status == "нове":
                order.status = PAID_ORDER_STATUS
            outcome = "paid"
        order.payment_status, order.paid_at, order.liqpay_payment_id, order.payment_note = PAID, datetime.utcnow(), key, None
        record(outcome)
        return Result(outcome, notify=True)

    if status in FAILURE_STATUSES:
        if order.payment_status in (PAID, REFUNDED, CONFLICT):
            record("ignored_final"); return Result("ignored_final")
        order.payment_status = FAILED
        order.payment_note = (str(payload.get("err_description") or payload.get("err_code") or status))[:300]
        record("failed"); return Result("failed")

    if status in REFUND_STATUSES:
        if order.payment_status in (PAID, CONFLICT):
            order.payment_status, order.payment_note = REFUNDED, "Платіж повернено (reversed) за даними LiqPay"
            record("refunded")
            return Result("refunded", alert=f"ℹ️ Замовлення #{order.id}: LiqPay повідомив про повернення коштів. Перевірте статус замовлення вручну.")
        record("ignored_status"); return Result("ignored_status")

    record("ignored_status")          # in-progress / unknown statuses: recorded, order untouched
    return Result("ignored_status")


# ------------------------------------------------------------------ admin: resolving a payment conflict (LiqPay-verified)
class Resolution:
    def __init__(self, outcome, http, message, notify=False, alert=None):
        self.outcome, self.http, self.message, self.notify, self.alert = outcome, http, message, notify, alert

    @property
    def ok(self):
        return self.http == 200


def availability(ns, order):
    """Can the goods of this order be taken from stock right now? Read-only. Returns (can_restore, lines, reason)."""
    try:
        items = json.loads(order.items or "[]")
    except (ValueError, TypeError):
        items = []
    V = ns.ProductVariant
    lines, ok_all = [], bool(items)
    ids = [i.get("variant_id") for i in items if isinstance(i, dict) and isinstance(i.get("variant_id"), int)]
    stock = {v.id: v for v in V.query.filter(V.id.in_(ids)).all()} if ids else {}
    need_p = line_quantities(items)[1]
    plain = {p.id: p for p in ns.Product.query.filter(ns.Product.id.in_(need_p)).all()} if need_p else {}
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        vid, need = it.get("variant_id"), int(it.get("quantity") or 0)
        v = stock.get(vid) if isinstance(vid, int) else None
        p = plain.get(it.get("id")) if v is None and it.get("stock_from") == "product" else None
        if p is not None and not p.variants:            # all sizes of such a product share one total
            have = p.stock or 0
            good = need > 0 and have >= need_p[p.id]
            ok_all = ok_all and good
            lines.append({"name": str(it.get("name") or "?")[:80], "size": it.get("size"), "need": need, "have": have, "ok": good,
                          "why": None if good else "недостатньо на складі"})
            continue
        if v is None:
            lines.append({"name": str(it.get("name") or "?")[:80], "size": it.get("size"), "need": need, "have": None, "ok": False,
                          "why": "позиція без варіанта: автоматичне відновлення недоступне"})
            ok_all = False
            continue
        have = v.stock if v.is_active else 0
        good = have >= need > 0
        ok_all = ok_all and good
        lines.append({"name": str(it.get("name") or "?")[:80], "size": it.get("size"), "need": need, "have": have, "ok": good,
                      "why": None if good else ("варіант вимкнено" if not v.is_active else "недостатньо на складі")})
    reason = None if ok_all else ("Товару недостатньо або позиції без варіантів" if lines else "Немає позицій")
    return ok_all, lines, reason


def resolve_conflict(db, ns, order, action, status_fetcher=None, now=None):
    """Administrator resolves `payment_status == conflict`. The caller holds the row lock and commits on `.ok`.
    NOTHING is marked paid or refunded on the administrator's word: LiqPay's own status (fetched over the signed API) must
    confirm it. action: 'restore' (LiqPay says success + amount/currency/order match + stock still available) or
    'refund' (LiqPay says reversed)."""
    now = now or datetime.utcnow()
    fetch = status_fetcher or fetch_status
    if order.payment_status != CONFLICT:
        return Resolution("not_in_conflict", 409, "Замовлення вже не має платіжного конфлікту (можливо, його вже вирішено).")
    if action not in ("restore", "refund"):
        return Resolution("bad_action", 400, "Невідома дія.")
    creds = credentials()
    if not creds:
        return Resolution("not_configured", 503, "Ключі LiqPay не налаштовано: перевірити платіж неможливо.")
    try:
        body = fetch(order.id)
    except StatusUnavailable:
        return Resolution("liqpay_unavailable", 503, "LiqPay зараз недоступний: стан платежу не підтверджено. Спробуйте пізніше.")
    if not isinstance(body, dict):
        return Resolution("liqpay_unavailable", 503, "LiqPay повернув некоректну відповідь.")
    if body.get("result") == "error":
        if body.get("err_code") == "payment_not_found":
            return Resolution("payment_not_found", 409, "LiqPay не знаходить платіж за цим замовленням: конфлікт не підтверджено.")
        return Resolution("liqpay_error", 502, "LiqPay повернув помилку; дію не виконано.")
    st = str(body.get("status") or "").lower()
    if str(body.get("order_id")) != str(order.id):
        return Resolution("rejected_order", 409, "Відповідь LiqPay стосується іншого замовлення.")
    if body.get("public_key") not in (None, creds[0]):
        return Resolution("rejected_merchant", 409, "Відповідь LiqPay стосується іншого мерчанта.")
    pid = (str(body.get("payment_id"))[:64] if body.get("payment_id") else f"order:{order.id}")
    amount, currency = money(body.get("amount")), str(body.get("currency") or "").upper()

    def record(event, outcome):
        with db.session.begin_nested():
            db.session.add(ns.PaymentEvent(order_id=order.id, liqpay_payment_id=pid, event_status=event,
                                           amount=float(amount) if amount is not None else None, currency=currency[:8] or None,
                                           outcome=outcome, source="admin"))
            db.session.flush()

    try:
        if action == "refund":
            if st not in REFUND_STATUSES:
                return Resolution("not_refunded_in_liqpay", 409,
                                  f"У LiqPay платіж має статус «{st or '?'}», а не «reversed». Спершу поверніть кошти в кабінеті LiqPay.")
            order.payment_status, order.payment_note = REFUNDED, "Конфлікт вирішено: LiqPay підтвердив повернення коштів"
            record("manual_refund", "manual_refunded")
            return Resolution("refunded", 200, "Підтверджено LiqPay: кошти повернено. Конфлікт закрито.")
        # restore
        if not (st in SUCCESS_STATUSES or (st == "sandbox" and allow_sandbox())):
            return Resolution("payment_not_successful", 409, f"У LiqPay платіж має статус «{st or '?'}», а не «success»: відновлювати нічого.")
        if currency != CURRENCY or amount is None or amount != money(order.total_price):
            return Resolution("amount_mismatch", 409, "Сума або валюта платежу в LiqPay не збігаються із замовленням.")
        if not all_lines_take_stock(order):
            return Resolution("restore_unavailable", 409, "Замовлення містить позиції без варіантів: автоматичне відновлення недоступне. Зверніться до клієнта або оформіть повернення.")
        try:
            reserve_again(db, ns, order)
        except StockError as e:
            return Resolution("stock_unavailable", 409, "Товару немає в наявності: " + e.message)
        order.status, order.payment_status = PAID_ORDER_STATUS, PAID
        order.paid_at, order.liqpay_payment_id = now, pid
        order.payment_note = "Конфлікт вирішено: платіж підтверджено LiqPay, замовлення відновлено"
        record("manual_restore", "manual_restored")
        return Resolution("restored", 200, "Платіж підтверджено LiqPay, товар зарезервовано, замовлення відновлено.", notify=True)
    except IntegrityError:
        return Resolution("already_resolved", 409, "Цю дію вже виконано.")


# ------------------------------------------------------------------ jobs (CLI only; never a blind timer)
def _try_advisory_lock(db, key):
    """Session-level PostgreSQL advisory lock on a dedicated connection. (conn, acquired). Non-PostgreSQL: no lock, acquired."""
    if db.engine.dialect.name != "postgresql":
        return None, True
    conn = db.engine.connect()
    try:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar())
    except Exception:
        conn.close()
        raise
    if not got:
        conn.rollback()
        conn.close()
        return None, False
    return conn, True


def _advisory_unlock(conn, key):
    if conn is None:
        return
    try:
        conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        conn.commit()
        conn.close()
    except Exception:
        conn.invalidate()       # dropping the connection releases the lock server-side
        conn.close()


def summarize(report):
    counts = {}
    for r in report:
        counts[r.get("action")] = counts.get(r.get("action"), 0) + 1
    return counts


UNAVAILABLE_ABORT_AFTER = 3     # consecutive LiqPay outages before a run stops calling the API


def _job_candidates(db, query):
    ids = [o.id for o in query.all()]
    db.session.rollback()
    return ids


def release_expired(db, ns, now=None, apply=False, limit=50, status_fetcher=None, notifier=None):
    """Release stock of ONLINE orders whose payment window is over AND whose payment LiqPay confirms as not paid.
    Dry-run by default (apply=False): lists candidates, calls nothing, changes nothing. Returns a list of dicts
    (order id + action only: no personal data, no secrets). Safe to run repeatedly and in parallel: a PostgreSQL advisory
    lock admits one run at a time, each order is row-locked and re-checked, stock returns via an atomic flag."""
    fetch = status_fetcher or fetch_status
    now = now or datetime.utcnow()
    O = ns.Order
    cutoff = now - timedelta(minutes=GRACE_MINUTES)
    ids = _job_candidates(db, O.query.filter(O.payment_method == "online", O.stock_state == RESERVED, O.status == "нове",
                                             O.payment_status.in_([PENDING, FAILED]), O.reserved_until.isnot(None),
                                             O.reserved_until < cutoff).order_by(O.id).limit(limit))
    if not apply:
        return [{"order_id": oid, "action": "would_check_and_release"} for oid in ids]
    conn, got = _try_advisory_lock(db, RELEASE_LOCK_KEY)
    if not got:
        log.info("release_expired: another run is active, exiting")
        return [{"action": "skipped_another_run_active"}] if ids else []
    report, down = [], 0
    try:
        for oid in ids:
            if down >= UNAVAILABLE_ABORT_AFTER:
                report.append({"order_id": oid, "action": "aborted_status_unavailable"})
                continue
            order = O.query.filter_by(id=oid).with_for_update(skip_locked=True).first()
            if order is None:
                report.append({"order_id": oid, "action": "skipped_locked"}); db.session.rollback(); continue
            if not (order.payment_method == "online" and order.stock_state == RESERVED and order.status == "нове"
                    and order.payment_status in (PENDING, FAILED) and order.reserved_until and order.reserved_until < cutoff):
                report.append({"order_id": oid, "action": "skipped_changed"}); db.session.rollback(); continue
            try:
                body = fetch(order.id)
                down = 0
            except StatusUnavailable as e:
                down += 1
                report.append({"order_id": oid, "action": "skipped_status_unavailable", "why": str(e)[:40]}); db.session.rollback(); continue
            st = str((body or {}).get("status") or "").lower()
            if (body or {}).get("result") == "ok" and (st in SUCCESS_STATUSES or (st == "sandbox" and allow_sandbox())):
                res = process_notification(db, ns, order, body, None, source="expiry-check")
                db.session.commit()
                if notifier:
                    notifier(order, res)
                report.append({"order_id": oid, "action": "paid_found", "outcome": res.outcome}); continue
            not_found = (body or {}).get("result") == "error" and (body or {}).get("err_code") == "payment_not_found"
            if not (st in FAILURE_STATUSES or st in REFUND_STATUSES or not_found):
                report.append({"order_id": oid, "action": "skipped_in_progress_or_unknown", "status": st or None}); db.session.rollback(); continue
            if release_stock(db, ns, order):
                order.status = CANCELLED
                if order.payment_status == PENDING:
                    order.payment_status = EXPIRED
                order.payment_note = "Автоскасовано: оплату не отримано в межах строку"
                db.session.add(ns.PaymentEvent(order_id=order.id, liqpay_payment_id="expiry:" + now.strftime("%Y%m%d%H%M%S"),
                                               event_status="expired", outcome="released", source="expiry-job"))
            db.session.commit()
            report.append({"order_id": oid, "action": "released", "status": st or "payment_not_found"})
    finally:
        db.session.rollback()
        _advisory_unlock(conn, RELEASE_LOCK_KEY)
    for r in report:
        log.info("release_expired order=%s action=%s", r.get("order_id"), r.get("action"))
    log.info("release_expired summary %s", summarize(report))
    return report


def reconcile_pending(db, ns, now=None, apply=False, limit=50, min_age_minutes=3, status_fetcher=None, notifier=None):
    """Safety net for LOST callbacks (LiqPay's docs do not describe callback retries): ask LiqPay about online orders that
    are still unpaid after `min_age_minutes`. It can ONLY move an order to paid (same verification as a callback); it never
    releases stock or cancels anything. Dry-run by default, advisory-locked, idempotent."""
    fetch = status_fetcher or fetch_status
    now = now or datetime.utcnow()
    O = ns.Order
    ids = _job_candidates(db, O.query.filter(O.payment_method == "online", O.payment_status.in_([PENDING, FAILED]),
                                             O.status == "нове", O.created_at < now - timedelta(minutes=min_age_minutes))
                          .order_by(O.id).limit(limit))
    if not apply:
        return [{"order_id": oid, "action": "would_check"} for oid in ids]
    conn, got = _try_advisory_lock(db, RECONCILE_LOCK_KEY)
    if not got:
        return [{"action": "skipped_another_run_active"}] if ids else []
    report, down = [], 0
    try:
        for oid in ids:
            if down >= UNAVAILABLE_ABORT_AFTER:
                report.append({"order_id": oid, "action": "aborted_status_unavailable"}); continue
            order = O.query.filter_by(id=oid).with_for_update(skip_locked=True).first()
            if order is None or not (order.payment_method == "online" and order.payment_status in (PENDING, FAILED) and order.status == "нове"):
                report.append({"order_id": oid, "action": "skipped_changed"}); db.session.rollback(); continue
            try:
                body = fetch(order.id)
                down = 0
            except StatusUnavailable as e:
                down += 1
                report.append({"order_id": oid, "action": "skipped_status_unavailable", "why": str(e)[:40]}); db.session.rollback(); continue
            st = str((body or {}).get("status") or "").lower()
            if (body or {}).get("result") == "ok" and (st in SUCCESS_STATUSES or (st == "sandbox" and allow_sandbox())):
                res = process_notification(db, ns, order, body, None, source="reconcile")
                db.session.commit()
                if notifier:
                    notifier(order, res)
                report.append({"order_id": oid, "action": "paid_found", "outcome": res.outcome})
            else:
                db.session.rollback()
                report.append({"order_id": oid, "action": "still_unpaid", "status": st or None})
    finally:
        db.session.rollback()
        _advisory_unlock(conn, RECONCILE_LOCK_KEY)
    log.info("reconcile_pending summary %s", summarize(report))
    return report
