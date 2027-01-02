import requests
import os
from flask import Flask, render_template, request, jsonify, redirect, url_for, session
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import base64
import hashlib
import secrets
import json
import urllib.parse
import re
import html as html_module
from sqlalchemy.exc import IntegrityError

# === TRANSLITERATION UTILITY ===
TRANSLIT_MAP = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'h', 'ґ': 'g',
    'д': 'd', 'е': 'e', 'є': 'ye', 'ж': 'zh', 'з': 'z',
    'и': 'y', 'і': 'i', 'ї': 'yi', 'й': 'y', 'к': 'k',
    'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o', 'п': 'p',
    'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f',
    'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'shch',
    'ь': '', 'ю': 'yu', 'я': 'ya', 'ъ': '',
}

def transliterate_to_slug(text):
    """Convert Ukrainian text to URL-safe slug."""
    text = text.lower().strip()
    result = []
    for char in text:
        if char in TRANSLIT_MAP:
            result.append(TRANSLIT_MAP[char])
        elif char.isascii() and (char.isalnum() or char == '-'):
            result.append(char)
        elif char == ' ' or char == '_':
            result.append('-')
    slug = '-'.join(filter(None, ''.join(result).split('-')))
    return slug

# === RICH DESCRIPTION PARSER ===
SECTION_ICONS = {
    'тканина': '🧵', 'матеріал': '🧵',
    'поради': '💡', 'стиль': '👔',
    'переваги': '⭐', 'бренд': '🏷️',
    'догляд': '🧼', 'розмір': '📏',
}

def render_rich_description(text):
    """Convert markdown-like description to structured HTML.

    Supports:
    - ## Section headers (with icons based on keyword mapping)
    - **bold text**
    - - bullet lists (lines starting with -)
    - Paragraph breaks (double newline)

    Escapes HTML entities in user text before applying formatting (XSS prevention).
    Returns styled placeholder when description is empty/None.
    """
    if not text or not text.strip():
        return '<div class="rich-description"><p class="rich-description__placeholder">Опис скоро буде додано</p></div>'

    # Escape HTML entities first for XSS prevention
    text = html_module.escape(text)

    lines = text.split('\n')
    html_parts = []
    current_list_items = []
    current_paragraph_lines = []

    def flush_paragraph():
        if current_paragraph_lines:
            para_text = ' '.join(current_paragraph_lines)
            # Apply bold formatting
            para_text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', para_text)
            html_parts.append(f'<p>{para_text}</p>')
            current_paragraph_lines.clear()

    def flush_list():
        if current_list_items:
            items_html = ''.join(f'<li>{item}</li>' for item in current_list_items)
            html_parts.append(f'<ul>{items_html}</ul>')
            current_list_items.clear()

    for line in lines:
        stripped = line.strip()

        # Empty line = paragraph break
        if not stripped:
            flush_list()
            flush_paragraph()
            continue

        # Section header: ## Title
        if stripped.startswith('## '):
            flush_list()
            flush_paragraph()
            title = stripped[3:].strip()
            # Find matching icon
            icon = ''
            title_lower = title.lower()
            for keyword, emoji in SECTION_ICONS.items():
                if keyword in title_lower:
                    icon = emoji + ' '
                    break
            html_parts.append(f'<h4 class="rich-description__heading">{icon}{title}</h4>')
            continue

        # Bullet list item: - text
        if stripped.startswith('- '):
            flush_paragraph()
            item_text = stripped[2:].strip()
            # Apply bold formatting
            item_text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', item_text)
            current_list_items.append(item_text)
            continue

        # Regular text line - accumulate for paragraph
        flush_list()
        current_paragraph_lines.append(stripped)

    # Flush remaining content
    flush_list()
    flush_paragraph()

    return '<div class="rich-description">' + ''.join(html_parts) + '</div>'

# Опціональні імпорти для безпеки (якщо встановлені)
try:
    from flask_wtf.csrf import CSRFProtect
    csrf_available = True
except ImportError:
    csrf_available = False
    print("Warning: Flask-WTF not installed. CSRF protection disabled.")

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    limiter_available = True
except ImportError:
    limiter_available = False
    print("Warning: Flask-Limiter not installed. Rate limiting disabled.")

app = Flask(__name__, template_folder='templates', static_folder='static', static_url_path='/static')


def _proxy_hops(environ=None):
    """How many reverse proxies in FRONT of the app we trust (env TRUSTED_PROXY_HOPS, 0-3, default 0 = trust none).
    Without this, behind a platform proxy every visitor shares the proxy's IP (one rate-limit bucket for the whole shop) and
    external URLs (LiqPay result_url/server_url) are built as http://. Never enable it without a real proxy: clients could then
    spoof X-Forwarded-For."""
    try:
        n = int((environ if environ is not None else os.environ).get("TRUSTED_PROXY_HOPS", "0"))
    except (TypeError, ValueError):
        n = 0
    return max(0, min(n, 3))


def _wrap_proxy(flask_app, hops):
    if hops:
        from werkzeug.middleware.proxy_fix import ProxyFix
        flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)
    return flask_app


_wrap_proxy(app, _proxy_hops())


def _default_limits(environ=None):
    """Global per-IP limits for routes WITHOUT their own limit (pages, catalog, cart checks). The former 50/hour + 200/day let one
    visitor (or, behind an untrusted proxy, ALL visitors) lock the shop out after 50 page views. Sensitive routes keep their
    own strict limits (admin login 5/min, checkout 10/min, order page 60/min ...). Override: RATELIMIT_DEFAULT="3000 per day;600 per hour"."""
    raw = (environ if environ is not None else os.environ).get("RATELIMIT_DEFAULT")
    parts = [x.strip() for x in (raw or "").split(";") if x.strip()]
    return parts or ["3000 per day", "600 per hour"]

# Register Jinja2 template filters
app.jinja_env.filters['render_rich_description'] = render_rich_description

def ensure_https(url):
    """Convert http:// URLs to https:// to prevent mixed content issues."""
    if url and isinstance(url, str):
        return url.replace('http://', 'https://')
    return url or ''

app.jinja_env.filters['ensure_https'] = ensure_https

if os.environ.get('DATABASE_URL'):
    app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL').replace('postgres://', 'postgresql://')
else:
    basedir = os.path.abspath(os.path.dirname(__file__))
    instance_path = os.path.join(basedir, 'instance')
    os.makedirs(instance_path, exist_ok=True)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{os.path.join(instance_path, "shop.db")}'

# APP_ENV: 'production' (default, fail-closed) | 'development' | 'testing'
APP_ENV = os.environ.get('APP_ENV', 'production').strip().lower()
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    if APP_ENV in ('development', 'testing'):
        import secrets as _secrets
        SECRET_KEY = _secrets.token_hex(32)
        print("WARNING: SECRET_KEY is not set; using a random per-process key (development only, sessions reset on restart).")
    else:
        raise RuntimeError("SECRET_KEY environment variable is required (APP_ENV=%s). "
                           "Generate one with: python -c \"import secrets;print(secrets.token_hex(32))\"" % APP_ENV)
app.config['SECRET_KEY'] = SECRET_KEY
app.config['UPLOAD_FOLDER'] = os.path.join(os.path.abspath(os.path.dirname(__file__)), 'static', 'uploads')
app.config['WTF_CSRF_ENABLED'] = csrf_available
app.config['WTF_CSRF_TIME_LIMIT'] = None
# Phase 2F: session cookie is never readable by scripts, never sent with cross-site POST/iframe/fetch, and outside local
# development/tests it is only ever sent over HTTPS (fail-closed: an unknown APP_ENV counts as production).
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  SESSION_COOKIE_SECURE=APP_ENV not in ('development', 'testing'))
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)
migrate = Migrate(app, db, directory=os.path.join(os.path.abspath(os.path.dirname(__file__)), 'migrations'))

# Ініціалізація CSRF якщо доступний
if csrf_available:
    csrf = CSRFProtect(app)
else:
    # Створюємо dummy csrf об'єкт
    class DummyCSRF:
        def exempt(self, func):
            return func
    csrf = DummyCSRF()

# Ініціалізація Rate Limiter якщо доступний
if limiter_available:
    limiter = Limiter(
        app=app,
        key_func=get_remote_address,
        default_limits=_default_limits(),
        storage_uri="memory://"
    )
else:
    # Створюємо dummy limiter об'єкт
    class DummyLimiter:
        def limit(self, *args, **kwargs):
            def decorator(func):
                return func
            return decorator
        def exempt(self, func):
            return func
    limiter = DummyLimiter()

# === MODELS ===
class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    # --- catalog phase 1 (all additive; legacy rows stay valid) ---
    parent_id = db.Column(db.Integer, db.ForeignKey('category.id', ondelete='RESTRICT'), nullable=True, index=True)
    slug = db.Column(db.String(120), nullable=True)
    name_key = db.Column(db.String(120), nullable=True)
    position = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('true'))
    size_scale_id = db.Column(db.Integer, db.ForeignKey('size_scale.id', ondelete='RESTRICT'), nullable=True)
    length_scale_id = db.Column(db.Integer, db.ForeignKey('size_scale.id', ondelete='RESTRICT'), nullable=True)
    products = db.relationship('Product', backref='category', lazy=True)
    children = db.relationship('Category', backref=db.backref('parent', remote_side=[id]),
                               order_by='Category.position', passive_deletes='all')
    size_scale = db.relationship('SizeScale', foreign_keys=[size_scale_id])
    length_scale = db.relationship('SizeScale', foreign_keys=[length_scale_id])

class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    sku = db.Column(db.String(100), nullable=True, index=True)
    original_name = db.Column(db.String(500), default='')
    description = db.Column(db.Text)
    price = db.Column(db.Float, nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=False)
    image_url = db.Column(db.String(500))
    images = db.Column(db.Text, default='')
    stock = db.Column(db.Integer, default=0)
    brand = db.Column(db.String(100), default='Clever')
    sizes = db.Column(db.String(200), default='XS,S,M,L,XL,XXL')
    gender = db.Column(db.String(20), default='унісекс')
    type = db.Column(db.String(50), default='інше')
    color = db.Column(db.String(100), default='')
    material = db.Column(db.String(200), default='')
    country = db.Column(db.String(100), default='')
    slug = db.Column(db.String(300), unique=True, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # --- catalog phase 1 (additive). `stock`, `sizes`, `brand`, `material`, `color` above stay untouched. ---
    brand_id = db.Column(db.Integer, db.ForeignKey('brand.id', ondelete='RESTRICT'), nullable=True, index=True)
    material_id = db.Column(db.Integer, db.ForeignKey('material.id', ondelete='RESTRICT'), nullable=True, index=True)
    legacy_stock = db.Column(db.Integer, nullable=True)   # frozen snapshot of `stock` taken by the migration
    legacy_sizes = db.Column(db.Text, nullable=True)      # frozen snapshot of `sizes` taken by the migration

    def generate_slug(self):
        """Generate URL slug from product name using Ukrainian transliteration."""
        base_slug = transliterate_to_slug(self.name)
        if not base_slug:
            base_slug = f'product-{self.id}'
        return base_slug

    # ---- catalog phase 2B: gallery- and variant-aware accessors (legacy fields stay the fallback) ----
    def gallery_urls(self):
        return [i.url for i in sorted(self.gallery, key=lambda i: (not i.is_primary, i.position, i.id))]

    @property
    def main_image(self):
        g = self.gallery_urls()
        return g[0] if g else (self.image_url or '')

    @property
    def managed(self):
        return bool(self.variants)

    @property
    def availability(self):
        from catalog.storefront import availability
        return availability(self)

    @property
    def is_available(self):
        return self.availability['state'] != 'out'

    @property
    def card_sizes(self):
        """[(label, in_stock)] for the product card. Variants: distinct sizes; legacy: parsed `sizes` field."""
        if self.variants:
            seen = {}
            for v in sorted([v for v in self.variants if v.is_active], key=lambda v: ((v.size_value.position if v.size_value else 0), v.id)):
                label = v.size_value.label if v.size_value else ''
                if label:
                    seen[label] = seen.get(label, False) or v.stock > 0
            return list(seen.items())
        return self.get_sizes_with_stock() if (self.stock or 0) > 0 else [(s, False) for s, _ in self.get_sizes_with_stock()]

    def get_images(self):
        g = self.gallery_urls()
        if g:
            return g
        imgs = []
        if self.image_url:
            imgs.append(self.image_url)
        if self.images:
            imgs.extend([i.strip() for i in self.images.split(',') if i.strip()])
        return imgs

    def get_sizes_with_stock(self):
        """Parse sizes field into list of (size, in_stock) tuples.
        Supports both 'XS,S,M' (all in stock) and 'XS:1,S:0,M:1' formats."""
        result = []
        if not self.sizes:
            return result
        for part in self.sizes.split(','):
            part = part.strip()
            if not part:
                continue
            if ':' in part:
                size, stock = part.split(':', 1)
                result.append((size.strip(), stock.strip() == '1'))
            else:
                result.append((part, True))
        return result

from catalog.models import define_models, attach_category_indexes  # noqa: E402
catalog_models = define_models(db, Category, Product)
attach_category_indexes(Category)
SizeScale, SizeValue = catalog_models.SizeScale, catalog_models.SizeValue
Brand, Color, Material = catalog_models.Brand, catalog_models.Color, catalog_models.Material
ProductVariant, ProductImage = catalog_models.ProductVariant, catalog_models.ProductImage

class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_name = db.Column(db.String(200), nullable=False)
    customer_phone = db.Column(db.String(20), nullable=False)
    customer_email = db.Column(db.String(200))
    delivery = db.Column(db.String(500), default='')
    items = db.Column(db.Text, nullable=False)
    total_price = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(50), default='нове')
    payment_status = db.Column(db.String(50), default='pending')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Phase 2D (additive, all nullable): how the customer chose to pay, and the payment / stock-reservation state machine
    payment_method = db.Column(db.String(20))            # 'online' | 'cod' | NULL (orders created before 2D)
    stock_state = db.Column(db.String(20))               # 'reserved' | 'released' | NULL (legacy: derived from status)
    reserved_until = db.Column(db.DateTime)              # end of the payment window (online orders only)
    paid_at = db.Column(db.DateTime)
    liqpay_payment_id = db.Column(db.String(64))
    payment_note = db.Column(db.String(300))
    # Phase 2E: SHA-256 of the customer's order-page token (the token itself is never stored). NULL = no public page.
    access_token_hash = db.Column(db.String(64), unique=True, index=True)


