"""Individual administrator accounts, server-side admin sessions, brute-force protection and the admin audit log (Phase 2F).

* Passwords: scrypt (N=2^15, r=8, p=3: an OWASP-recommended setting), random salt. Nothing is ever created with a known password:
  the first owner is made on the command line (`flask admin create-owner`), which asks for the password.
* Sessions: the browser holds a random token inside Flask's signed cookie; the database holds only its SHA-256. Logging out,
  blocking a user or changing a password deletes the server side, so a copied cookie stops working at once.
* Brute force: attempts are counted in the DATABASE (shared by all workers, survives restarts) per login+address, per address and
  per login. An attempt is recorded as failed BEFORE the password is verified, so parallel guesses cannot slip past the counter.
* is_admin() is the single authorisation check used by every admin page and endpoint.
"""
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from functools import wraps
from types import SimpleNamespace

import click
import sqlalchemy as sa
from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

HASH_METHOD = "scrypt:32768:8:3"
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,19}")      # max 20 = width of admin_audit_log.actor
PASSWORD_MIN, PASSWORD_MAX = 12, 128
IDLE, ABSOLUTE = timedelta(minutes=60), timedelta(hours=12)
WINDOW = timedelta(minutes=15)
MAX_PAIR, MAX_IP, MAX_LOGIN = 5, 30, 20                     # failures per WINDOW: login+address / address / login
LOGIN_LOCK_KEY = 7420003
ENV_KEY = "clever.admin"                                    # per-request cache (WSGI environ; not settable by a client header)
GENERIC = "Невірний логін або пароль, або вхід тимчасово обмежено. Спробуйте за 15 хвилин."
COMMON = ("password", "qwerty", "clever", "admin", "123456", "пароль")

_S = SimpleNamespace(db=None, User=None, Session=None, Attempt=None, Audit=None, app=None, dummy=None)


def define_models(db):
    class AdminUser(db.Model):
        __tablename__ = "admin_user"
        id = db.Column(db.Integer, primary_key=True)
        username = db.Column(db.String(20), nullable=False, unique=True)          # always lower case
        display_name = db.Column(db.String(100))
        password_hash = db.Column(db.String(255), nullable=False)
        role = db.Column(db.String(10), nullable=False, default="manager")        # owner | manager
        is_active = db.Column(db.Boolean, nullable=False, default=True)
        must_change_password = db.Column(db.Boolean, nullable=False, default=False)
        created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
        password_changed_at = db.Column(db.DateTime)
        last_login_at = db.Column(db.DateTime)

    class AdminSession(db.Model):
        __tablename__ = "admin_session"
        id = db.Column(db.Integer, primary_key=True)
        token_hash = db.Column(db.String(64), nullable=False, unique=True)
        admin_id = db.Column(db.Integer, db.ForeignKey("admin_user.id"), nullable=False, index=True)
        created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
        last_seen_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
        revoked_at = db.Column(db.DateTime)
        ip = db.Column(db.String(45))
        user_agent = db.Column(db.String(120))

    class AdminLoginAttempt(db.Model):
        __tablename__ = "admin_login_attempt"
        id = db.Column(db.Integer, primary_key=True)
        created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
        login_key = db.Column(db.String(32), nullable=False, index=True)          # keyed hash: people type passwords into this field
        ip = db.Column(db.String(45), nullable=False)
        outcome = db.Column(db.String(8), nullable=False, default="fail")         # fail | ok | cleared

    return AdminUser, AdminSession, AdminLoginAttempt


# ------------------------------------------------------------------ passwords
def hash_password(password):
    return generate_password_hash(password, method=HASH_METHOD, salt_length=16)


def password_problem(password, username=""):
    if not isinstance(password, str) or not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        return f"Пароль має містити від {PASSWORD_MIN} до {PASSWORD_MAX} символів."
    low = password.lower()
    if username and username in low:
        return "Пароль не може містити логін."
    if len(set(password)) < 6 or any(low.startswith(c) and len(low) - len(c) < 8 for c in COMMON):
        return "Пароль занадто простий."
    return None


def _verify(stored, password):
    """Always does the same amount of work, whether or not the account exists."""
    if _S.dummy is None:
        _S.dummy = hash_password(secrets.token_urlsafe(24))
    ok_len = isinstance(password, str) and 0 < len(password) <= PASSWORD_MAX
    try:
        ok = check_password_hash(stored or _S.dummy, password if ok_len else "x")
    except Exception:
        ok = False
    return bool(ok and ok_len and stored)


