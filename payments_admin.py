"""Administrator UI + API for payment conflicts (/admin/payments). Phase 2E.

Rules (enforced on the server, not only in the page):
  * administrator session required; every POST is CSRF-protected (X-CSRFToken) and must carry {"confirm": <order id>};
  * a conflict is resolved only on LiqPay's own word (payments.resolve_conflict asks LiqPay's status API): the administrator
    can neither mark a payment successful nor "dismiss" a conflict by typing a reason;
  * the order row is locked for the whole action and the action is guarded by the current state, so a double click, a second tab
    or two administrators can never apply it twice;
  * every attempt (done or refused) is written to admin_audit_log: when, who (session tag + IP + agent), what, result. No customer
    personal data and no secrets are stored there.
"""
import json
from datetime import datetime
from functools import wraps

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

import payments
from admin_accounts import audit_fields, is_admin

ACTIONS = {"restore": "payment_conflict_restore", "refund": "payment_conflict_refund"}


def register(app, db, M, notify=None):
    bp = Blueprint("payments_admin", __name__, url_prefix="/admin/payments")
    Order, Audit = M.Order, M.AdminAuditLog

    def audit(action, order_id, result, detail=None):
        """Own short transaction, so a refused or failed action is still recorded."""
        try:
            db.session.add(Audit(**audit_fields(), action=action[:40], order_id=order_id, result=str(result)[:40], detail=(detail or None) and detail[:300]))
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("audit log write failed")

    def admin_only(fn):
        @wraps(fn)
        def wrapper(*a, **k):
            if not is_admin():
                return jsonify(error="Unauthorized"), 401
            return fn(*a, **k)
        return wrapper

    def conflict_row(o):
        can, lines, reason = payments.availability(M, o)
        events = (M.PaymentEvent.query.filter_by(order_id=o.id).order_by(M.PaymentEvent.id.desc()).limit(8).all())
        return {"order_id": o.id, "created_at": o.created_at.isoformat() if o.created_at else None,
                "total": float(o.total_price or 0), "payment_status": o.payment_status, "status": o.status,
                "stock_state": o.stock_state, "reason": o.payment_note, "liqpay_payment_id": o.liqpay_payment_id,
                "customer": {"name": o.customer_name, "phone": o.customer_phone},     # admin-only page: needed to contact the buyer
                "available": lines, "can_restore": can and payments.all_lines_are_variants(o), "restore_blocked_reason": reason,
                "events": [{"at": e.created_at.isoformat() if e.created_at else None, "status": e.event_status,
                            "outcome": e.outcome, "source": e.source} for e in events]}

    @bp.route("/")
    def page():
        if not is_admin():
            return redirect(url_for("admin_login_page"))
        return render_template("admin_payments.html")

    @bp.route("/api/conflicts")
    @admin_only
    def conflicts():
        rows = Order.query.filter_by(payment_status=payments.CONFLICT).order_by(Order.id.desc()).limit(100).all()
        return jsonify(conflicts=[conflict_row(o) for o in rows], liqpay_configured=payments.is_configured())

    @bp.route("/api/audit")
    @admin_only
    def audit_log():
        rows = Audit.query.order_by(Audit.id.desc()).limit(50).all()
        return jsonify(entries=[{"at": r.created_at.isoformat(), "actor": r.actor, "session": r.session_tag, "ip": r.ip,
                                 "action": r.action, "order_id": r.order_id, "result": r.result, "detail": r.detail} for r in rows])

    def resolve(order_id, action, data):
        name = ACTIONS[action]
        if data.get("confirm") != order_id:
            audit(name, order_id, "refused:no_confirmation")
            return jsonify(error="Потрібне підтвердження дії.", outcome="no_confirmation"), 400
        order = Order.query.filter_by(id=order_id).with_for_update().first()
        if order is None:
            db.session.rollback()
            audit(name, order_id, "refused:not_found")
            return jsonify(error="Замовлення не знайдено."), 404
        res = payments.resolve_conflict(db, M, order, action)
        if res.ok:
            # the audit row commits atomically with the change itself
            db.session.add(Audit(**audit_fields(), action=name, order_id=order_id, result="ok", detail=res.outcome))
            db.session.commit()
            if res.notify and notify:
                try:
                    notify(order, payments.Result("restored", notify=True))
                except Exception:
                    app.logger.exception("notification after manual restore failed")
            return jsonify(success=True, outcome=res.outcome, message=res.message, payment_status=order.payment_status)
        db.session.rollback()
        audit(name, order_id, "refused:" + res.outcome)
        return jsonify(error=res.message, outcome=res.outcome), res.http

    @bp.route("/api/<int:order_id>/<action>", methods=["POST"])
    @admin_only
    def act(order_id, action):
        if action not in ACTIONS:
            return jsonify(error="Невідома дія"), 404
        data = request.get_json(silent=True)
        return resolve(order_id, action, data if isinstance(data, dict) else {})

    app.register_blueprint(bp)
    # legacy 2D endpoint kept for compatibility, now using the same verified path (it used to accept the operator's word)
    @app.route("/api/orders/<int:order_id>/payment-resolution", methods=["POST"])
    @admin_only
    def legacy_resolution(order_id):
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        action = {"restore": "restore", "refunded": "refund", "refund": "refund"}.get(data.get("action"))
        if action is None:
            return jsonify(error="action має бути 'restore' або 'refunded'"), 400
        return resolve(order_id, action, data)
    return bp