class PaymentEvent(db.Model):
    """Audit log + idempotency key of every processed LiqPay notification (and expiry release)."""
    __tablename__ = 'payment_event'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id', ondelete='RESTRICT'), nullable=False, index=True)
    liqpay_payment_id = db.Column(db.String(64), nullable=False)
    event_status = db.Column(db.String(30), nullable=False)
    amount = db.Column(db.Float)
    currency = db.Column(db.String(8))
    outcome = db.Column(db.String(40), nullable=False)
    source = db.Column(db.String(20), nullable=False, default='callback')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('order_id', 'liqpay_payment_id', 'event_status', name='uq_payment_event_once'),)


class AdminAuditLog(db.Model):
    """Append-only record of sensitive administrator actions (no customer personal data, no secrets)."""
    __tablename__ = 'admin_audit_log'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    actor = db.Column(db.String(20), nullable=False, default='admin')     # administrator login ('admin' = the shared login used before 2F)
    admin_id = db.Column(db.Integer)                                     # plain integer (no FK): the log must outlive accounts
    target = db.Column(db.String(120))
    session_tag = db.Column(db.String(12))
    ip = db.Column(db.String(45))
    user_agent = db.Column(db.String(120))
    action = db.Column(db.String(40), nullable=False)
    order_id = db.Column(db.Integer, index=True)                          # plain integer (no FK): the log must outlive orders
    result = db.Column(db.String(40), nullable=False)
    detail = db.Column(db.String(300))


from admin_accounts import define_models as _define_admin_models, is_admin  # noqa: E402
AdminUser, AdminSession, AdminLoginAttempt = _define_admin_models(db)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(200), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    name = db.Column(db.String(200))
    phone = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Review(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    customer_name = db.Column(db.String(200), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text)
    photo_url = db.Column(db.String(500))
    verified = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class BlogPost(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(300), nullable=False)
    slug = db.Column(db.String(300), unique=True, nullable=False)
    content = db.Column(db.Text, nullable=False)
    excerpt = db.Column(db.Text)
    image_url = db.Column(db.String(500))
    author = db.Column(db.String(200), default='Clever Team')
    views = db.Column(db.Integer, default=0)
    published = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class EmailSubscriber(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(200), unique=True, nullable=False)
    source = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class PromoCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False)
    discount_type = db.Column(db.String(20), nullable=False)  # 'percent' or 'fixed'
    discount_value = db.Column(db.Float, nullable=False)
    min_order_amount = db.Column(db.Float, default=0)
    max_uses = db.Column(db.Integer, default=0)  # 0 = unlimited
    current_uses = db.Column(db.Integer, default=0)
    valid_from = db.Column(db.DateTime, default=datetime.utcnow)
    valid_until = db.Column(db.DateTime)
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    def is_valid(self, order_amount=0):
        now = datetime.utcnow()
        if not self.active:
            return False, "Промокод неактивний"
        if self.valid_from and now < self.valid_from:
            return False, "Промокод ще не активний"
        if self.valid_until and now > self.valid_until:
            return False, "Промокод прострочений"
        if self.max_uses > 0 and self.current_uses >= self.max_uses:
            return False, "Промокод вичерпано"
        if order_amount < self.min_order_amount:
            return False, f"Мінімальна сума замовлення {self.min_order_amount} грн"
        return True, "OK"
    
    def calculate_discount(self, order_amount):
        if self.discount_type == 'percent':
            return order_amount * (self.discount_value / 100)
        else:  # fixed
            return min(self.discount_value, order_amount)

class UserBonus(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    points = db.Column(db.Integer, default=0)
    total_earned = db.Column(db.Integer, default=0)
    total_spent = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class NotificationSubscriber(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    size = db.Column(db.String(20), nullable=False)
    contact_type = db.Column(db.String(10), nullable=False)  # 'email' or 'phone'
    contact_value = db.Column(db.String(200), nullable=False)
    notified = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

# === LIQPAY INTEGRATION ===
import payments  # noqa: E402  (Phase 2D: LiqPay keys come only from the environment; there is no fallback)

# === AUTO-FIX SHOE SIZES ON STARTUP ===
def fix_shoe_sizes():
    """Fix products of type 'кросівки' that still have clothing sizes."""
    try:
        shoes = Product.query.filter_by(type='кросівки').filter(~Product.variants.any()).all()   # never overwrite variant-managed products
        clothing_sizes = {'XS', 'S', 'M', 'L', 'XL', 'XXL'}
        changed = 0
        for p in shoes:
            parts = [s.strip() for s in (p.sizes or '').split(',')]
            if any(s in clothing_sizes for s in parts):
                if p.gender == 'жіночий':
                    p.sizes = '36,37,38,39,40,41'
                elif p.gender == 'чоловічий':
                    p.sizes = '40,41,42,43,44,45,46'
                else:
                    p.sizes = '36,37,38,39,40,41,42,43,44,45,46'
                changed += 1
        if changed:
            db.session.commit()
    except Exception:
        pass

_shoe_sizes_fixed = False
_slugs_generated = False

@app.before_request
def _run_fix_once():
    global _shoe_sizes_fixed, _slugs_generated
    if not _shoe_sizes_fixed:
        _shoe_sizes_fixed = True
        fix_shoe_sizes()
        # Auto-add new columns if they don't exist (safe migration)
        try:
            from sqlalchemy import text
            for col_name, col_type in [('sku', 'VARCHAR(100)'), ('color', 'VARCHAR(100)'), ('material', 'VARCHAR(200)'), ('country', 'VARCHAR(100)'), ('original_name', 'VARCHAR(500)')]:
                try:
                    db.session.execute(text(f"SELECT {col_name} FROM product LIMIT 1"))
                    db.session.rollback()
                except Exception:
                    db.session.rollback()
                    try:
                        db.session.execute(text(f"ALTER TABLE product ADD COLUMN {col_name} {col_type} DEFAULT ''"))
                        db.session.commit()
                        print(f"  Added column: {col_name}")
                    except Exception as e2:
                        db.session.rollback()
                        print(f"  Column {col_name} skip: {e2}")
        except Exception as e:
            db.session.rollback()
            print(f"Migration check: {e}")
    if not _slugs_generated:
        _slugs_generated = True
        try:
            # Check if slug column exists first
            from sqlalchemy import text
            try:
                db.session.execute(text("SELECT slug FROM product LIMIT 1"))
                db.session.rollback()  # Clean up the test query
            except Exception:
                db.session.rollback()
                print("Slug column not ready yet, skipping slug generation")
                return
            
            products_without_slug = Product.query.filter(
                (Product.slug == None) | (Product.slug == '')
            ).all()
            for prod in products_without_slug:
                base_slug = prod.generate_slug()
                slug = base_slug
                # Handle duplicates by appending -id
                existing = Product.query.filter(Product.slug == slug, Product.id != prod.id).first()
                if existing:
                    slug = f'{base_slug}-{prod.id}'
                prod.slug = slug
            if products_without_slug:
                db.session.commit()
                print(f"✅ Generated slugs for {len(products_without_slug)} products")
        except Exception as e:
            print(f"Error generating slugs: {e}")
            db.session.rollback()

# Security headers
@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    if request.path.startswith(('/order/', '/thank-you/', '/payment/result/', '/admin', '/account', '/api/csrf-token')):
        # order pages carry personal data / secrets: never cached, never sent as a referrer, never indexed
        response.headers['Cache-Control'] = 'no-store, private, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        # 'same-origin' also never leaves this site. It is used where the page itself sends POST requests: over HTTPS the CSRF
        # check additionally requires a same-origin Referer, which 'no-referrer' would suppress. URLs with a token get none at all.
        keeps_referer = request.path.startswith(('/admin', '/account')) or request.path == '/order/confirmation'
        response.headers['Referrer-Policy'] = 'same-origin' if keeps_referer else 'no-referrer'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    # Cache-Control for static assets
    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=2592000'  # 30 days
    # CSP - дозволяємо тільки наші ресурси та необхідні зовнішні
    csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://www.googletagmanager.com https://connect.facebook.net https://www.liqpay.ua; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data: https: http:; "
        "connect-src 'self' https://api.novaposhta.ua https://www.liqpay.ua; "
        "frame-src 'self' https://www.liqpay.ua; "
        "frame-ancestors 'self'; base-uri 'self'; object-src 'none'"
    )
    response.headers['Content-Security-Policy'] = csp
    return response

# Database error handler
@app.teardown_appcontext
def shutdown_session(exception=None):
    if exception:
        db.session.rollback()
    db.session.remove()

# === CONTEXT PROCESSOR ===
def _static_revision():
    """Short hash of the V3 css/js: the ?v= of their URLs changes exactly when a file changes, so the 30-day cache never serves old code."""
    import hashlib
    h = hashlib.sha256()
    base = os.path.join(app.static_folder, 'v3')
    for folder in (base, os.path.join(base, 'js')):
        for name in sorted(os.listdir(folder)):
            if name.endswith(('.css', '.js')):
                with open(os.path.join(folder, name), 'rb') as fh:
                    h.update(fh.read())
    return h.hexdigest()[:10]


_V3_REV = _static_revision()


@app.context_processor
def inject_manager_status():
    """Values every storefront page needs."""
    import storefront_ui
    return {
        'garment_kind': storefront_ui.garment_kind, 'quick_sizes': storefront_ui.quick_sizes, 'brand_name': storefront_ui.brand_name,
        'v3_rev': _V3_REV, 'current_year': datetime.utcnow().year,
        'nav_categories': lambda: storefront_ui.nav_categories(catalog_ns),
        'manager_online': os.environ.get('MANAGER_ONLINE', 'false').lower() == 'true'
    }

# === BRANDS LIST ===
BRANDS_LIST = [
    {"name": "Massimo Dutti", "slug": "massimo-dutti"},
    {"name": "Calvin Klein", "slug": "calvin-klein"},
    {"name": "Tommy Hilfiger", "slug": "tommy-hilfiger"},
    {"name": "Polo Ralph Lauren", "slug": "polo-ralph-lauren"},
    {"name": "Karl Lagerfeld", "slug": "karl-lagerfeld"},
    {"name": "Premiata", "slug": "premiata"},
    {"name": "Armani Exchange", "slug": "armani-exchange"},
    {"name": "Boss", "slug": "boss"},
    {"name": "Levi's", "slug": "levis"},
    {"name": "Diesel", "slug": "diesel"},
    {"name": "Lacoste", "slug": "lacoste"},
    {"name": "Mango", "slug": "mango"},
    {"name": "Victoria's Secret", "slug": "victorias-secret"},
    {"name": "Michael Kors", "slug": "michael-kors"},
]

# === TEAM MEMBERS ===
DEFAULT_TEAM = [
    {"name": "Марк", "role": "Засновник", "photo": ""},
    {"name": "Анна", "role": "Менеджер", "photo": ""},
]

def get_team_members():
    """Get team members from env var or use default."""
    raw = os.environ.get('TEAM_MEMBERS')
    if raw:
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
    return DEFAULT_TEAM

# === SEO META DESCRIPTIONS ===
def get_catalog_meta_description(gender):
    """Generate unique meta description for catalog pages.

    Returns a string ≤160 chars containing store name,
    gender-specific keywords, brand names, and CTA.
    """
    if gender == 'men':
        return "Чоловічий одяг від Calvin Klein, Tommy Hilfiger, Boss, Massimo Dutti. Clever Shop — 100% оригінал з Європи. Доставка 1-2 дні. Замовляйте зараз!"
    elif gender == 'women':
        return "Жіночий одяг від Calvin Klein, Mango, Michael Kors, Victoria's Secret. Clever Shop — оригінал з Європи та США. Доставка 1-2 дні. Замовляйте!"
    else:
        return "Оригінальний брендовий одяг для чоловіків та жінок. Clever Shop — Calvin Klein, Tommy Hilfiger, Boss та інші. Доставка по Україні 1-2 дні."

# === ROUTES ===
def _render_catalog(force_category=None, force_brand=None):
    from catalog import storefront as sf
    args = request.args
    if force_category or force_brand:
        from werkzeug.datastructures import MultiDict
        args = MultiDict(request.args)
        if force_category:
            args['category'] = force_category
        if force_brand:
            args.setlist('brand', [force_brand])
    res = sf.query_catalog(catalog_ns, args)
    f = res['filters']
    facets = sf.facets(catalog_ns)
    fixed = {'category'} if force_category else ({'brand'} if force_brand else set())
    f['active_count'] = sum(1 for k in ('brand', 'size', 'color', 'material', 'category', 'availability', 'price_min', 'price_max') if f[k] and k not in fixed)
    gender = f['gender'] if f['gender'] in ('men', 'women') else ''

    def catalog_url(**over):
        from urllib.parse import urlencode
        q = []
        base = dict(q=f['q'], category='' if force_category else f['category'], brand='' if force_brand else ','.join(f['brand']), size=','.join(f['size']), color=','.join(f['color']),
                    material=','.join(f['material']), gender=f['gender'], availability=f['availability'],
                    price_min=f['price_min'], price_max=f['price_max'], sort=(f['sort'] if f['sort'] != 'newest' else ''), page=res['page'])
        base.update(over)
        if 'page' not in over:
            base['page'] = ''
        for k, v in base.items():
            if v not in (None, '', 0):
                q.append((k, v))
        return (request.path if request.path != '/' else '/catalog') + ('?' + urlencode(q) if q else '')

    active_brand = next((b['name'] for b in facets['brands'] if [b['slug']] == f['brand']), None) if len(f['brand']) == 1 else None
    return render_template('catalog.html', products=res['products'], page=res['page'], total_pages=res['pages'], total=res['total'],
        gender=gender, per_page=res['per_page'], f=f, facets=facets, catalog_url=catalog_url, active_category=res['category'],
        active_brand=active_brand, fixed='category' if force_category else ('brand' if force_brand else ''),
        catalog_meta=get_catalog_meta_description(gender))

CATALOG_ARGS = ('q', 'category', 'brand', 'size', 'color', 'material', 'gender', 'availability', 'price_min', 'price_max', 'sort', 'page')

@app.route('/')
def index():
    if any(request.args.get(k) for k in CATALOG_ARGS):      # links from before V3 (/?gender=men, /?brand=...) keep working
        return _render_catalog()
    import storefront_ui
    return render_template('home.html', h=storefront_ui.home_data(catalog_ns, BRANDS_LIST))

@app.route('/catalog')
def catalog():
    return _render_catalog()

@app.route('/api/cards')
@limiter.limit("60 per minute")
def product_cards():
    """Ready-made product cards (wishlist, recently viewed): same markup, current prices and stock. At most 24 ids, order kept."""
    ids = [int(x) for x in (request.args.get('ids') or '').split(',')[:24] if x.strip().isdigit() and len(x) < 10]
    found = {p.id: p for p in Product.query.filter(Product.id.in_(ids))} if ids else {}
    return render_template('_cards.html', products=[found[i] for i in dict.fromkeys(ids) if i in found])

@app.route('/c/<slug>')
def catalog_category(slug):
    if not Category.query.filter_by(slug=slug).first():
        return render_template('404.html'), 404
    return _render_catalog(force_category=slug)

@app.route('/brand/<slug>')
def catalog_brand(slug):
    return _render_catalog(force_brand=slug)

@app.route('/category/<int:category_id>')
def category(category_id):
    cat = Category.query.get_or_404(category_id)
    if cat.slug:
        return redirect(url_for('catalog_category', slug=cat.slug), code=301)
    return redirect(url_for('index'), code=301)

@app.route('/brands')
def brands():
    import storefront_ui
    return render_template('brands.html', h=storefront_ui.home_data(catalog_ns, BRANDS_LIST))

@app.route('/about')
def about():
    return render_template('about.html', team_members=get_team_members())

@app.route('/contacts')
def contacts():
    return render_template('contacts.html')

def _sf_variants(prod):
    from catalog.storefront import variants_payload
    return variants_payload(prod) if prod.managed else []

@app.route('/product/<path:slug_or_id>')
def product(slug_or_id):
    if slug_or_id.isdigit() and len(slug_or_id) < 10:
        prod = Product.query.get_or_404(int(slug_or_id))
        if prod.slug and prod.slug != slug_or_id:
            return redirect(url_for('product', slug_or_id=prod.slug), code=301)
    else:
        prod = Product.query.filter_by(slug=slug_or_id).first_or_404()
    from sqlalchemy import func as sa_func
    review_count, avg = db.session.query(sa_func.count(Review.id), sa_func.avg(Review.rating)).filter(Review.product_id == prod.id).one()
    related = [p for p in Product.query.filter(Product.id != prod.id, Product.brand == prod.brand)
               .order_by((Product.category_id == prod.category_id).desc(), Product.id.desc()).limit(16) if p.is_available][:4]
    return render_template('product.html', product=prod, related=related, review_count=review_count or 0,
                           avg_rating=float(avg or 0), variants=_sf_variants(prod))

@app.route('/wishlist')
def wishlist():
    return render_template('wishlist.html')

@app.route('/delivery')
def delivery_page():
    return render_template('delivery.html')

@app.route('/returns')
def returns_page():
    return render_template('returns.html')

@app.route('/oferta')
def oferta_page():
    return render_template('oferta.html')

@app.route('/privacy')
def privacy_page():
    return render_template('privacy.html')

def _notify_telegram(order_id, name, phone, total, items, delivery, payment_status='очікується'):
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not token:
        print("⚠️ TELEGRAM_BOT_TOKEN not set, notifications disabled")
        return
    chat_id = os.environ.get('TELEGRAM_CHAT_ID')      # no fallback in code: customer data must never go to a chat the owner did not choose
    if not chat_id:
        print("⚠️ TELEGRAM_CHAT_ID not set, notifications disabled")
        return

    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            try:
                import ast
                items = ast.literal_eval(items)
            except Exception:
                items = []
    items = [i for i in (items or []) if isinstance(i, dict)]
    items_text = "\n".join([f"  • {' · '.join(str(x) for x in (item.get('name', 'Товар'), item.get('color'), item.get('size')) if x)} (×{item.get('quantity', 1)}) - {item.get('price', 0) * item.get('quantity', 1)} грн" for item in items])
    
    # Визначаємо емодзі та текст статусу оплати
    if payment_status == 'paid' or payment_status == 'оплачено':
        payment_emoji = '✅'
        payment_text = 'ОПЛАЧЕНО'
    else:
        payment_emoji = '⏳'
        payment_text = 'ОЧІКУЄТЬСЯ ОПЛАТА'
    
    text = f"""🌐 clevershop.vn.ua
━━━━━━━━━━━━━━━━━━━━
🛒 Нове замовлення #{order_id}

👤 Клієнт: {name}
📞 Телефон: {phone}
🚚 Доставка: {delivery}

📦 Товари:
{items_text}

💰 Сума: {total} грн
{payment_emoji} Оплата: {payment_text}
━━━━━━━━━━━━━━━━━━━━"""
    
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat_id, "text": text}, timeout=10)
    except requests.RequestException as e:
        print(f"⚠️ Telegram notification for order {order_id} failed: {type(e).__name__}")      # the text of the error would contain the token