# ------------------------------------------------------------------ audit
def _client():
    return (request.remote_addr or "")[:45], (request.headers.get("User-Agent") or "")[:120]


def audit_fields(actor=None):
    """Who is acting, for a new AdminAuditLog row."""
    a, (ip, ua) = _lookup(), _client()
    return {"actor": actor or (a.username if a else "-"), "admin_id": a.id if a else None,
            "session_tag": a.tag if a else None, "ip": ip, "user_agent": ua}


def audit(action, result, actor=None, target=None, order_id=None, detail=None):
    """Independent short transaction: a refused or failed action is recorded too and business data is not touched."""
    row = dict(audit_fields(actor), created_at=datetime.utcnow(), action=action[:40], result=str(result)[:40], order_id=order_id,
               target=(target or None) and target[:120], detail=(detail or None) and detail[:300])
    try:
        with _S.db.engine.begin() as c:
            c.execute(_S.Audit.__table__.insert().values(**row))
    except Exception:
        _S.app.logger.exception("audit log write failed")


# ------------------------------------------------------------------ session
def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _lookup():
    """The signed-in administrator for THIS request or None. Checked against the database on every request."""
    if ENV_KEY in request.environ:
        return request.environ[ENV_KEY]
    found = None
    token = session.get("admin_token")
    if isinstance(token, str) and token:
        U, T, now = _S.User, _S.Session, datetime.utcnow()
        h = _hash(token)
        row = _S.db.session.execute(
            sa.select(U.id, U.username, U.display_name, U.role, U.must_change_password, T.id.label("sid"), T.last_seen_at)
            .join(T, T.admin_id == U.id)
            .where(T.token_hash == h, T.revoked_at.is_(None), U.is_active.is_(True),
                   T.last_seen_at > now - IDLE, T.created_at > now - ABSOLUTE)).first()
        if row:
            found = SimpleNamespace(id=row.id, username=row.username, display_name=row.display_name, role=row.role,
                                    must_change=row.must_change_password, sid=row.sid, tag=h[:12])
            if now - row.last_seen_at > timedelta(seconds=60):
                with _S.db.engine.begin() as c:
                    c.execute(sa.update(T.__table__).where(T.__table__.c.id == row.sid).values(last_seen_at=now))
        else:
            session.pop("admin_token", None)
    request.environ[ENV_KEY] = found
    return found


def current_admin():
    return _lookup()


def is_admin():
    """True for a signed-in, active administrator who does not have to change a temporary password first."""
    a = _lookup()
    return bool(a and not a.must_change)


def start_session(user_id):
    """New random token; everything that was in the old cookie is dropped (session fixation)."""
    token, (ip, ua) = secrets.token_urlsafe(32), _client()
    _S.db.session.add(_S.Session(token_hash=_hash(token), admin_id=user_id, ip=ip, user_agent=ua))
    _S.db.session.commit()
    session.clear()
    session["admin_token"] = token
    request.environ.pop(ENV_KEY, None)


def revoke_sessions(user_id, keep_sid=None):
    """Within the caller's transaction."""
    T = _S.Session
    q = T.query.filter(T.admin_id == user_id, T.revoked_at.is_(None))
    if keep_sid is not None:
        q = q.filter(T.id != keep_sid)
    return q.update({T.revoked_at: datetime.utcnow()}, synchronize_session=False)


# ------------------------------------------------------------------ brute force
def _login_key(username):
    return hmac.new(_S.app.config["SECRET_KEY"].encode(), b"admin-login:" + username.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:32]


def begin_attempt(username):
    """-> attempt id, or None when limited. Counting and recording happen under one lock, before the password is looked at."""
    A, now, ip, key = _S.Attempt.__table__, datetime.utcnow(), _client()[0], _login_key(username)
    with _S.db.engine.begin() as c:
        if c.dialect.name == "postgresql":
            c.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOGIN_LOCK_KEY})
        c.execute(A.delete().where(A.c.created_at < now - timedelta(days=1)))

        def fails(*cond):
            return c.execute(sa.select(sa.func.count()).select_from(A).where(
                A.c.outcome == "fail", A.c.created_at > now - WINDOW, *cond)).scalar()
        if (fails(A.c.login_key == key, A.c.ip == ip) >= MAX_PAIR or fails(A.c.ip == ip) >= MAX_IP
                or fails(A.c.login_key == key) >= MAX_LOGIN):
            return None
        return c.execute(A.insert().values(created_at=now, login_key=key, ip=ip, outcome="fail").returning(A.c.id)).scalar()