def _alert_admin(text):
    """Short plain message to the shop Telegram chat (payment conflicts etc.). Never raises, never logs secrets."""
    token, chat_id = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat_id or not text:      # no hardcoded fallback chat: without both variables nothing is sent
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat_id, "text": text}, timeout=10)
    except Exception:
        pass


def _after_payment(order, result):
    """Notifications for a committed payment result (called after commit, so a Telegram failure can't undo state)."""
    if result.notify:
        _notify_telegram(order.id, order.customer_name, order.customer_phone, order.total_price, order.items, order.delivery, 'paid')
    if result.alert:
        _alert_admin(result.alert)


@app.route('/api/quick-order', methods=['POST'])
@limiter.limit("10 per minute")
def quick_order():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Невірний формат запиту'}), 400

    name = (data.get('name') or '').strip()
    phone = (data.get('phone') or '').strip()
    product_id = data.get('product_id')
    size = data.get('size', '')

    # Validate name
    if not name:
        return jsonify({'error': "Ім'я обов'язкове"}), 400

    # Validate phone: +380 followed by 9 digits
    if not re.match(r'^\+380\d{9}$', phone):
        return jsonify({'error': 'Невірний формат телефону. Використовуйте +380XXXXXXXXX'}), 400

    # Validate product (variant-aware: the same server-side rules as /checkout)
    prod = Product.query.get(product_id)
    if not prod:
        return jsonify({'error': 'Товар не знайдено'}), 404
    import order_tokens
    _token, access_hash, repeatable = order_tokens.token_for_request(
        app.secret_key, data.get('request_id'), ['quick', name, phone, prod.id, data.get('variant_id'), size])   # this token is never shown

    def repeated():     # the same submission already created an order: answer with that order, take no stock again
        found = Order.query.filter_by(access_token_hash=access_hash).first() if repeatable else None
        return jsonify({'success': True, 'order_id': found.id, 'repeated': True}) if found else None

    answer = repeated()
    if answer:
        return answer
    lines, error = _build_order_lines([{'id': prod.id, 'variant_id': data.get('variant_id'), 'size': size, 'quantity': 1}])
    if error:
        return repeated() or (jsonify({'error': error}), 400)
    total_q = round(sum(l['price'] * l['quantity'] for l in lines), 2)
    from catalog.storefront import reserve_stock, takes_stock, StockError
    order = Order(access_token_hash=access_hash, customer_name=name, customer_phone=phone, customer_email='', delivery='Швидке замовлення - уточнити',
                  items=json.dumps(lines, ensure_ascii=False), total_price=total_q, status='нове',
                  payment_method='cod', stock_state=('reserved' if takes_stock(lines) else None))
    try:
        reserve_stock(db, catalog_ns, lines)
        db.session.add(order)
        db.session.commit()
    except (StockError, IntegrityError) as e:
        db.session.rollback()       # a simultaneous twin of this request lost the race: its stock is returned by the rollback
        answer = repeated()
        if answer:
            return answer
        if not isinstance(e, StockError):
            raise
        return jsonify({'error': e.message, 'code': 'stock_changed'}), 409

    try:
        _notify_telegram(order.id, name, phone, total_q, lines, 'Швидке замовлення - уточнити', 'очікується')
    except Exception:
        pass

    return jsonify({'success': True, 'order_id': order.id})

MAX_LINE_QTY = 10


def _normalize_ua_phone(raw):
    """Accepts '+380 50 123 45 67', '0501234567', '380501234567'. Returns '+380XXXXXXXXX' or None."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if len(digits) == 10 and digits.startswith('0'):
        digits = '38' + digits
    if len(digits) == 12 and digits.startswith('380'):
        return '+' + digits
    return None


def _build_order_lines(raw_items):
    """Lines are built ONLY from the database (variant- and legacy-aware). Client prices/totals are ignored."""
    from catalog.storefront import build_lines
    return build_lines(catalog_ns, raw_items)


@app.route('/api/cart/validate', methods=['POST'])
@limiter.limit("60 per minute")
def cart_validate():
    """Read-only: returns the server's view of the cart (real prices, availability). Never trusts client numbers."""
    data = request.get_json(silent=True)
    items = data.get('items') if isinstance(data, dict) else None
    lines, error = _build_order_lines(items)
    if error:
        return jsonify({'ok': False, 'error': error}), 200
    return jsonify({'ok': True, 'lines': lines, 'total': round(sum(l['price'] * l['quantity'] for l in lines), 2)})