def attempt_succeeded(attempt_id, username):
    A, ip, key = _S.Attempt.__table__, _client()[0], _login_key(username)
    with _S.db.engine.begin() as c:
        c.execute(A.update().where(A.c.login_key == key, A.c.ip == ip, A.c.outcome == "fail").values(outcome="cleared"))
        c.execute(A.update().where(A.c.id == attempt_id).values(outcome="ok"))


def reauthenticate(password):
    """Sensitive account actions ask for the actor's own password again. Same counter as the login form."""
    a = _lookup()
    attempt = begin_attempt(a.username)
    if attempt is None:
        return False
    stored = _S.db.session.execute(sa.select(_S.User.password_hash).where(_S.User.id == a.id)).scalar()
    if not _verify(stored, password):
        return False
    attempt_succeeded(attempt, a.username)
    return True


# ------------------------------------------------------------------ wiring
def _wants_json():
    return request.method not in ("GET", "HEAD") or "/api/" in request.path


def register(app, db, User, Session, Attempt, Audit, limiter):
    _S.db, _S.User, _S.Session, _S.Attempt, _S.Audit, _S.app = db, User, Session, Attempt, Audit, app
    PUBLIC = {"admin_login_page", "admin_logout"}
    PASSWORD_ONLY = {"admin_users.password_page", "admin_users.change_password"}
    SELF_AUDITED = ("admin_users.", "payments_admin.", "admin_login_page", "admin_logout", "legacy_resolution")

    @app.before_request
    def _admin_area_guard():
        """Deny by default: nothing under /admin is reachable without an active session, even if a new route forgets its check."""
        if not (request.path == "/admin" or request.path.startswith("/admin/")) or request.endpoint in PUBLIC:
            return None
        a = _lookup()
        if a is None:
            return (jsonify(error="Unauthorized"), 401) if _wants_json() else redirect(url_for("admin_login_page"))
        if a.must_change and request.endpoint not in PASSWORD_ONLY:
            return (jsonify(error="Спершу змініть тимчасовий пароль."), 403) if _wants_json() \
                else redirect(url_for("admin_users.password_page"))
        return None

    @app.after_request
    def _audit_admin_changes(resp):
        """Every state-changing request made by an administrator to an admin endpoint, with field NAMES only (no values, no PII)."""
        ep = request.endpoint or ""
        a = request.environ.get(ENV_KEY)
        if a and request.method not in ("GET", "HEAD", "OPTIONS") and not ep.startswith(SELF_AUDITED):
            data = request.get_json(silent=True) if request.is_json else None
            fields = ",".join(sorted(str(k)[:30] for k in data)) if isinstance(data, dict) else None
            args = request.view_args or {}
            audit(ep, f"http:{resp.status_code}", target=f"{request.method} {request.path}", order_id=args.get("order_id"),
                  detail=fields and "fields: " + fields)
        return resp

    @app.route("/admin/login", methods=["GET", "POST"])
    @limiter.limit("5 per minute", methods=["POST"])
    def admin_login_page():
        if request.method == "GET":
            return redirect(url_for("admin_dashboard")) if is_admin() else render_template("admin_login.html")
        if not User.query.filter_by(is_active=True).first():
            return render_template("admin_login.html", error="Вхід вимкнено: ще не створено жодного адміністратора "
                                   "(команда «flask admin create-owner»)."), 503
        username = (request.form.get("username") or "").strip().lower()[:100]
        attempt = begin_attempt(username)
        if attempt is None:
            return render_template("admin_login.html", error=GENERIC), 429
        user = User.query.filter_by(username=username).first()
        good = _verify(user.password_hash if user else None, request.form.get("password"))
        if not (good and user.is_active):
            audit("login", "blocked_account" if good else "failed", actor=user.username if user else "-")
            return render_template("admin_login.html", error=GENERIC), 401
        attempt_succeeded(attempt, username)
        user.last_login_at = datetime.utcnow()
        start_session(user.id)
        audit("login", "ok")
        return redirect(url_for("admin_users.password_page" if user.must_change_password else "admin_dashboard"))

    @app.route("/admin/logout", methods=["GET", "POST"])
    def admin_logout():
        a = _lookup()
        if request.method == "GET":              # a link or an <img> on another site must not be able to end the session
            return redirect(url_for("admin_dashboard" if a else "admin_login_page"))
        if a:
            audit("logout", "ok")
            Session.query.filter_by(id=a.sid).update({Session.revoked_at: datetime.utcnow()})
            db.session.commit()
        session.clear()
        request.environ[ENV_KEY] = None
        return redirect(url_for("admin_login_page"))

    bp = Blueprint("admin_users", __name__, url_prefix="/admin/users")

    def owner_only(fn):
        @wraps(fn)
        def wrapper(*args, **kw):
            a = _lookup()
            if not is_admin():
                return jsonify(error="Unauthorized"), 401
            if a.role != "owner":
                if request.method != "GET":
                    audit(request.endpoint.split(".")[-1], "refused:not_owner", target=request.path)
                return jsonify(error="Дія доступна лише власнику."), 403
            return fn(*args, **kw)
        return wrapper

    def payload():
        d = request.get_json(silent=True)
        return d if isinstance(d, dict) else {}

    def refuse(action, code, message, http, target=None):
        db.session.rollback()
        audit(action, "refused:" + code, target=target)
        return jsonify(error=message, code=code), http

    @bp.route("/")
    def page():
        return render_template("admin_users.html", me=_lookup())

    @bp.route("/password")
    def password_page():
        return render_template("admin_password.html", me=_lookup(), minimum=PASSWORD_MIN)

    @bp.route("/api/password", methods=["POST"])
    def change_password():
        a, d = _lookup(), payload()
        if not reauthenticate(d.get("current_password")):
            return refuse("password_change", "bad_password", "Поточний пароль невірний або спроби тимчасово обмежено.", 403)
        problem = password_problem(d.get("new_password"), a.username)
        if problem or d.get("new_password") == d.get("current_password"):
            return refuse("password_change", "weak", problem or "Новий пароль має відрізнятися.", 400)
        u = User.query.filter_by(id=a.id).with_for_update().first()
        u.password_hash, u.must_change_password, u.password_changed_at = hash_password(d["new_password"]), False, datetime.utcnow()
        revoke_sessions(u.id)
        db.session.flush()
        start_session(u.id)                       # every other device is signed out; this one gets a new token
        audit("password_change", "ok", target=u.username)
        return jsonify(success=True)

    @bp.route("/api/list")
    @owner_only
    def list_users():
        now = datetime.utcnow()
        live = dict(db.session.query(Session.admin_id, sa.func.count()).filter(
            Session.revoked_at.is_(None), Session.last_seen_at > now - IDLE, Session.created_at > now - ABSOLUTE).group_by(Session.admin_id))
        iso = lambda t: t.isoformat() if t else None
        return jsonify(users=[{"id": u.id, "username": u.username, "display_name": u.display_name, "role": u.role,
                               "is_active": u.is_active, "must_change_password": u.must_change_password, "sessions": live.get(u.id, 0),
                               "last_login_at": iso(u.last_login_at)} for u in User.query.order_by(User.id)])

    @bp.route("/api/audit")
    @owner_only
    def audit_list():
        rows = Audit.query.order_by(Audit.id.desc()).limit(100).all()
        return jsonify(entries=[{"at": r.created_at.isoformat(), "actor": r.actor, "ip": r.ip, "action": r.action, "result": r.result,
                                 "target": r.target or (f"замовлення {r.order_id}" if r.order_id else None), "detail": r.detail} for r in rows])

    @bp.route("/api/create", methods=["POST"])
    @owner_only
    def create_user():
        d = payload()
        name, role = str(d.get("username") or "").strip().lower(), d.get("role", "manager")
        safe = name if USERNAME_RE.fullmatch(name) else None
        if not reauthenticate(d.get("current_password")):
            return refuse("user_create", "bad_password", "Ваш пароль невірний або спроби тимчасово обмежено.", 403, safe)
        if not safe:
            return refuse("user_create", "username", "Логін: 3-20 символів, a-z, 0-9, крапка, дефіс, підкреслення.", 400)
        if role not in ("owner", "manager"):
            return refuse("user_create", "role", "Невідома роль.", 400, safe)
        problem = password_problem(d.get("new_password"), name)
        if problem:
            return refuse("user_create", "weak", problem, 400, safe)
        db.session.add(User(username=name, display_name=str(d.get("display_name") or "").strip()[:100] or None, role=role,
                            password_hash=hash_password(d["new_password"]), must_change_password=True))
        try:
            db.session.commit()
        except sa.exc.IntegrityError:
            return refuse("user_create", "exists", "Такий логін уже існує.", 409, safe)
        audit("user_create", "ok", target=name, detail="role: " + role)
        return jsonify(success=True)

    @bp.route("/api/<int:user_id>/<action>", methods=["POST"])
    @owner_only
    def act(user_id, action):
        if action not in ("block", "unblock", "signout", "reset-password", "make-owner", "make-manager"):
            return jsonify(error="Невідома дія"), 404
        a, d, name = _lookup(), payload(), "user_" + action.replace("-", "_")
        if action not in ("signout", "block") and not reauthenticate(d.get("current_password")):
            return refuse(name, "bad_password", "Ваш пароль невірний або спроби тимчасово обмежено.", 403, f"id {user_id}")
        # all rows locked in one order: two owners cannot block/demote each other at the same moment and leave no owner
        users = {u.id: u for u in User.query.order_by(User.id).with_for_update().populate_existing()}
        u = users.get(user_id)
        if u is None:
            return refuse(name, "not_found", "Користувача не знайдено.", 404, f"id {user_id}")
        if u.id == a.id and action != "signout":
            return refuse(name, "self", "Це не можна зробити з власним обліковим записом.", 409, u.username)
        me = users.get(a.id)
        if not me or not me.is_active or me.role != "owner":
            return refuse(name, "not_owner", "Ваші права змінилися.", 403, u.username)
        if action == "block":
            u.is_active = False
        elif action == "unblock":
            u.is_active = True
        elif action in ("make-owner", "make-manager"):
            u.role = action[5:]
        elif action == "reset-password":
            problem = password_problem(d.get("new_password"), u.username)
            if problem:
                return refuse(name, "weak", problem, 400, u.username)
            u.password_hash, u.must_change_password, u.password_changed_at = hash_password(d["new_password"]), True, datetime.utcnow()
        if action not in ("unblock", "make-owner"):
            revoke_sessions(u.id)
        target = u.username
        db.session.commit()
        audit(name, "ok", target=target)
        return jsonify(success=True)

    app.register_blueprint(bp)

    # -------------------------------------------------------------- command line (server access = proof of ownership)
    @app.cli.group("admin")
    def cli():
        """Administrator accounts."""

    def cli_audit(action, target):
        db.session.add(Audit(actor="cli", action=action, result="ok", target=target))

    def ask(username):
        pw = click.prompt("Пароль", hide_input=True, confirmation_prompt=True)
        problem = password_problem(pw, username)
        if problem:
            raise click.ClickException(problem)
        return pw

    @cli.command("create-owner")
    @click.argument("username")
    def create_owner(username):
        """Create an owner account. The password is asked for interactively and never printed."""
        username = username.strip().lower()
        if not USERNAME_RE.fullmatch(username):
            raise click.ClickException("Логін: 3-20 символів, a-z, 0-9, крапка, дефіс, підкреслення.")
        if User.query.filter_by(username=username).first():
            raise click.ClickException("Такий логін уже існує.")
        db.session.add(User(username=username, role="owner", password_hash=hash_password(ask(username))))
        cli_audit("user_create", username)
        db.session.commit()
        click.echo(f"Створено власника {username}.")

    @cli.command("reset-password")
    @click.argument("username")
    def cli_reset(username):
        """Recovery: new password, unblock, sign out everywhere, clear login limits."""
        u = User.query.filter_by(username=username.strip().lower()).first()
        if not u:
            raise click.ClickException("Користувача не знайдено.")
        u.password_hash, u.is_active, u.must_change_password = hash_password(ask(u.username)), True, False
        u.password_changed_at = datetime.utcnow()
        revoke_sessions(u.id)
        Attempt.query.filter_by(login_key=_login_key(u.username), outcome="fail").update({Attempt.outcome: "cleared"})
        cli_audit("user_reset_password", u.username)
        db.session.commit()
        click.echo(f"Пароль {u.username} змінено, усі сесії завершено.")

    @cli.command("list")
    def cli_list():
        for u in User.query.order_by(User.id):
            click.echo(f"{u.id}\t{u.username}\t{u.role}\t{'active' if u.is_active else 'blocked'}")