@app.route('/checkout', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])   # only order submissions count; opening the page used to eat this limit (429 seen in the 2E browser run)
def checkout():
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Некоректний запит'}), 400

        name = str(data.get('name') or '').strip()[:200]
        phone = _normalize_ua_phone(data.get('phone'))
        if not name:
            return jsonify({'error': "Вкажіть ім'я"}), 400
        if not phone:
            return jsonify({'error': 'Вкажіть коректний номер телефону (+380XXXXXXXXX)'}), 400
        email = str(data.get('email') or '').strip()[:200]
        delivery = str(data.get('delivery') or '').strip()[:500]

        # Позиції та ціни — лише з бази даних; total/price від клієнта ігноруються
        payment_method = str(data.get('payment_method') or 'cod').strip().lower()
        if payment_method not in ('online', 'cod'):
            return jsonify({'error': 'Невідомий спосіб оплати'}), 400
        if payment_method == 'online' and not payments.is_configured():
            # refuse BEFORE any order/stock reservation exists
            return jsonify({'error': 'Онлайн-оплата тимчасово недоступна. Оберіть оплату при отриманні або спробуйте пізніше.',
                            'code': 'payment_unavailable'}), 503

        import order_tokens
        access_token, access_hash, repeatable = order_tokens.token_for_request(
            app.secret_key, data.get('request_id'),
            [name, phone, email, delivery, payment_method, data.get('promo_code'), data.get('items')])

        def repeated():
            """The same submission already created an order (double click, retry after a lost answer): return that order."""
            found = Order.query.filter_by(access_token_hash=access_hash).first() if repeatable else None
            if found is None:
                return None
            full = sum(l['price'] * l['quantity'] for l in json.loads(found.items))
            reply = {'success': True, 'order_id': found.id, 'redirect': url_for('order_access', token=access_token), 'repeated': True,
                     'discount': round(full - found.total_price, 2), 'promo_code': data.get('promo_code') or None}
            if (found.payment_method == 'online' and found.payment_status in (payments.PENDING, payments.FAILED) and found.status == 'нове'
                    and found.reserved_until and found.reserved_until > datetime.utcnow()):
                reply.update(payment_required=True, payment_data=payments.build_checkout(
                    found, result_url=url_for('order_access', token=access_token, _external=True),
                    server_url=url_for('payment_callback', order_id=found.id, _external=True), expired_at=found.reserved_until))
            return jsonify(reply)

        answer = repeated()
        if answer:
            return answer
        lines, error = _build_order_lines(data.get('items'))
        if error:
            return repeated() or (jsonify({'error': error}), 400)
        total = round(sum(l['price'] * l['quantity'] for l in lines), 2)
        discount = 0
        promo_code = None

        # Apply promo code if provided (на серверний підсумок)
        if data.get('promo_code'):
            # row lock: two shoppers cannot both use the last use of a limited code
            promo = PromoCode.query.filter_by(code=str(data['promo_code']).strip().upper()).with_for_update().first()
            if promo:
                is_valid, message = promo.is_valid(total)
                if is_valid:
                    discount = promo.calculate_discount(total)
                    total = round(total - discount, 2)
                    promo_code = promo.code
                    promo.current_uses += 1
                else:
                    return repeated() or (jsonify({'error': message}), 400)

        from catalog.storefront import reserve_stock, takes_stock, StockError
        order = Order(
            access_token_hash=access_hash,
            customer_name=name,
            customer_phone=phone,
            customer_email=email,
            delivery=delivery,
            items=json.dumps(lines, ensure_ascii=False),
            total_price=total,
            status='нове',
            payment_method=payment_method,
            stock_state=('reserved' if takes_stock(lines) else None),
            reserved_until=(datetime.utcnow() + timedelta(minutes=payments.reserve_minutes()) if payment_method == 'online' else None),
        )
        try:
            reserve_stock(db, catalog_ns, lines)        # atomic: stock >= qty inside the UPDATE
            db.session.add(order)
            db.session.commit()                         # order + stock + promo counter commit together
        except (StockError, IntegrityError) as e:
            db.session.rollback()
            answer = repeated()                         # a simultaneous twin of this request created the order first
            if answer:
                return answer
            if not isinstance(e, StockError):
                raise
            return jsonify({'error': e.message, 'code': 'stock_changed'}), 409

        # Award bonus points if user is logged in
        if session.get('user_id'):
            user_bonus = UserBonus.query.filter_by(user_id=session['user_id']).first()
            if not user_bonus:
                user_bonus = UserBonus(user_id=session['user_id'])
                db.session.add(user_bonus)
            
            # Award 1 point per 100 UAH spent
            points_earned = int(total / 100)
            user_bonus.points += points_earned
            user_bonus.total_earned += points_earned
            db.session.commit()
        
        # Check payment method
        if payment_method == 'online':
            payment_data = payments.build_checkout(
                order,
                result_url=url_for('order_access', token=access_token, _external=True),
                server_url=url_for('payment_callback', order_id=order.id, _external=True),
                expired_at=order.reserved_until)
            return jsonify({
                "success": True,
                "order_id": order.id,
                "payment_required": True,
                "payment_data": payment_data,
                "redirect": url_for('order_access', token=access_token),
                "discount": discount,
                "promo_code": promo_code
            })
        else:
            # Якщо не онлайн (не повинно статися, але на всяк випадок)
            _notify_telegram(order.id, name, phone, total, lines, delivery, 'очікується')
            return jsonify({
                "success": True, 
                "order_id": order.id,
                "redirect": url_for('order_access', token=access_token),
                "discount": discount,
                "promo_code": promo_code
            })
    return render_template('checkout.html', online_enabled=payments.is_configured())

@app.route('/payment/callback/<int:order_id>', methods=['POST'])
@csrf.exempt   # narrow exception: this endpoint is authenticated by LiqPay's cryptographic signature, not by a browser session
@limiter.limit("300 per minute")
def payment_callback(order_id):
    """LiqPay server-to-server notification. HTTP 200 = "received, stop retrying"; 400 = not authentic; 5xx/503 = retry later."""
    creds = payments.credentials()
    if not creds:
        app.logger.error('LiqPay callback received but LiqPay keys are not configured')
        return jsonify({'status': 'unavailable'}), 503
    data = request.form.get('data')
    signature = request.form.get('signature')
    if not payments.verify_signature(data, signature, creds[1]):
        app.logger.warning('LiqPay callback with invalid signature for order %s', order_id)
        return jsonify({'status': 'invalid signature'}), 400
    payload = payments.decode_payload(data)
    if payload is None:
        return jsonify({'status': 'invalid payload'}), 400
    try:
        order = Order.query.filter_by(id=order_id).with_for_update().first()     # row lock: serialises callbacks, admin and job
        if order is None:
            db.session.rollback()
            app.logger.warning('LiqPay callback for unknown order %s', order_id)
            return jsonify({'status': 'ok', 'result': 'unknown_order'})
        result = payments.process_notification(db, catalog_ns, order, payload, data, source='callback')
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('LiqPay callback processing failed for order %s', order_id)
        return jsonify({'status': 'error'}), 500
    try:
        _after_payment(order, result)
    except Exception:
        app.logger.exception('post-payment notification failed for order %s', order_id)
    return jsonify({'status': 'ok', 'result': result.outcome})

# === CUSTOMER ORDER PAGE (Phase 2E) ===
# /order/<token> validates the secret token, remembers "this browser may view order N" in the signed session and redirects to a
# token-less URL, so analytics scripts, referrers and later navigation never see the token. Guessing by order number is impossible.
def _order_unavailable():
    return render_template('order_unavailable.html'), 404


@app.route('/order/<token>', methods=['GET', 'POST'])   # LiqPay may send the buyer back with GET or POST
@csrf.exempt          # narrow exception: LiqPay returns the BUYER'S browser with a cross-site POST. The POST changes nothing (303 to GET)
@limiter.limit("60 per minute")
def order_access(token):
    if request.method == 'POST':
        # The cross-site POST arrives without our SameSite cookie, so touching the session here would replace the visitor's
        # real one (customer login lost). The redirected GET carries the cookie and does the work.
        return redirect(url_for('order_access', token=token), code=303)
    import order_tokens as oa
    order = oa.find_order(Order, token)
    if order is None:
        return _order_unavailable()
    allowed = [i for i in (session.get('order_access') or []) if isinstance(i, int) and i != order.id][-4:] + [order.id]
    session['order_access'], session['order_view'] = allowed, order.id
    return redirect(url_for('order_confirmation'), code=303)


@app.route('/order/confirmation')
def order_confirmation():
    oid = session.get('order_view')
    if not isinstance(oid, int) or oid not in (session.get('order_access') or []):
        return _order_unavailable()
    order = db.session.get(Order, oid)
    if order is None:
        return _order_unavailable()
    return render_template('thankyou.html', order=order)


@app.route('/payment/result/<int:order_id>')
@app.route('/thank-you/<int:order_id>')
def legacy_order_pages(order_id):
    """Old sequential-number URLs: one identical answer for every number, no data and no existence oracle."""
    return _order_unavailable()

# === FILE UPLOAD ===
@app.route('/api/upload', methods=['POST'])
def upload_image():
    # Phase 2C: CSRF-protected (X-CSRFToken), admin only, JPEG/PNG/WEBP verified by content, random file name.
    from catalog.uploads import UploadError, read_upload, store_image
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    if 'image' not in request.files:
        return jsonify({'error': 'No file'}), 400
    file = request.files['image']
    if file.filename == '':
        return jsonify({'error': 'No file'}), 400
    try:
        ext, data = read_upload(file)
        filename = store_image(app.config['UPLOAD_FOLDER'], ext, data)
    except UploadError as e:
        return jsonify({'error': e.message}), e.status
    return jsonify({'url': url_for('static', filename='uploads/' + filename)})

@app.route('/api/proxy-image', methods=['POST'])
def proxy_image():
    """Admin: copy a remote picture to our uploads. The URL is untrusted: only safe_http may open it."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True)
    img_url = data.get('url') if isinstance(data, dict) else None
    if not isinstance(img_url, str) or not img_url:
        return jsonify({'error': 'No URL'}), 400
    if _is_local_upload(img_url):
        return jsonify({'url': img_url})
    url, error, status = _save_remote_image(img_url)
    return (jsonify({'error': error}), status) if error else jsonify({'url': url})


def _is_local_upload(path):
    return bool(re.fullmatch(r'/static/(?:uploads/)?[A-Za-z0-9_-][A-Za-z0-9_.-]*', path)) and '..' not in path


def _save_remote_image(img_url):
    """-> (local url, None, 200) or (None, message, http status). SSRF rules: safe_http.py; file rules: catalog/uploads.py."""
    import safe_http
    from catalog.uploads import MAX_FILE_BYTES, UploadError, store_image, validate_image_bytes
    try:
        for ua in ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
                   'curl/7.68.0'):
            resp = safe_http.fetch(img_url, {'User-Agent': ua, 'Accept': 'image/webp,image/png,image/jpeg,image/*;q=0.8'},
                                   max_bytes=MAX_FILE_BYTES, timeout=15)
            if resp.status == 200:
                break
        else:
            return None, 'Не вдалося завантажити зображення.', 400
        name = store_image(app.config['UPLOAD_FOLDER'], validate_image_bytes(resp.body), resp.body)
    except safe_http.TooLarge:
        return None, 'Файл більший за 8 МБ', 413
    except safe_http.FetchError as e:
        return None, e.public, 400
    except UploadError as e:
        return None, e.message, e.status
    return url_for('static', filename='uploads/' + name), None, 200

@app.route('/api/upload-multiple', methods=['POST'])
def upload_multiple():
    # Phase 2C: all files are validated BEFORE anything is written (all-or-nothing); at most 8 files per request.
    from catalog.uploads import MAX_FILES_PER_REQUEST, UploadError, read_upload, store_image
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    files = [f for f in request.files.getlist('images') if f and f.filename]
    if len(files) > MAX_FILES_PER_REQUEST:
        return jsonify({'error': f'Максимум {MAX_FILES_PER_REQUEST} файлів за раз'}), 400
    try:
        checked = [read_upload(f) for f in files]
        names = []
        try:
            for ext, data in checked:
                names.append(store_image(app.config['UPLOAD_FOLDER'], ext, data))
        except Exception:
            for n in names:
                try:
                    os.remove(os.path.join(app.config['UPLOAD_FOLDER'], n))
                except OSError:
                    pass
            raise
    except UploadError as e:
        return jsonify({'error': e.message}), e.status
    return jsonify({'urls': [url_for('static', filename='uploads/' + n) for n in names]})


app.config['MAX_CONTENT_LENGTH'] = 80 * 1024 * 1024  # 8 files x 8 MB + form overhead; larger bodies are rejected with 413


@app.errorhandler(413)
def _too_large(e):
    if request.path.startswith('/api/') or request.path.startswith('/admin/'):
        return jsonify({'error': 'Запит завеликий'}), 413
    return 'Request Entity Too Large', 413


if csrf_available:
    from flask_wtf.csrf import CSRFError

    @app.errorhandler(CSRFError)
    def _csrf_failed(e):
        # The header lets static/csrf.js fetch a new token and repeat the request once (nothing was processed).
        if request.path.startswith(('/api/', '/admin/')) or request.path == '/checkout':
            if request.endpoint == 'product_reviews' and not session.get('user_id'):
                return jsonify({'error': 'Щоб залишити відгук, потрібно увійти в акаунт'}), 401
            if (request.path in ('/api/upload', '/api/upload-multiple') or request.path.startswith('/admin/')) \
                    and request.path != '/admin/login' and not is_admin():
                return jsonify({'error': 'Unauthorized'}), 401
            return jsonify({'error': 'Сторінка застаріла. Оновіть її та спробуйте ще раз.', 'code': 'csrf'}), 400, {'X-CSRF-Failed': '1'}
        return render_template('csrf_error.html'), 400


@app.route('/api/csrf-token')
def csrf_token_api():
    """Token for static/csrf.js. Same-origin only: there is no CORS header, so another site cannot read the answer."""
    from flask_wtf.csrf import generate_csrf
    return jsonify({'token': generate_csrf()})

ORDER_STATUSES = ('нове', 'підтверджено', 'відправлено', 'доставлено', 'скасовано')
PRODUCT_TYPES = ('інше', 'футболка', 'поло', 'сорочка', 'худі', 'светр', 'джинси', 'штани', 'шорти', 'куртка', 'сукня', 'кросівки', 'взуття', 'аксесуари')


def _order_lines(order):
    """Lines of an order for the admin table. Old orders may hold another format: never let one break the page."""
    try:
        rows = json.loads(order.items or '[]')
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


# === ADMIN ===   (login, logout, accounts, sessions: admin_accounts.py)
@app.route('/admin')
def admin_dashboard():
    if not is_admin():
        return redirect(url_for('admin_login_page'))
    categories = Category.query.all()
    products = Product.query.all()
    orders = Order.query.order_by(Order.created_at.desc()).all()
    waiting = (db.session.query(NotificationSubscriber, Product).join(Product, Product.id == NotificationSubscriber.product_id)
               .filter(NotificationSubscriber.notified.isnot(True)).order_by(NotificationSubscriber.id.desc()).limit(200).all())
    brand_names = [b.name for b in catalog_ns.Brand.query.filter_by(is_active=True).order_by(catalog_ns.Brand.name)]
    return render_template('admin_dashboard.html', categories=categories, products=products, orders=orders,
                           statuses=ORDER_STATUSES, types=PRODUCT_TYPES, brand_names=brand_names, order_lines=_order_lines,
                           customers=User.query.order_by(User.id.desc()).limit(500).all(), waiting=waiting,
                           subscribers=EmailSubscriber.query.order_by(EmailSubscriber.id.desc()).limit(500).all())

@app.route('/api/orders/<int:order_id>/status', methods=['POST'])
def update_order_status(order_id):      # Phase 2E: CSRF-protected (it can cancel paid orders); dashboard sends X-CSRFToken
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    order = Order.query.filter_by(id=order_id).with_for_update().first_or_404()
    data = request.get_json(silent=True) or {}
    new_status = data.get('status', order.status)
    if new_status not in ORDER_STATUSES:
        return jsonify({'error': 'Невідомий статус'}), 400
    from catalog.storefront import apply_status_change, StockError
    try:
        apply_status_change(db, catalog_ns, order, new_status)   # cancel returns reserved stock exactly once
        db.session.commit()
    except StockError as e:
        db.session.rollback()
        return jsonify({'error': 'Неможливо відновити замовлення: ' + e.message}), 409
    # cancelling an order that was already paid does NOT refund it: the shop must return the money manually
    return jsonify({'success': True, 'refund_required': new_status == 'скасовано' and order.payment_status == 'paid'})


# === PRODUCTS API ===
@app.route('/api/products', methods=['GET', 'POST'])
def api_products():
    if request.method == 'POST':
        if not is_admin():
            return jsonify({'error': 'Unauthorized'}), 401
        try:
            data = request.get_json()
            if not data:
                return jsonify({'error': 'Невірний формат запиту'}), 400
            image_urls = data.get('image_urls', [])
            # Handle case where image_urls is a string (from FormData hidden input)
            if isinstance(image_urls, str):
                try:
                    image_urls = json.loads(image_urls) if image_urls else []
                except (json.JSONDecodeError, TypeError):
                    image_urls = []
            main_image = image_urls[0] if image_urls else data.get('image_url', '')
            extra_images = ','.join(image_urls[1:]) if len(image_urls) > 1 else ''
            product = Product(
                name=data.get('name', '').strip(),
                description=data.get('description', ''),
                price=float(data.get('price', 0)),
                category_id=int(data.get('category_id', 1)),
                image_url=main_image,
                images=extra_images,
                stock=data.get('stock', 0),
                brand=data.get('brand', 'Clever'),
                sizes=data.get('sizes', 'XS,S,M,L,XL,XXL'),
                gender=data.get('gender', 'унісекс'),
                type=data.get('type', 'інше')
            )
            db.session.add(product)
            db.session.flush()  # Get the ID before commit
            
            # Generate slug
            try:
                base_slug = product.generate_slug()
                slug = base_slug
                existing = Product.query.filter(Product.slug == slug, Product.id != product.id).first()
                if existing:
                    slug = f'{base_slug}-{product.id}'
                product.slug = slug
            except Exception:
                product.slug = f'product-{product.id}'
            
            db.session.commit()
            return jsonify({'id': product.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 500
    return jsonify([{'id': p.id, 'name': p.name, 'price': p.price, 'image_url': p.image_url or '', 'brand': p.brand} for p in Product.query.all()])

@app.route('/api/products/<int:product_id>', methods=['PUT', 'DELETE'])
def api_product(product_id):
    if not is_admin():
        Product.query.get_or_404(product_id)
        return jsonify({'error': 'Unauthorized'}), 401
    product = Product.query.filter_by(id=product_id).with_for_update().first_or_404()     # row lock: orders wait, stock is not lost
    if request.method == 'PUT':
        data = request.get_json(silent=True) or {}
        if 'price' in data:
            try:
                data['price'] = float(data['price'])
            except (TypeError, ValueError):
                data['price'] = 0
            if not 0 < data['price'] < 10 ** 8:          # also rejects NaN
                return jsonify({'error': 'Ціна має бути більшою за нуль'}), 400
        product.name = data.get('name', product.name)
        product.description = data.get('description', product.description)
        product.price = data.get('price', product.price)
        if product.managed:
            # variant-managed product: legacy stock/sizes/brand are read-only here (edit in /admin/catalog/)
            ignored = [k for k in ('stock', 'sizes', 'brand') if k in data and data[k] != getattr(product, k)]
        else:
            ignored = []
            if 'stock' in data:
                try:
                    new_stock, seen = int(data['stock']), int(data.get('stock_was', product.stock or 0))
                except (TypeError, ValueError):
                    return jsonify({'error': 'Залишок має бути цілим числом'}), 400
                if not 0 <= new_stock <= 1_000_000:
                    return jsonify({'error': 'Залишок не може бути від\'ємним'}), 400
                if (product.stock or 0) != seen:        # an order changed it after the form was opened
                    return jsonify({'error': f'Залишок щойно змінився через замовлення: зараз {product.stock or 0}. Оновіть сторінку й перевірте кількість.'}), 409
                product.stock = new_stock
            product.brand = data.get('brand', product.brand)
            product.sizes = data.get('sizes', product.sizes)
        product.gender = data.get('gender', product.gender)
        product.type = data.get('type', product.type)
        if 'image_url' in data:
            product.image_url = data['image_url']
        db.session.commit()
        return jsonify({'success': True, 'ignored_fields': ignored})
    if request.method == 'DELETE':
        # reviews and "tell me when in stock" requests have a foreign key to the product: without this the delete ended in a 500.
        # Orders keep their own copy of the lines and are not touched.
        for dependent in (Review, NotificationSubscriber):
            dependent.query.filter_by(product_id=product.id).delete()
        db.session.delete(product)
        db.session.commit()
        return jsonify({'success': True})

# === PRODUCT PARSER ===
from bs4 import BeautifulSoup
import re
import json as json_lib
from urllib.parse import urlparse

def _extract_json_ld_images(soup):
    """Витягує зображення з JSON-LD"""
    images = []
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            raw = script.string
            if not raw:
                continue
            data = json_lib.loads(raw)
            items = data if isinstance(data, list) else [data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                for key in ['image', 'images', 'photo', 'thumbnail']:
                    val = item.get(key)
                    if isinstance(val, list):
                        images.extend([v if isinstance(v, str) else v.get('url', '') for v in val])
                    elif isinstance(val, str):
                        images.append(val)
                    elif isinstance(val, dict):
                        images.append(val.get('url', ''))
        except:
            pass
    return images

def _extract_meta_images(soup):
    """Витягує зображення з og:image та twitter:image"""
    images = []
    for prop in ['og:image', 'og:image:secure_url', 'twitter:image']:
        for tag in soup.find_all('meta', property=prop):
            c = tag.get('content', '')
            if c:
                images.append(c)
        for tag in soup.find_all('meta', attrs={'name': prop}):
            c = tag.get('content', '')
            if c:
                images.append(c)
    return images

def _extract_all_img_tags(soup, url):
    """Витягує зображення з img тегів"""
    images = []
    domain = urlparse(url).netloc
    for img in soup.find_all('img'):
        src = (img.get('src') or img.get('data-src') or
               img.get('data-lazy-src') or img.get('data-original') or
               img.get('data-zoom-image') or img.get('data-large') or '')
        if not src:
            continue
        # Пропускаємо маленькі/службові
        if any(skip in src.lower() for skip in ['logo', 'icon', 'sprite', 'placeholder', '1x1', 'pixel', 'blank', 'loading', 'spinner']):
            continue
        # Беремо тільки достатньо великі зображення (за URL-патернами)
        if any(kw in src.lower() for kw in ['product', 'item', 'goods', 'media', 'cdn', 'image', 'photo', 'img', 'upload', 'catalog', 'p/']):
            if any(ext in src.lower() for ext in ['.jpg', '.jpeg', '.png', '.webp']):
                images.append(src)
    return images

def _clean_images(images, base_url):
    """Очищає та дедуплікує список зображень"""
    parsed_base = urlparse(base_url)
    clean = []
    seen = set()
    
    # Патерни що точно є логотипами/іконками — пропускаємо
    skip_patterns = [
        'logo', 'icon', 'sprite', 'placeholder', '1x1', 'pixel', 'blank',
        'banner', 'favicon', 'brand', 'puma', 'champion', 'newbalance',
        'new-balance', 'icepeak', 'lagoa', 'arena', 'eastpeak', 'east-peak',
        'nike-logo', 'adidas-logo', 'jordan-logo',
        '/brands/', '/brand/', '/logos/', '/logo/',
        'payment', 'social', 'flag', 'arrow', 'button', 'bg-',
    ]
    
    # Мінімальний розмір — відкидаємо маленькі зображення за URL
    skip_size_patterns = ['_xs', '_sm', '_thumb', 'thumbnail', '50x50', '100x100', '32x32', '64x64']
    
    for img in images:
        if not img or not isinstance(img, str):
            continue
        img = img.strip()
        if img.startswith('//'):
            img = 'https:' + img
        elif img.startswith('/'):
            img = f"{parsed_base.scheme}://{parsed_base.netloc}{img}"
        elif not img.startswith('http'):
            continue
        
        img_lower = img.lower()
        
        # Пропускаємо службові
        if any(skip in img_lower for skip in skip_patterns):
            continue
        if any(skip in img_lower for skip in skip_size_patterns):
            continue
        
        if img not in seen:
            seen.add(img)
            clean.append(img)
    
    # Shopify — прибираємо query параметри з URL зображень (вони заважають)
    clean2 = []
    for img in clean:
        if 'cdn.shopify.com' in img and '?' in img:
            img = img.split('?')[0]
        clean2.append(img)
    
    # Дедуплікуємо після очищення
    seen2 = set()
    result = []
    for img in clean2:
        if img not in seen2:
            seen2.add(img)
            result.append(img)
    
    return result[:8]

def extract_images_from_url(url, soup, html):
    """Витягує всі фотки товару — універсальний метод"""
    images = []
    
    # 1. JSON-LD (найнадійніший)
    images.extend(_extract_json_ld_images(soup))
    
    # 2. Meta og:image — завжди фото товару, ставимо першим
    og_imgs = _extract_meta_images(soup)
    if og_imgs and not images:
        images.extend(og_imgs)
    
    # 3. Специфічні патерни для популярних магазинів
    url_lower = url.lower()
    
    if 'massimodutti' in url_lower:
        # Massimo Dutti зберігає фото в JSON в тегу script
        for script in soup.find_all('script'):
            text = script.string or ''
            if 'colorImages' in text or 'imageList' in text or '"images"' in text:
                try:
                    # Шукаємо масиви URL зображень
                    found = re.findall(r'https://[^"\']+(?:massimodutti|inditex)[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                    images.extend(found)
                except:
                    pass
    
    elif 'zalando' in url_lower:
        for img in soup.find_all('img', {'data-testid': re.compile(r'image', re.I)}):
            src = img.get('src') or img.get('data-src', '')
            if src:
                images.append(src)
        # Zalando також зберігає в __NEXT_DATA__
        for script in soup.find_all('script', id='__NEXT_DATA__'):
            try:
                data = json_lib.loads(script.string)
                text = json_lib.dumps(data)
                found = re.findall(r'https://img[^"\']+\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
            except:
                pass
    
    elif 'aboutyou' in url_lower:
        for script in soup.find_all('script', id='__NEXT_DATA__'):
            try:
                data = json_lib.loads(script.string)
                text = json_lib.dumps(data)
                found = re.findall(r'https://[^"\']+aboutyou[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
            except:
                pass
    
    elif 'asos' in url_lower:
        for img in soup.find_all('img'):
            src = img.get('src', '')
            if 'images.asos-media.com' in src:
                images.append(src)
        for script in soup.find_all('script'):
            text = script.string or ''
            if 'asos-media.com' in text:
                found = re.findall(r'https://[^"\']+asos-media\.com[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
    
    elif 'farfetch' in url_lower:
        for script in soup.find_all('script'):
            text = script.string or ''
            if 'farfetch' in text and ('images' in text or 'photos' in text):
                found = re.findall(r'https://[^"\']+farfetch[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
    
    elif 'mango' in url_lower:
        for script in soup.find_all('script'):
            text = script.string or ''
            if 'mango' in text.lower() and '.jpg' in text:
                found = re.findall(r'https://[^"\']+mango[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
    
    elif 'hm.com' in url_lower or 'h&m' in url_lower:
        for img in soup.find_all('img'):
            src = img.get('src', '') or img.get('data-src', '')
            if 'lp2.hm.com' in src or 'hmgroup' in src:
                images.append(src)
    
    elif 'shopify' in url_lower or 'myshopify' in url_lower or '/products/' in url_lower:
        # Shopify має JSON API: /products/handle.json
        try:
            from urllib.parse import urlparse as _up
            parsed_u = _up(url)
            # Беремо handle з URL і запитуємо JSON API
            path_parts = parsed_u.path.rstrip('/').split('/')
            if 'products' in path_parts:
                idx = path_parts.index('products')
                if idx + 1 < len(path_parts):
                    handle = path_parts[idx + 1].split('?')[0]
                    json_url = f"{parsed_u.scheme}://{parsed_u.netloc}/products/{handle}.json"
                    import safe_http
                    r = safe_http.fetch(json_url, {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'},
                                        max_bytes=PAGE_MAX_BYTES, timeout=10)
                    if r.status == 200:
                        pdata = json_lib.loads(r.text).get('product', {})
                        for img in pdata.get('images', []):
                            src = img.get('src', '')
                            if src:
                                # Прибираємо query параметри
                                src = src.split('?')[0]
                                images.append(src)
        except:
            pass
        
        # Fallback — шукаємо в HTML
        if not images:
            for script in soup.find_all('script', type='application/json'):
                try:
                    d = json_lib.loads(script.string)
                    text = json_lib.dumps(d)
                    found = re.findall(r'https://cdn\.shopify\.com/s/files/[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)', text)
                    images.extend([f.split('?')[0] for f in found])
                except:
                    pass
        
        if not images:
            for script in soup.find_all('script'):
                text = script.string or ''
                if 'cdn.shopify.com' in text:
                    found = re.findall(r'https://cdn\.shopify\.com/s/files/[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)', text)
                    images.extend([f.split('?')[0] for f in found])
        
        if not images:
            images.extend(_extract_meta_images(soup))

    elif 'megasport' in url_lower:
        # Megasport зберігає фото товару в CDN з патерном /products/ або /catalog/
        full_html = str(soup)
        # Шукаємо URL фото товару — вони містять /products/ або числовий ID
        product_patterns = [
            r'https://[^\s"\'<>\\]+(?:/products?/|/catalog/|/items?/)[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?',
            r'https://cdn[^\s"\'<>\\]+megasport[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?',
            r'https://[^\s"\'<>\\]+megasport[^\s"\'<>\\]+(?:/\d+/)[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?',
        ]
        for pattern in product_patterns:
            found = re.findall(pattern, full_html)
            images.extend(found)
        
        # og:image як надійний fallback
        if not images:
            images.extend(_extract_meta_images(soup))
        
        # img теги з data-атрибутами
        if not images:
            for img in soup.find_all('img'):
                for attr in ['src', 'data-src', 'data-original', 'data-zoom-image', 'data-large-image']:
                    src = img.get(attr, '')
                    if src and any(ext in src for ext in ['.jpg', '.jpeg', '.png', '.webp']):
                        if not any(skip in src.lower() for skip in ['logo', 'icon', 'banner', 'brand']):
                            images.append(src)
                            break
    
    elif 'zara' in url_lower:
        for script in soup.find_all('script'):
            text = script.string or ''
            if 'zara' in text.lower() and 'images' in text:
                found = re.findall(r'https://[^"\']+static\.zara[^"\']*\.(?:jpg|jpeg|png|webp)', text)
                images.extend(found[:8])
    
    # 4. Загальний fallback — img теги
    if not images:
        images.extend(_extract_all_img_tags(soup, url))
    
    # 5. Шукаємо будь-які URL зображень в скриптах (останній шанс)
    if not images:
        for script in soup.find_all('script'):
            text = script.string or ''
            if len(text) > 100:
                found = re.findall(r'https://[^\s"\'<>]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>]*)?', text)
                for f in found:
                    if not any(skip in f.lower() for skip in ['logo', 'icon', 'sprite', '1x1', 'pixel']):
                        images.append(f)
                if images:
                    break
    
    # 6. Якщо Jina повернув текст — шукаємо URL зображень прямо в тексті сторінки
    if not images:
        full_text = str(soup)
        # Спочатку Shopify CDN
        found = re.findall(r'https://cdn\.shopify\.com/s/files/[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?', full_text)
        images.extend(found)
    
    if not images:
        full_text = str(soup)
        found = re.findall(r'https://[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?', full_text)
        for f in found:
            if not any(skip in f.lower() for skip in ['logo', 'icon', 'sprite', '1x1', 'pixel', 'banner', 'favicon']):
                images.append(f)
    
    return _clean_images(images, url)


PAGE_MAX_BYTES = 6 * 1024 * 1024


def _fetch_via_jina(url):
    """Third-party renderer for JavaScript pages. The URL itself was checked before it is disclosed to that service."""
    import safe_http
    try:
        r = safe_http.fetch(f'https://r.jina.ai/{url}', {'Accept': 'text/html,application/xhtml+xml', 'X-Return-Format': 'html'},
                            max_bytes=PAGE_MAX_BYTES, timeout=30)
        return r.text if r.status == 200 else None
    except safe_http.FetchError:
        return None


def _fetch_with_fallback(url):
    """Спробує отримати HTML різними способами. Raises safe_http.BlockedAddress for a forbidden address."""
    import safe_http
    safe_http.check_url(url)          # before anything is fetched or sent to a third party
    url_lower = url.lower()
    
    # JS-сайти — одразу через Jina (рендерить JS)
    js_sites = ['megasport', 'massimodutti', 'zara', 'hm.com', 'farfetch', 
                'aboutyou', 'zalando', 'asos', 'mango', 'lacoste', 
                'calvinklein', 'tommyhilfiger', 'boss', 'diesel',
                'shopify', 'myshopify', 'quellogiusto', 'sneakers']
    
    use_jina_first = any(x in url_lower for x in js_sites)
    if use_jina_first:
        html = _fetch_via_jina(url)
        if html and len(html) > 500:
            return html, 'jina'
    
    # Звичайний запит з реалістичними headers
    headers_list = [
        {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Cache-Control': 'max-age=0',
        },
        {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        },
        {
            'User-Agent': 'Googlebot/2.1 (+http://www.google.com/bot.html)',
            'Accept': 'text/html',
        }
    ]
    
    for headers in headers_list:
        try:
            resp = safe_http.fetch(url, headers, max_bytes=PAGE_MAX_BYTES, timeout=20)
        except safe_http.BlockedAddress:
            raise                     # e.g. a redirect into a private network: do not try again another way
        except safe_http.FetchError:
            continue
        if resp.status == 200 and len(resp.text) > 500:
            return resp.text, None
    
    # Jina як останній fallback
    if not use_jina_first:
        html = _fetch_via_jina(url)
        if html:
            return html, 'jina'
    
    return None, 'failed'


def _translate_to_ukrainian(text):
    """Translate text to Ukrainian using Google Translate free API."""
    if not text or not text.strip():
        return text
    try:
        encoded = urllib.parse.quote(text)
        url = f'https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=uk&dt=t&q={encoded}'
        resp = requests.get(url, timeout=10, headers={'User-Agent': 'Mozilla/5.0'})
        if resp.status_code == 200:
            data = resp.json()
            translated = ''.join(part[0] for part in data[0] if part[0])
            return translated
    except Exception:
        pass
    return text


@app.route('/api/parse-url', methods=['POST'])
def parse_product_url():
    import safe_http
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True)
    url = data.get('url') if isinstance(data, dict) else None
    if not isinstance(url, str) or not url.strip():
        return jsonify({'error': 'URL is required'}), 400
    url = url.strip()
    try:
        html, source = _fetch_with_fallback(url)
        
        if not html:
            return jsonify({'error': f'Не вдалося завантажити сторінку. Спробуйте інше посилання.'}), 400
        
        soup = BeautifulSoup(html, 'html.parser')
        
        # Name
        name = ''
        og_title = soup.find('meta', property='og:title')
        if og_title:
            name = og_title.get('content', '')
        if not name:
            for sel in ['h1', 'title']:
                t = soup.find(sel)
                if t:
                    name = t.get_text(strip=True)
                    break
        # Очищаємо назву від назви сайту
        if ' | ' in name:
            name = name.split(' | ')[0].strip()
        if ' - ' in name:
            name = name.split(' - ')[0].strip()
        
        # Description
        description = ''
        og_desc = soup.find('meta', property='og:description')
        if og_desc:
            description = og_desc.get('content', '')
        if not description:
            meta_desc = soup.find('meta', attrs={'name': 'description'})
            if meta_desc:
                description = meta_desc.get('content', '')
        
        # Images
        images = extract_images_from_url(url, soup, html)
        
        # Brand detection
        brand = ''
        brands_map = {
            'massimodutti': 'Massimo Dutti',
            'massimo dutti': 'Massimo Dutti',
            'calvinklein': 'Calvin Klein',
            'calvin klein': 'Calvin Klein',
            'calvinkleinjeans': 'Calvin Klein',
            'tommyhilfiger': 'Tommy Hilfiger',
            'tommy hilfiger': 'Tommy Hilfiger',
            'ralphlauren': 'Polo Ralph Lauren',
            'polo ralph lauren': 'Polo Ralph Lauren',
            'ralph lauren': 'Polo Ralph Lauren',
            'karllagerfeld': 'Karl Lagerfeld',
            'karl lagerfeld': 'Karl Lagerfeld',
            'premiata': 'Premiata',
            'armaniexchange': 'Armani Exchange',
            'armani exchange': 'Armani Exchange',
            'hugoboss': 'Boss',
            'hugo boss': 'Boss',
            '/boss/': 'Boss',
            'levis': "Levi's",
            "levi's": "Levi's",
            'diesel': 'Diesel',
            'lacoste': 'Lacoste',
            'mango': 'Mango',
            'victoriassecret': "Victoria's Secret",
            "victoria's secret": "Victoria's Secret",
            'michaelkors': 'Michael Kors',
            'michael kors': 'Michael Kors',
        }
        url_lower = url.lower()
        name_lower = name.lower()
        for key, val in brands_map.items():
            if key in url_lower or key in name_lower:
                brand = val
                break
        
        # Price — з JSON-LD
        price = 0
        for script in soup.find_all('script', type='application/ld+json'):
            try:
                d = json_lib.loads(script.string)
                items = d if isinstance(d, list) else [d]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    offers = item.get('offers', {})
                    if isinstance(offers, dict):
                        p = offers.get('price') or offers.get('lowPrice')
                        if p:
                            price = float(str(p).replace(',', '.'))
                            break
                    elif isinstance(offers, list) and offers:
                        p = offers[0].get('price')
                        if p:
                            price = float(str(p).replace(',', '.'))
                            break
                if price:
                    break
            except:
                pass
        
        # Price — з meta тегів
        if not price:
            for prop in ['product:price:amount', 'og:price:amount']:
                tag = soup.find('meta', property=prop)
                if tag:
                    try:
                        price = float(tag.get('content', '0').replace(',', '.'))
                        break
                    except:
                        pass
        
        # Translate name and description to Ukrainian
        name = _translate_to_ukrainian(name)
        description = _translate_to_ukrainian(description)

        return jsonify({
            'success': True,
            'name': name[:200],
            'description': description[:500],
            'images': images,
            'image_url': images[0] if images else '',
            'brand': brand,
            'price': price,
            'source': source or 'direct'
        })
    except safe_http.FetchError as e:
        return jsonify({'error': e.public}), 400
    except Exception:
        app.logger.exception('parse-url failed')
        return jsonify({'error': 'Не вдалося розібрати сторінку.'}), 500

# === USER AUTH ===
@app.route('/register', methods=['GET', 'POST'])
@limiter.limit("5 per hour", methods=["POST"])
def register():
    if request.method == 'POST':
        data = request.get_json() if request.is_json else request.form
        email = str(data.get('email') or '').strip()
        password = data.get('password')
        name = data.get('name', '')
        # Orders placed without an e-mail are stored with ''. An account with an empty e-mail used to list all of them.
        if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email) or not isinstance(password, str) or len(password) < 6:
            message = 'Вкажіть коректний email і пароль від 6 символів'
            return (jsonify({'error': message}), 400) if request.is_json else (render_template('register.html', error=message), 400)
        
        if User.query.filter_by(email=email).first():
            if request.is_json:
                return jsonify({'error': 'Email вже зареєстрований'}), 400
            return render_template('register.html', error='Email вже зареєстрований')
        
        user = User(email=email, password_hash=generate_password_hash(password), name=name)
        db.session.add(user)
        db.session.commit()
        session.pop('csrf_token', None)        # a token known before signing in is not valid afterwards
        session['user_id'] = user.id
        session['user_name'] = user.name or user.email
        
        if request.is_json:
            return jsonify({'success': True})
        return redirect(url_for('account'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if request.method == 'POST':
        data = request.get_json() if request.is_json else request.form
        email = data.get('email')
        password = data.get('password')
        user = User.query.filter_by(email=email).first()
        
        if user and check_password_hash(user.password_hash, password):
            session.pop('csrf_token', None)
            session['user_id'] = user.id
            session['user_name'] = user.name or user.email
            
            # Redirect до попередньої сторінки якщо є (лише в межах сайту: '//evil' та 'https://evil' відкидаються)
            redirect_url = request.args.get('redirect') or ''
            if not re.match(r'^/(?![/\\])[^\x00-\x20\\]*$', redirect_url):
                redirect_url = url_for('account')
            
            if request.is_json:
                return jsonify({'success': True, 'redirect': redirect_url})
            return redirect(redirect_url)
        
        if request.is_json:
            return jsonify({'error': 'Невірний email або пароль'}), 400
        return render_template('login.html', error='Невірний email або пароль')
    return render_template('login.html')

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    if request.method == 'GET':                # a link or picture on another site must not sign the customer out
        return redirect(url_for('account'))
    session.pop('csrf_token', None)
    session.pop('user_id', None)
    session.pop('user_name', None)
    return redirect(url_for('index'))

@app.route('/account')
def account():
    if not session.get('user_id'):
        return redirect(url_for('login'))
    user = User.query.get(session['user_id'])
    orders = [] if not (user.email or '').strip() else Order.query.filter_by(customer_email=user.email).order_by(Order.created_at.desc()).all()
    return render_template('account.html', user=user, orders=orders)

@app.route('/account/update', methods=['POST'])
def account_update():
    if not session.get('user_id'):
        return jsonify({'error': 'Unauthorized'}), 401
    user = User.query.get(session['user_id'])
    data = request.get_json()
    user.name = data.get('name', user.name)
    user.phone = data.get('phone', user.phone)
    db.session.commit()
    session['user_name'] = user.name
    return jsonify({'success': True})

from catalog import schema as _catalog_schema  # noqa: E402
import click  # noqa: E402


@app.cli.group('payments')
def payments_cli():
    """LiqPay maintenance commands (local/ops use)."""


@payments_cli.command('check-config')
def payments_check_config():
    """Report whether LiqPay is configured. Prints booleans only, never key values."""
    for k, v in payments.config_report().items():
        click.echo(f'{k}: {v}')


def _run_job(job, apply, limit, fail_on_unavailable, **kw):
    if apply and not payments.is_configured():
        raise click.ClickException('LiqPay is not configured: refusing to run with --apply without a payment-status check.')
    report = job(db, catalog_ns, apply=apply, limit=limit, notifier=_after_payment, **kw)
    for row in report:                                         # order id + action only: no personal data, no secrets
        click.echo(json.dumps(row, ensure_ascii=False))
    counts = payments.summarize(report)
    click.echo(json.dumps({'mode': 'apply' if apply else 'dry-run', 'summary': counts}, ensure_ascii=False))
    if fail_on_unavailable and any(k in counts for k in ('skipped_status_unavailable', 'aborted_status_unavailable')):
        raise SystemExit(3)        # lets a scheduler alert on a LiqPay outage; nothing was released blindly


@payments_cli.command('release-expired')
@click.option('--apply', is_flag=True, help='Actually release. Default is a dry run that only lists candidates and calls nothing.')
@click.option('--limit', default=50, show_default=True)
@click.option('--fail-on-unavailable', is_flag=True, help='Exit with code 3 if LiqPay could not be reached for some orders.')
def payments_release_expired(apply, limit, fail_on_unavailable):
    """Cancel ONLINE orders whose payment window ended AND that LiqPay confirms as unpaid; returns their stock once."""
    _run_job(payments.release_expired, apply, limit, fail_on_unavailable)


@payments_cli.command('reconcile')
@click.option('--apply', is_flag=True, help='Actually update orders. Default is a dry run.')
@click.option('--limit', default=50, show_default=True)
@click.option('--min-age', default=3, show_default=True, help='Only orders older than this many minutes.')
@click.option('--fail-on-unavailable', is_flag=True)
def payments_reconcile(apply, limit, min_age, fail_on_unavailable):
    """Ask LiqPay about unpaid online orders and mark them paid if LiqPay says so (recovers lost callbacks). Never cancels."""
    _run_job(payments.reconcile_pending, apply, limit, fail_on_unavailable, min_age_minutes=min_age)


from catalog.cli import register as _register_catalog_cli  # noqa: E402
_register_catalog_cli(app, db, Category, catalog_models)
from catalog.admin import register_admin as _register_catalog_admin  # noqa: E402
catalog_ns = type('M', (), dict(db=db, Category=Category, Product=Product, Order=Order, PaymentEvent=PaymentEvent, AdminAuditLog=AdminAuditLog, **vars(catalog_models)))
_register_catalog_admin(app, db, catalog_ns)
import admin_accounts as _admin_accounts  # noqa: E402
_admin_accounts.register(app, db, AdminUser, AdminSession, AdminLoginAttempt, AdminAuditLog, limiter)
import payments_admin as _payments_admin  # noqa: E402
_payments_admin.register(app, db, catalog_ns, notify=_after_payment)

# CLEVER_SKIP_STARTUP_TASKS=1 is ONLY for running `flask db ...` against a legacy schema
# (import-time create_all/seeds/ALTERs would otherwise run before the migration).
_SKIP_STARTUP = os.environ.get('CLEVER_SKIP_STARTUP_TASKS', '').strip().lower() in ('1', 'true', 'yes')

with app.app_context():
  if not _SKIP_STARTUP:
    _state = _catalog_schema.schema_state(db.engine)
    if _state == 'outdated':
        raise RuntimeError(_catalog_schema.OUTDATED_MESSAGE)
    db.create_all()
    if _state == 'fresh':
        _catalog_schema.stamp_head(db.engine)   # brand-new DB is created at head; never stamp a legacy DB

    # Migrate: add slug column if it doesn't exist (PostgreSQL)
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(db.engine)
        columns = [col['name'] for col in inspector.get_columns('product')]
        if 'slug' not in columns:
            db.session.execute(text('ALTER TABLE product ADD COLUMN slug VARCHAR(300)'))
            db.session.commit()
            print("✅ Added 'slug' column to product table")
        # Create index if not exists
        try:
            db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_product_slug ON product (slug) WHERE slug IS NOT NULL'))
            db.session.commit()
        except Exception:
            db.session.rollback()
    except Exception as e:
        db.session.rollback()
        print(f"Migration check: {e}")
    
    # Migrate: create notification_subscriber table if it doesn't exist (PostgreSQL)
    try:
        from sqlalchemy import text as sa_text, inspect as sa_inspect
        insp = sa_inspect(db.engine)
        if 'notification_subscriber' not in insp.get_table_names():
            db.session.execute(sa_text('''
                CREATE TABLE IF NOT EXISTS notification_subscriber (
                    id SERIAL PRIMARY KEY,
                    product_id INTEGER NOT NULL REFERENCES product(id),
                    size VARCHAR(20) NOT NULL,
                    contact_type VARCHAR(10) NOT NULL,
                    contact_value VARCHAR(200) NOT NULL,
                    notified BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            '''))
            db.session.commit()
            print("✅ Created 'notification_subscriber' table")
    except Exception as e:
        db.session.rollback()
        print(f"NotificationSubscriber migration check: {e}")
    
    # Ensure all default categories exist
    from catalog.taxonomy import TAXONOMY as _TAXONOMY
    default_categories = {root: slug for root, slug, _children in _TAXONOMY}
    existing = [c.name for c in Category.query.all()]
    for cat_name, cat_slug in default_categories.items():
        if cat_name not in existing:
            db.session.add(Category(name=cat_name, slug=cat_slug))
    db.session.commit()

# === PRODUCT IMPORT ===
from product_import import generate_import_template, parse_import_file, execute_import

@app.route('/api/import/template')
def import_template():
    """Download Excel import template with validation."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    categories = [c.name for c in Category.query.all()]
    template_bytes = generate_import_template(categories)
    return app.response_class(
        template_bytes,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': 'attachment; filename=clever_import_template.xlsx'}
    )

@app.route('/api/import/preview', methods=['POST'])
def import_preview():
    """Parse uploaded file and return preview JSON with normalized names."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    if 'file' not in request.files:
        return jsonify({'error': 'Файл не обрано'}), 400
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'Файл не обрано'}), 400

    from product_import import normalize_product_name
    result = parse_import_file(file, file.filename)

    # Add normalized_name to each row for preview
    for row in result['rows']:
        row['normalized_name'] = normalize_product_name(
            original_name=row.get('name', ''),
            brand=row.get('brand', ''),
            category=row.get('category', ''),
            material=row.get('material', '')
        )

    preview_rows = result['rows'][:50]
    return jsonify({
        'rows': preview_rows,
        'total': result['total'],
        'preview_count': len(preview_rows),
        'errors': result['errors'],
    })

@app.route('/api/import/execute', methods=['POST'])
def import_execute():
    """Execute the import from uploaded file."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    if 'file' not in request.files:
        return jsonify({'error': 'Файл не обрано'}), 400
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'Файл не обрано'}), 400

    # Parse
    result = parse_import_file(file, file.filename)
    if not result['rows']:
        return jsonify({
            'success': False,
            'report': {'created': 0, 'updated': 0, 'errors': 1, 'skipped': 0,
                       'details': [{'row': '-', 'name': '-', 'action': 'error',
                                    'message': 'Файл порожній або невірний формат'}]},
            'parse_errors': result['errors']
        })

    # Execute import
    # image_resolver=None for now — can be replaced with API-based resolver in future
    report = execute_import(
        rows=result['rows'],
        db_session=db.session,
        product_model=Product,
        category_model=Category,
        image_resolver=None,
        slug_generator=transliterate_to_slug
    )

    return jsonify({
        'success': True,
        'report': report,
        'parse_errors': result['errors']
    })

@app.route('/api/import/photo-search', methods=['POST'])
def import_photo_search():
    """Search photos via Google CSE or generate manual links. Supports batch mode."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    from product_import import get_products_without_photos

    data = request.get_json() or {}
    product_id = data.get('product_id')
    skip_ids = data.get('skip_ids', [])

    if product_id:
        # Single product
        product = Product.query.get(product_id)
        if not product:
            return jsonify({'error': 'Товар не знайдено'}), 404
        queries = _build_photo_queries(product)
        results = _search_photos(queries)
        return jsonify({
            'product_id': product.id, 'name': product.name,
            'sku': product.sku or '', 'brand': product.brand or '',
            'original_name': product.original_name or '',
            'queries': queries, 'results': results,
            'mode': 'serpapi' if os.environ.get('SERPAPI_API_KEY') else 'manual',
        })
    else:
        # Batch: next product without photo
        products = get_products_without_photos(Product)
        if skip_ids:
            products = [p for p in products if p.id not in skip_ids]
        if not products:
            return jsonify({'done': True, 'remaining': 0, 'message': 'Всі товари оброблені'})
        product = products[0]
        queries = _build_photo_queries(product)
        results = _search_photos(queries)
        return jsonify({
            'product_id': product.id, 'name': product.name,
            'sku': product.sku or '', 'brand': product.brand or '',
            'original_name': product.original_name or '',
            'queries': queries, 'results': results,
            'remaining': len(products) - 1,
            'mode': 'serpapi' if os.environ.get('SERPAPI_API_KEY') else 'manual',
        })


def _build_photo_queries(product) -> list:
    queries = []

    brand = (product.brand or '').strip()
    sku_raw = (product.sku or '').strip()
    sku_spaces = sku_raw.replace('/', ' ')
    sku_compact = sku_raw.replace('/', '')
    orig = (product.original_name or product.name or '').strip()

    candidates = [
        f"{brand} {sku_raw}" if brand and sku_raw else "",
        f"{brand} {sku_compact}" if brand and sku_compact else "",
        f"{brand} {sku_spaces}" if brand and sku_spaces else "",
        f"{orig} {sku_raw}" if orig and sku_raw else "",
        f"{brand} {orig}" if brand and orig else "",
        sku_raw,
        sku_compact,
    ]

    for q in candidates:
        if q and q not in queries:
            queries.append(q)

    return queries[:7]


def _search_photos(queries: list) -> list:
    """Use SerpAPI for Google Images search. Fallback to manual links if no key."""
    api_key = os.environ.get('SERPAPI_API_KEY', '')

    if api_key:
        results = []
        last_error = ''
        for query in queries[:2]:
            try:
                resp = requests.get(
                    'https://serpapi.com/search.json',
                    params={
                        'api_key': api_key,
                        'engine': 'google_images',
                        'q': query,
                        'num': 5,
                        'safe': 'active',
                    },
                    timeout=12
                )
                if resp.status_code == 200:
                    data = resp.json()
                    for item in data.get('images_results', [])[:5]:
                        results.append({
                            'url': item.get('original', ''),
                            'thumbnail': item.get('thumbnail', ''),
                            'title': item.get('title', ''),
                            'source': item.get('source', ''),
                        })
                else:
                    last_error = f'SerpAPI HTTP {resp.status_code}'
                if results:
                    break
            except Exception as e:
                last_error = f'SerpAPI недоступний ({type(e).__name__})'      # str(e) contains the request URL with the API key
                continue
        if results:
            return results
        return [{'url': '', 'thumbnail': '', 'title': last_error or 'Нічого не знайдено', 'source': 'error',
            'search_url': f'https://www.google.com/search?q={queries[0].replace(" ", "+")}&tbm=isch'}]
    else:
        return [{'url': '', 'thumbnail': '', 'title': 'SERPAPI_API_KEY не налаштований в Railway Environment Variables', 'source': 'error',
            'search_url': f'https://www.google.com/search?q={q.replace(" ", "+")}&tbm=isch'} for q in queries]

@app.route('/api/import/photo-stats')
def import_photo_stats():
    """Get photo statistics for all products."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    total = Product.query.count()
    with_photo = Product.query.filter(
        Product.image_url != None, Product.image_url != ''
    ).count()
    without_photo = total - with_photo
    return jsonify({
        'total': total,
        'with_photo': with_photo,
        'without_photo': without_photo,
        'serpapi_configured': bool(os.environ.get('SERPAPI_API_KEY')),
    })

@app.route('/api/import/set-photo', methods=['POST'])
def import_set_photo():
    """Download image from URL, save locally, attach to product."""
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    product_id = data.get('product_id')
    image_url = str(data.get('image_url') or '').strip()
    if not product_id or not image_url:
        return jsonify({'error': 'product_id та image_url обов\'язкові'}), 400
    product = Product.query.get(product_id)
    if not product:
        return jsonify({'error': 'Товар не знайдено'}), 404

    if _is_local_upload(image_url):
        local_url = image_url
    else:
        local_url, error, status = _save_remote_image(image_url)
        if error:
            return jsonify({'error': error}), status
    product.image_url = local_url
    db.session.commit()
    return jsonify({'success': True, 'url': local_url})

# === HEALTH CHECK ===
@app.route('/api/health')
@limiter.exempt
def health_check():
    """Health check endpoint for monitoring."""
    try:
        from sqlalchemy import text as sa_text
        db.session.execute(sa_text("SELECT 1"))
        return jsonify({"status": "ok", "database": "connected", "timestamp": datetime.utcnow().isoformat() + "Z"}), 200      # no order or product counts: the address is public
    except Exception as e:
        return jsonify({
            "status": "error",
            "database": "disconnected",
            "timestamp": datetime.utcnow().isoformat() + "Z"
        }), 503

# === EMAIL SUBSCRIPTION ===
@app.route('/api/subscribe', methods=['POST'])
@limiter.limit("3 per hour")
def subscribe_email():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    email = str(data.get('email') or '').strip().lower()
    if len(email) > 200 or not re.fullmatch(r'[^@\s<>"\']+@[^@\s<>"\']+\.[^@\s<>"\']{2,}', email):
        return jsonify({'error': 'Вкажіть правильний email'}), 400

    existing = EmailSubscriber.query.filter_by(email=email).first()
    if existing:
        return jsonify({'message': 'Ви вже підписані!'}), 200
    
    subscriber = EmailSubscriber(email=email, source=str(data.get('source') or 'site')[:100])
    db.session.add(subscriber)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Дякуємо за підписку!'})

# === NOTIFICATION SUBSCRIPTION ===
@app.route('/api/notify', methods=['POST'])
@limiter.limit("10 per minute")
def subscribe_notification():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Невірний формат запиту'}), 400

    product_id = data.get('product_id')
    size = (data.get('size') or '').strip()
    contact = (data.get('contact') or '').strip()

    # Validate contact (email or phone)
    contact_type = None
    if re.match(r'^[^@]+@[^@]+\.[^@]+$', contact):
        contact_type = 'email'
    elif re.match(r'^\+380\d{9}$', contact):
        contact_type = 'phone'
    else:
        return jsonify({'error': 'Невірний формат email або телефону'}), 400

    # Validate product exists
    product = Product.query.get(product_id)
    if not product:
        return jsonify({'error': 'Товар не знайдено'}), 404

    subscriber = NotificationSubscriber(
        product_id=product_id,
        size=size,
        contact_type=contact_type,
        contact_value=contact
    )
    db.session.add(subscriber)
    db.session.commit()

    return jsonify({'success': True, 'message': 'Ми повідомимо вас, коли цей розмір з\'явиться'})

# === REVIEWS ===
@app.route('/api/products/<int:product_id>/reviews', methods=['GET', 'POST'])
@limiter.limit("10 per hour", methods=["POST"])
def product_reviews(product_id):
    if request.method == 'POST':
        # Перевірка авторизації
        if not session.get('user_id'):
            return jsonify({'error': 'Щоб залишити відгук, потрібно увійти в акаунт'}), 401
        
        # Отримуємо дані користувача
        user = User.query.get(session['user_id'])
        if not user:
            return jsonify({'error': 'Користувача не знайдено'}), 404
        
        # Перевіряємо чи користувач вже залишав відгук на цей товар
        existing_review = Review.query.filter_by(
            product_id=product_id,
            customer_name=user.name or user.email
        ).first()
        
        if existing_review:
            return jsonify({'error': 'Ви вже залишили відгук на цей товар'}), 400
        
        data = request.get_json()
        
        # Перевіряємо чи користувач купував цей товар
        has_purchased = Order.query.filter_by(
            customer_email=user.email
        ).filter(
            Order.items.like(f'%"id": {product_id}%')
        ).first()
        
        review = Review(
            product_id=product_id,
            customer_name=user.name or user.email.split('@')[0],
            rating=data['rating'],
            comment=data.get('comment', ''),
            photo_url=data.get('photo_url', ''),
            verified=bool(has_purchased)  # Позначка "Підтверджена покупка"
        )
        db.session.add(review)
        db.session.commit()
        return jsonify({'success': True, 'verified': bool(has_purchased)})
    
    reviews = Review.query.filter_by(product_id=product_id).order_by(Review.created_at.desc()).all()
    return jsonify([{
        'id': r.id,
        'name': r.customer_name,
        'rating': r.rating,
        'comment': r.comment,
        'photo_url': r.photo_url,
        'verified': r.verified,
        'created_at': r.created_at.strftime('%d.%m.%Y')
    } for r in reviews])

# === BLOG ===
@app.route('/blog')
def blog_list():
    posts = BlogPost.query.filter_by(published=True).order_by(BlogPost.created_at.desc()).all()
    return render_template('blog.html', posts=posts)

@app.route('/blog/<slug>')
def blog_post(slug):
    post = BlogPost.query.filter_by(slug=slug, published=True).first_or_404()
    post.views += 1
    db.session.commit()
    return render_template('blog_post.html', post=post)

# === PROMO CODES ===
@app.route('/api/promo/validate', methods=['POST'])
@limiter.limit("30 per minute")   # slows down guessing of promo codes
def validate_promo():
    data = request.get_json(silent=True) or {}
    code = str(data.get('code', '')).strip().upper()
    try:
        order_amount = float(data.get('amount', 0))
    except (TypeError, ValueError):
        return jsonify({'valid': False, 'message': 'Некоректна сума'}), 400
    
    promo = PromoCode.query.filter_by(code=code).first()
    if not promo:
        return jsonify({'valid': False, 'message': 'Промокод не знайдено'}), 404
    
    is_valid, message = promo.is_valid(order_amount)
    if not is_valid:
        return jsonify({'valid': False, 'message': message}), 400
    
    discount = promo.calculate_discount(order_amount)
    return jsonify({
        'valid': True,
        'discount': discount,
        'discount_type': promo.discount_type,
        'discount_value': promo.discount_value,
        'new_total': order_amount - discount
    })

@app.route('/api/promo/create', methods=['POST'])
def create_promo():
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    
    data = request.get_json(silent=True) or {}
    try:
        code = str(data.get('code', '')).strip().upper()
        kind, value = data.get('discount_type'), float(data.get('discount_value', 0))
        minimum, uses = float(data.get('min_order_amount') or 0), int(data.get('max_uses') or 0)
        # "valid until" is a date: the code works through the end of that day
        until = datetime.strptime(data['valid_until'], '%Y-%m-%d') + timedelta(days=1, seconds=-1) if data.get('valid_until') else None
    except (TypeError, ValueError):
        return jsonify({'error': 'Перевірте числа й дату'}), 400
    if not code or len(code) > 50:
        return jsonify({'error': 'Вкажіть код (до 50 символів)'}), 400
    # "not >" also rejects NaN
    if kind not in ('percent', 'fixed') or not 0 < value <= (100 if kind == 'percent' else 10 ** 7) or not 0 <= minimum <= 10 ** 9 or uses < 0:
        return jsonify({'error': 'Некоректна знижка або обмеження'}), 400
    if PromoCode.query.filter_by(code=code).first():
        return jsonify({'error': 'Такий промокод уже є'}), 409
    promo = PromoCode(code=code, discount_type=kind, discount_value=value, min_order_amount=minimum, max_uses=uses, valid_until=until)
    db.session.add(promo)
    db.session.commit()
    return jsonify({'success': True, 'id': promo.id})

@app.route('/api/promo/<int:promo_id>/active', methods=['POST'])
def set_promo_active(promo_id):
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    active = (request.get_json(silent=True) or {}).get('active')
    if not isinstance(active, bool):
        return jsonify({'error': 'Вкажіть active: true або false'}), 400
    promo = PromoCode.query.get_or_404(promo_id)
    promo.active = active
    db.session.commit()
    return jsonify({'success': True, 'active': promo.active})


@app.route('/api/promo/list', methods=['GET'])
def list_promos():
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    
    promos = PromoCode.query.order_by(PromoCode.created_at.desc()).all()
    return jsonify([{
        'id': p.id,
        'code': p.code,
        'discount_type': p.discount_type,
        'discount_value': p.discount_value,
        'current_uses': p.current_uses,
        'max_uses': p.max_uses,
        'active': p.active,
        'valid_until': p.valid_until.strftime('%Y-%m-%d') if p.valid_until else None
    } for p in promos])

# === BONUS SYSTEM ===
@app.route('/api/bonus/balance', methods=['GET'])
def bonus_balance():
    if not session.get('user_id'):
        return jsonify({'error': 'Unauthorized'}), 401
    
    user_bonus = UserBonus.query.filter_by(user_id=session['user_id']).first()
    if not user_bonus:
        return jsonify({'points': 0, 'total_earned': 0, 'total_spent': 0})
    
    return jsonify({
        'points': user_bonus.points,
        'total_earned': user_bonus.total_earned,
        'total_spent': user_bonus.total_spent
    })

@app.route('/api/bonus/spend', methods=['POST'])
def spend_bonus():
    if not session.get('user_id'):
        return jsonify({'error': 'Unauthorized'}), 401
    
    data = request.get_json(silent=True)
    points_to_spend = data.get('points') if isinstance(data, dict) else None
    if isinstance(points_to_spend, bool) or not isinstance(points_to_spend, int) or points_to_spend <= 0:
        return jsonify({'error': 'Некоректна кількість бонусів'}), 400        # a negative amount used to ADD points
    
    user_bonus = UserBonus.query.filter_by(user_id=session['user_id']).with_for_update().first()
    if not user_bonus or user_bonus.points < points_to_spend:
        return jsonify({'error': 'Недостатньо бонусів'}), 400
    
    # 1 point = 1 UAH discount
    discount = points_to_spend
    user_bonus.points -= points_to_spend
    user_bonus.total_spent += points_to_spend
    db.session.commit()
    
    return jsonify({'success': True, 'discount': discount, 'remaining_points': user_bonus.points})

# === CATEGORIES API ===
@app.route('/api/categories', methods=['GET'])
def api_categories():
    categories = Category.query.all()
    return jsonify([{'id': c.id, 'name': c.name} for c in categories])

@app.route('/api/categories', methods=['POST'])
def api_categories_create():
    if not is_admin():
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json()
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'error': 'Назва обов\'язкова'}), 400
    from catalog.keys import normalize_key
    if Category.query.filter_by(parent_id=None, name_key=normalize_key(name)).first() or Category.query.filter_by(name=name).first():
        return jsonify({'error': 'Категорія вже існує'}), 400
    cat = Category(name=name)
    db.session.add(cat)
    try:
        db.session.commit()
    except Exception:   # race with the unique index (name_key / slug)
        db.session.rollback()
        return jsonify({'error': 'Категорія вже існує'}), 400
    return jsonify({'id': cat.id, 'name': cat.name})

# === SEARCH API ===
@app.route('/api/search', methods=['GET'])
def search_products():
    """Live suggestions in the header: same matching rules as the catalog (catalog/storefront.py)."""
    import storefront_ui
    from catalog import storefront as sf
    query = ' '.join((request.args.get('q') or '').split())
    if len(query) < 2:
        return jsonify([])
    found = sf.query_catalog(catalog_ns, {'q': query}, per_page=8)['products']
    return jsonify([{'id': p.id, 'name': p.name, 'brand': storefront_ui.brand_name(p), 'price': p.availability['price'],
                     'price_from': p.availability['price_from'], 'state': p.availability['state'], 'image_url': p.main_image or '',
                     'url': url_for('product', slug_or_id=p.slug or p.id), 'kind': storefront_ui.garment_kind(p)} for p in found])

# === SITEMAP ===
@app.route('/robots.txt')
def robots_txt():
    return app.send_static_file('robots.txt')      # crawlers only look at the site root

@app.route('/sitemap.xml')
def sitemap():
    from flask import make_response
    
    pages = []
    # Статичні сторінки
    static_pages = ['index', 'catalog', 'brands', 'about', 'contacts', 'delivery_page', 'returns_page', 'oferta_page', 'privacy_page', 'blog_list']
    for page in static_pages:
        pages.append({
            'loc': url_for(page, _external=True),
            'lastmod': datetime.utcnow().strftime('%Y-%m-%d'),
            'changefreq': 'weekly',
            'priority': '0.8'
        })
    
    # Товари
    products = Product.query.all()
    for product in products:
        pages.append({
            'loc': url_for('product', slug_or_id=product.slug or str(product.id), _external=True),
            'lastmod': product.created_at.strftime('%Y-%m-%d'),
            'changefreq': 'daily',
            'priority': '1.0'
        })
    
    # Блог
    posts = BlogPost.query.filter_by(published=True).all()
    for post in posts:
        pages.append({
            'loc': url_for('blog_post', slug=post.slug, _external=True),
            'lastmod': post.created_at.strftime('%Y-%m-%d'),
            'changefreq': 'monthly',
            'priority': '0.6'
        })
    
    sitemap_xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    sitemap_xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    
    for page in pages:
        sitemap_xml += '  <url>\n'
        sitemap_xml += f'    <loc>{page["loc"]}</loc>\n'
        sitemap_xml += f'    <lastmod>{page["lastmod"]}</lastmod>\n'
        sitemap_xml += f'    <changefreq>{page["changefreq"]}</changefreq>\n'
        sitemap_xml += f'    <priority>{page["priority"]}</priority>\n'
        sitemap_xml += '  </url>\n'
    
    sitemap_xml += '</urlset>'
    
    response = make_response(sitemap_xml)
    response.headers['Content-Type'] = 'application/xml'
    return response

# === ERROR HANDLERS ===
@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_server_error(e):
    return render_template('500.html'), 500

@app.errorhandler(403)
def forbidden(e):
    return render_template('403.html'), 403

if __name__ == '__main__':
    with app.app_context():
        fix_shoe_sizes()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
