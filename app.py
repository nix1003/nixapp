from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash, send_file
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from flask_sqlalchemy import SQLAlchemy
import os
import json
import io
import shutil
import zipfile
import tempfile
import subprocess
import hmac
import secrets
import email
import email.policy
import email.utils
import re
import urllib.request
import urllib.error
import base64
from urllib.parse import urlsplit, urlunsplit
from datetime import datetime, timezone
from sqlalchemy import text, func, select, insert, inspect

# Initialize Flask app
app = Flask(__name__, instance_relative_config=True)
# Session secret comes from the SECRET_KEY environment variable (set it on Render).
# Locally, a random key is used if none is set (you'll just get logged out on restart).
import sys
print(f"[nixapp] startup: RENDER={'yes' if os.environ.get('RENDER') else 'no'}, "
      f"SECRET_KEY={'set' if os.environ.get('SECRET_KEY') else 'MISSING'}, "
      f"ADMINS={'set' if os.environ.get('ADMINS') else 'MISSING'}", file=sys.stderr, flush=True)
_secret = os.environ.get("SECRET_KEY", "").strip()
if not _secret:
    print("[nixapp] WARNING: SECRET_KEY not set; using a temporary random key", file=sys.stderr, flush=True)
    _secret = os.urandom(32).hex()
app.secret_key = _secret
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Show times in Eastern time (EST/EDT). Times are stored in the database as UTC.
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:
    from datetime import timedelta
    EASTERN = timezone(timedelta(hours=-5), "EST")

def to_eastern(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EASTERN)

@app.template_filter("est")
def est_filter(dt, fmt="%b %d, %Y %I:%M %p"):
    """Usage in templates: {{ some_time|est }}  ->  'Nov 19, 2026 01:21 PM EST'"""
    local = to_eastern(dt)
    if local is None:
        return ""
    return f"{local.strftime(fmt)} {local.strftime('%Z')}"

# Database: use DATABASE_URL (free hosted Postgres) if set, otherwise a local SQLite file
_db_url = os.environ.get("DATABASE_URL", "").strip()
if _db_url:
    # use the psycopg2 driver (the one in requirements.txt)
    for _prefix in ("postgres://", "postgresql://"):
        if _db_url.startswith(_prefix):
            _db_url = "postgresql+psycopg2://" + _db_url[len(_prefix):]
            break
    app.config["SQLALCHEMY_DATABASE_URI"] = _db_url
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
    print("[nixapp] database: hosted Postgres (DATABASE_URL)", file=sys.stderr, flush=True)
elif os.path.isdir("/mnt/data") and os.access("/mnt/data", os.W_OK):
    # Render persistent disk is attached
    db_path = "/mnt/data/inventory.db"
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    print("[nixapp] database: SQLite on persistent disk (/mnt/data)", file=sys.stderr, flush=True)
else:
    db_path = os.path.join(app.instance_path, "inventory.db")
    os.makedirs(app.instance_path, exist_ok=True)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    if os.environ.get("RENDER"):
        print("[nixapp] WARNING: no DATABASE_URL and no disk; using a temporary SQLite file (changes will be lost on redeploy)", file=sys.stderr, flush=True)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Production cookie settings
app.config["SESSION_COOKIE_DOMAIN"] = "nixapp.org"
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Initialize database
db = SQLAlchemy(app)

# Accounts come from environment variables, as comma-separated username:hash pairs:
#   ADMINS = username:hash,username2:hash2   (full admins: inventory, downloads, email)
#   USERS  = username:hash,username2:hash2   (jr admins: email pages only)
# Make a hash with:
#   python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('NEW_PASSWORD'))"
# If neither is set, nobody can log in.
def _load_accounts(var_name):
    accounts = {}
    for entry in os.environ.get(var_name, "").split(","):
        name, sep, pw_hash = entry.strip().partition(":")
        if name and sep and pw_hash:
            accounts[name] = pw_hash
    return accounts

ADMINS = _load_accounts("ADMINS")
USERS = _load_accounts("USERS")
# If a name appears in both, the admin account wins.
USERS = {name: h for name, h in USERS.items() if name not in ADMINS}
print(f"[nixapp] admin accounts loaded: {sorted(ADMINS)}", file=sys.stderr, flush=True)
print(f"[nixapp] jr admin accounts loaded: {sorted(USERS)}", file=sys.stderr, flush=True)

# Database model
class InventoryItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Float, default=0.0)
    url = db.Column(db.String(255))

class EmailMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    to_addr = db.Column(db.String(320), nullable=False, index=True)
    from_addr = db.Column(db.String(320))
    subject = db.Column(db.String(500))
    received_at = db.Column(db.DateTime, nullable=False, index=True)
    text_body = db.Column(db.Text)
    html_body = db.Column(db.Text)
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    is_archived = db.Column(db.Boolean, default=False, nullable=False)
    message_id = db.Column(db.String(500))

class SentEmail(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    from_addr = db.Column(db.String(320), nullable=False)
    to_addrs = db.Column(db.String(2000), nullable=False)
    subject = db.Column(db.String(500))
    text_body = db.Column(db.Text)
    sent_at = db.Column(db.DateTime, nullable=False, index=True)
    provider_id = db.Column(db.String(200))

class PlaidItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.String(255), unique=True)
    access_token = db.Column(db.Text, nullable=False)
    institution_name = db.Column(db.String(255))
    cursor = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False)
    owner = db.Column(db.String(64), index=True)

class PlaidTransaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.String(255), unique=True, index=True)
    account_id = db.Column(db.String(255))
    name = db.Column(db.String(500))
    merchant_name = db.Column(db.String(255))
    amount = db.Column(db.Float)                 # Plaid sign: positive = money out (spending), negative = money in (income)
    date = db.Column(db.String(10), index=True)  # 'YYYY-MM-DD'
    category = db.Column(db.String(255))
    pending = db.Column(db.Boolean, default=False)
    edited = db.Column(db.Boolean, default=False, nullable=False)   # user changed the numbers; don't let sync overwrite
    hidden = db.Column(db.Boolean, default=False, nullable=False)   # user deleted it from the list
    owner = db.Column(db.String(64), index=True)

class BudgetItem(db.Model):
    # A manually-added bill or income source the user controls.
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False)      # 'bill' or 'income'
    name = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Float, nullable=False)         # per-occurrence, positive
    frequency = db.Column(db.String(20), nullable=False) # Weekly/Biweekly/Monthly/Quarterly/Yearly
    category = db.Column(db.String(60))
    owner = db.Column(db.String(64), index=True)

class IgnoredRecurring(db.Model):
    # Auto-detected recurring items the user chose to hide.
    id = db.Column(db.Integer, primary_key=True)
    merchant_key = db.Column(db.String(160), index=True)
    name = db.Column(db.String(120))
    owner = db.Column(db.String(64), index=True)

class BudgetLimit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(60), index=True)
    monthly_limit = db.Column(db.Float)
    owner = db.Column(db.String(64), index=True)

class Setting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(60), index=True)
    value = db.Column(db.Text)
    owner = db.Column(db.String(64), index=True)

class ManualAccount(db.Model):
    # An account the user adds by hand (not bank-connected) with a ballpark balance.
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    balance = db.Column(db.Float, default=0.0)
    owner = db.Column(db.String(64), index=True)

class MerchantCategory(db.Model):
    # User-set category for a merchant; applies to every charge from that merchant.
    id = db.Column(db.Integer, primary_key=True)
    merchant_key = db.Column(db.String(160), index=True)
    category = db.Column(db.String(60))
    owner = db.Column(db.String(64), index=True)

class Member(db.Model):
    # Public self-service accounts for the workout + food pages. Separate from the
    # env-var ADMINS/USERS logins. New sign-ups start "pending" until an admin approves.
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(320), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), default="pending")  # pending | approved | disabled
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

class WorkoutEntry(db.Model):
    # Per-user workout schedule. owner is the account key (same scheme as budget).
    id = db.Column(db.Integer, primary_key=True)
    owner = db.Column(db.String(64), index=True)
    day = db.Column(db.String(10))         # Monday..Sunday
    time = db.Column(db.String(20))        # optional, free text e.g. "6:00 AM"
    title = db.Column(db.String(120))      # exercise name
    category = db.Column(db.String(30))    # Back day / Leg day / Arm day / Cardio / Abs ...
    machine = db.Column(db.String(120))    # machine / equipment
    muscle = db.Column(db.String(80))      # muscle focus
    reps = db.Column(db.String(40))        # e.g. "3 x 10"
    weight = db.Column(db.String(40))      # e.g. "120 lbs"
    detail = db.Column(db.Text)            # optional notes
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

class MealEntry(db.Model):
    # Per-user meal / diet plan.
    id = db.Column(db.Integer, primary_key=True)
    owner = db.Column(db.String(64), index=True)
    day = db.Column(db.String(10))         # Monday..Sunday
    meal = db.Column(db.String(20))        # Breakfast / Lunch / Dinner / Snack
    name = db.Column(db.String(160))
    detail = db.Column(db.Text)            # ingredients / prep notes
    calories = db.Column(db.Integer)       # optional
    protein = db.Column(db.Integer)        # optional, grams
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

class Note(db.Model):
    # Private per-user notes. owner is the account key; only that user ever sees them.
    id = db.Column(db.Integer, primary_key=True)
    owner = db.Column(db.String(64), index=True)
    title = db.Column(db.String(200))
    body = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

class Trade(db.Model):
    # Private per-user trading journal entries.
    id = db.Column(db.Integer, primary_key=True)
    owner = db.Column(db.String(64), index=True)
    ticker = db.Column(db.String(12))
    kind = db.Column(db.String(16))        # Watch / Buy / Sell / Research / Note
    opt_type = db.Column(db.String(10))    # Call / Put / Shares
    strike = db.Column(db.String(20))      # strike price (options)
    expiration = db.Column(db.String(20))  # expiration date (options)
    shares = db.Column(db.String(20))      # quantity: contracts (options) or shares
    price = db.Column(db.String(20))       # option premium per contract (or share price)
    delta = db.Column(db.String(20))       # option delta (0-1) for stock->premium conversion
    stock_entry = db.Column(db.String(20)) # underlying price at entry (chart level)
    take_profit = db.Column(db.String(20)) # target: underlying price (chart level)
    stop_loss = db.Column(db.String(20))   # stop: underlying price (chart level)
    notes = db.Column(db.Text)
    pnl = db.Column(db.String(20))         # realized profit/loss, set when archived
    archived = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class ShortLink(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    owner = db.Column(db.String(40), index=True)
    slug = db.Column(db.String(40), index=True)
    target = db.Column(db.Text)
    clicks = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

# Create tables, and load inventory_seed.json the first time the database is empty
def _init_db():
    seed_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory_seed.json")
    with app.app_context():
        with db.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                # stops two gunicorn workers from seeding at the same time
                conn.execute(text("SELECT pg_advisory_xact_lock(482611)"))
            db.metadata.create_all(conn)
            table = InventoryItem.__table__
            count = conn.execute(select(func.count()).select_from(table)).scalar()
            if count == 0 and os.path.exists(seed_path):
                with open(seed_path, encoding="utf-8") as f:
                    items = json.load(f)
                rows = [{
                    "name": i["name"],
                    "quantity": int(i["quantity"]),
                    "price": float(i.get("price") or 0),
                    "url": i.get("url") or "",
                } for i in items]
                if rows:
                    conn.execute(insert(table), rows)
                print(f"[nixapp] loaded {len(rows)} items from inventory_seed.json", file=sys.stderr, flush=True)

    # Add columns that were introduced after the email table was first created
    with app.app_context():
        try:
            with db.engine.begin() as conn:
                existing = {c["name"] for c in inspect(conn).get_columns("email_message")}
                false_default = "false" if conn.dialect.name == "postgresql" else "0"
                if "is_archived" not in existing:
                    conn.execute(text(f"ALTER TABLE email_message ADD COLUMN is_archived BOOLEAN NOT NULL DEFAULT {false_default}"))
                    print("[nixapp] added column email_message.is_archived", file=sys.stderr, flush=True)
                if "message_id" not in existing:
                    conn.execute(text("ALTER TABLE email_message ADD COLUMN message_id VARCHAR(500)"))
                    print("[nixapp] added column email_message.message_id", file=sys.stderr, flush=True)
        except Exception as e:
            # another worker may have added the column at the same moment
            print(f"[nixapp] column check: {e}", file=sys.stderr, flush=True)

    with app.app_context():
        try:
            with db.engine.begin() as conn:
                existing = {c["name"] for c in inspect(conn).get_columns("plaid_transaction")}
                false_default = "false" if conn.dialect.name == "postgresql" else "0"
                for col in ("edited", "hidden"):
                    if col not in existing:
                        conn.execute(text(f"ALTER TABLE plaid_transaction ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT {false_default}"))
                        print(f"[nixapp] added column plaid_transaction.{col}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[nixapp] plaid_transaction column check: {e}", file=sys.stderr, flush=True)

def _migrate_budget_owner():
    """One-time, in-place upgrade so budget data is per-user. Adds an `owner`
    column to every budget table, and rebuilds budget_limit/setting (which had a
    single-column UNIQUE that would stop two people sharing a category/key).
    Safe to run every boot: it only acts on tables that don't yet have `owner`."""
    add_only = ("plaid_item", "plaid_transaction", "budget_item",
                "ignored_recurring", "manual_account", "merchant_category")
    rebuild = {
        "budget_limit": (
            'CREATE TABLE budget_limit (id INTEGER NOT NULL PRIMARY KEY, category VARCHAR(60), monthly_limit FLOAT, owner VARCHAR(64))',
            'INSERT INTO budget_limit (id, category, monthly_limit) SELECT id, category, monthly_limit FROM budget_limit_old'),
        "setting": (
            'CREATE TABLE setting (id INTEGER NOT NULL PRIMARY KEY, "key" VARCHAR(60), value TEXT, owner VARCHAR(64))',
            'INSERT INTO setting (id, "key", value) SELECT id, "key", value FROM setting_old'),
    }
    with app.app_context():
        with db.engine.begin() as conn:
            dialect = conn.dialect.name
            def has_owner(t):
                try:
                    return any(c["name"] == "owner" for c in inspect(conn).get_columns(t))
                except Exception:
                    return True  # table missing -> nothing to migrate
            tables = set(inspect(conn).get_table_names())
            for t in add_only:
                if t in tables and not has_owner(t):
                    conn.execute(text(f"ALTER TABLE {t} ADD COLUMN owner VARCHAR(64)"))
            for t, (create_sql, copy_sql) in rebuild.items():
                if t in tables and not has_owner(t):
                    if dialect == "sqlite":
                        conn.execute(text(f"ALTER TABLE {t} RENAME TO {t}_old"))
                        conn.execute(text(create_sql))
                        conn.execute(text(copy_sql))
                        conn.execute(text(f"DROP TABLE {t}_old"))
                    else:
                        conn.execute(text(f"ALTER TABLE {t} ADD COLUMN owner VARCHAR(64)"))

def _migrate_workout_fields():
    """Add the structured workout columns if an older workout_entry table exists
    without them. New installs already have them via create_all."""
    cols = {"category": "VARCHAR(30)", "machine": "VARCHAR(120)", "muscle": "VARCHAR(80)",
            "reps": "VARCHAR(40)", "weight": "VARCHAR(40)"}
    with app.app_context():
        with db.engine.begin() as conn:
            tables = set(inspect(conn).get_table_names())
            if "workout_entry" in tables:
                existing = {c["name"] for c in inspect(conn).get_columns("workout_entry")}
                for name, typ in cols.items():
                    if name not in existing:
                        conn.execute(text(f"ALTER TABLE workout_entry ADD COLUMN {name} {typ}"))
            if "meal_entry" in tables:
                mcols = {c["name"] for c in inspect(conn).get_columns("meal_entry")}
                if "protein" not in mcols:
                    conn.execute(text("ALTER TABLE meal_entry ADD COLUMN protein INTEGER"))
            if "trade" in tables:
                tcols = {c["name"] for c in inspect(conn).get_columns("trade")}
                for name in ("opt_type", "strike", "expiration", "take_profit",
                             "stop_loss", "delta", "stock_entry", "pnl"):
                    if name not in tcols:
                        conn.execute(text(f"ALTER TABLE trade ADD COLUMN {name} VARCHAR(20)"))
                if "archived" not in tcols:
                    conn.execute(text("ALTER TABLE trade ADD COLUMN archived BOOLEAN DEFAULT 0"))

_init_db()
_migrate_budget_owner()
_migrate_workout_fields()

# Routes
@app.route('/')
def home():
    return render_template('index.html')

@app.route('/inventory')
def inventory():
    is_admin = session.get('user_type') == 'admin'
    username = session.get('username') if is_admin else None
    return render_template('inventory.html', is_admin=is_admin, username=username, logged_in=_is_logged_in())

@app.route('/api/inventory')
def api_inventory():
    items = InventoryItem.query.all()
    return jsonify([{ 'id': item.id, 'name': item.name, 'quantity': item.quantity, 'price': item.price, 'url': item.url } for item in items])

@app.route('/api/update', methods=['POST'])
def update_item():
    if session.get('user_type') != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json()
    item = InventoryItem.query.get(data['id'])
    if not item:
        return jsonify({'error': 'Item not found'}), 404

    item.name = data['name']
    item.quantity = data['quantity']
    item.price = data.get('price', 0)
    item.url = data.get('url', "")
    db.session.commit()

    return jsonify({'status': 'success'})

# ---- URL shortener ---------------------------------------------------------
_SLUG_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"  # no look-alike chars


def _gen_slug(n=6):
    return ''.join(secrets.choice(_SLUG_ALPHABET) for _ in range(n))


def _unique_slug():
    for _ in range(25):
        s = _gen_slug()
        if not ShortLink.query.filter_by(slug=s).first():
            return s
    return _gen_slug(9)


@app.route('/short', methods=['GET', 'POST'])
def short():
    if not _is_logged_in():
        return redirect(url_for('login'))
    if request.method == 'POST':
        target = (request.form.get('target') or '').strip()
        if target.lower().startswith(('javascript:', 'data:', 'vbscript:', 'file:')):
            flash('Only http:// and https:// links are allowed.')
            return redirect(url_for('short'))
        if '://' not in target:
            target = 'https://' + target
        sp = urlsplit(target)
        if sp.scheme.lower() not in ('http', 'https') or not sp.netloc:
            flash('Enter a valid http:// or https:// link.')
            return redirect(url_for('short'))
        custom = (request.form.get('slug') or '').strip()
        if custom:
            if not re.match(r'^[A-Za-z0-9_-]{1,32}$', custom):
                flash('Alias can only use letters, numbers, - and _.')
                return redirect(url_for('short'))
            if ShortLink.query.filter_by(slug=custom).first():
                flash('That alias is already taken \u2014 pick another.')
                return redirect(url_for('short'))
            slug = custom
        else:
            slug = _unique_slug()
        db.session.add(ShortLink(owner=_account_key(), slug=slug, target=target,
                                 clicks=0, created_at=datetime.now(timezone.utc)))
        db.session.commit()
        flash('Short link created: /go/%s' % slug)
        return redirect(url_for('short'))
    links = ShortLink.query.filter_by(owner=_account_key()).all()
    links.sort(key=lambda l: (l.created_at or datetime.min), reverse=True)
    return render_template('short.html', links=links)


@app.route('/go/<slug>')
def go(slug):
    link = ShortLink.query.filter_by(slug=slug).first()
    if not link:
        return 'Short link not found.', 404
    try:
        link.clicks = (link.clicks or 0) + 1
        db.session.commit()
    except Exception:
        db.session.rollback()
    return redirect(link.target, code=302)


@app.route('/short/delete/<int:lid>', methods=['POST'])
def short_delete(lid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    link = ShortLink.query.filter_by(id=lid, owner=_account_key()).first()
    if link:
        db.session.delete(link)
        db.session.commit()
    return redirect(url_for('short'))


# ---- File converter (audio/video) via ffmpeg -------------------------------
CONVERT_TARGETS = ["mp3", "wav", "m4a", "aac", "ogg", "flac",
                   "mp4", "mov", "webm", "mkv", "gif"]
_CONVERT_ARGS = {
    "mp3":  ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"],
    "wav":  ["-vn"],
    "m4a":  ["-vn", "-c:a", "aac", "-b:a", "192k"],
    "aac":  ["-vn", "-c:a", "aac", "-b:a", "192k"],
    "ogg":  ["-vn", "-c:a", "libvorbis"],
    "flac": ["-vn"],
    "mp4":  ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-movflags", "+faststart"],
    "mov":  ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac"],
    "webm": ["-c:v", "libvpx-vp9", "-b:v", "1M", "-c:a", "libopus"],
    "mkv":  ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac"],
    "gif":  ["-vf", "fps=12,scale=480:-1:flags=lanczos"],
}
_CONVERT_MAX_FILES = 20


def _ffmpeg_exe():
    """Prefer the pip-bundled static ffmpeg (imageio-ffmpeg) so no system
    install is needed on the host; fall back to a system ffmpeg if present."""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


@app.route('/convert', methods=['GET', 'POST'])
def convert():
    if not _is_logged_in():
        return redirect(url_for('login'))

    if request.method == 'POST':
        target = (request.form.get('target') or '').lower().strip()
        if target not in CONVERT_TARGETS:
            flash('Pick a valid output format.')
            return redirect(url_for('convert'))
        files = [f for f in request.files.getlist('files') if f and f.filename]
        if not files:
            flash('Choose at least one file to convert.')
            return redirect(url_for('convert'))
        files = files[:_CONVERT_MAX_FILES]

        ffmpeg = _ffmpeg_exe()
        workdir = tempfile.mkdtemp(prefix='nixconv_')
        try:
            outputs, errors = [], []
            for idx, f in enumerate(files):
                safe = secure_filename(f.filename) or ('file%d' % idx)
                inpath = os.path.join(workdir, 'in_%d_%s' % (idx, safe))
                f.save(inpath)
                base = os.path.splitext(safe)[0] or ('file%d' % idx)
                outname = '%s.%s' % (base, target)
                outpath = os.path.join(workdir, 'out_%d_%s' % (idx, outname))
                cmd = [ffmpeg, '-y', '-nostdin', '-i', inpath] + _CONVERT_ARGS.get(target, []) + [outpath]
                try:
                    proc = subprocess.run(cmd, capture_output=True, timeout=300)
                    if proc.returncode == 0 and os.path.exists(outpath) and os.path.getsize(outpath) > 0:
                        outputs.append((outname, outpath))
                    else:
                        errors.append(f.filename)
                except subprocess.TimeoutExpired:
                    errors.append(f.filename + ' (timed out)')

            if not outputs:
                flash('Could not convert: ' + (', '.join(errors) if errors else 'unknown error') +
                      '. That format may not be convertible to ' + target + '.')
                return redirect(url_for('convert'))

            if len(outputs) == 1:
                name, path = outputs[0]
                with open(path, 'rb') as fh:
                    data = fh.read()
                return send_file(io.BytesIO(data), as_attachment=True, download_name=name)

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                for name, path in outputs:
                    z.write(path, name)
            buf.seek(0)
            return send_file(buf, as_attachment=True,
                             download_name='converted.zip', mimetype='application/zip')
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    return render_template('convert.html', targets=CONVERT_TARGETS)


@app.route('/downloads', methods=['GET', 'POST'])
def downloads():
    is_admin = session.get('user_type') == 'admin'
    upload_dir = os.path.join('static', 'uploads')
    os.makedirs(upload_dir, exist_ok=True)

    if request.method == 'POST':
        if not is_admin:
            flash('You must be an admin to upload.')
            return redirect(url_for('login'))
        uploaded_files = request.files.getlist('file')
        saved = 0
        for uploaded_file in uploaded_files:
            safe_name = secure_filename(uploaded_file.filename) if uploaded_file else ''
            if safe_name:
                uploaded_file.save(os.path.join(upload_dir, safe_name))
                saved += 1
        if saved:
            flash('Uploaded %d file%s.' % (saved, '' if saved == 1 else 's'))
        else:
            flash('No valid files selected.')

    files = os.listdir(upload_dir)
    return render_template('downloads.html', is_admin=is_admin, files=files)


@app.route('/downloads/all')
def downloads_all():
    upload_dir = os.path.join('static', 'uploads')
    names = []
    if os.path.isdir(upload_dir):
        names = [n for n in os.listdir(upload_dir)
                 if os.path.isfile(os.path.join(upload_dir, n))]
    if not names:
        flash('No files to download.')
        return redirect(url_for('downloads'))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(os.path.join(upload_dir, n), n)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name='nixapp-files.zip', mimetype='application/zip')

# <-- Added: Delete uploaded file route
@app.route('/delete-file', methods=['POST'])
def delete_file():
    if session.get('user_type') != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    filename = request.form.get('filename')
    if not filename:
        flash('No file specified.')
        return redirect(url_for('downloads'))

    filename = secure_filename(filename)
    if not filename:
        flash('Invalid file name.')
        return redirect(url_for('downloads'))

    file_path = os.path.join('static', 'uploads', filename)
    if os.path.exists(file_path):
        os.remove(file_path)
        flash(f'File "{filename}" deleted successfully.')
    else:
        flash(f'File "{filename}" not found.')

    return redirect(url_for('downloads'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('user_type') in ('admin', 'user', 'member'):
        return redirect(url_for('home'))

    error = None
    if request.method == 'POST':
        user = request.form['username'].strip()
        password = request.form['password']

        if user in ADMINS and check_password_hash(ADMINS[user], password):
            session['user_type'] = 'admin'
            session['username'] = user
            session['account_key'] = 'u:' + user
            session.permanent = True
            return redirect(url_for('home'))
        elif user in USERS and check_password_hash(USERS[user], password):
            session['user_type'] = 'user'
            session['username'] = user
            session['account_key'] = 'u:' + user
            session.permanent = True
            return redirect(url_for('home'))
        else:
            member = Member.query.filter(func.lower(Member.email) == user.lower()).first()
            if member and check_password_hash(member.password_hash, password):
                if member.status == 'approved':
                    session['user_type'] = 'member'
                    session['username'] = member.email
                    session['account_key'] = 'm:%d' % member.id
                    session.permanent = True
                    return redirect(url_for('home'))
                elif member.status == 'pending':
                    error = "Your account is awaiting approval."
                else:
                    error = "This account has been disabled. Contact the site owner."
            else:
                error = "Invalid credentials. Please try again."

    return render_template('login.html', error=error)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if session.get('user_type') in ('admin', 'user', 'member'):
        return redirect(url_for('home'))
    error, done = None, False
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        pw = request.form.get('password') or ''
        pw2 = request.form.get('confirm') or ''
        if not _EMAIL_RE.match(email):
            error = "Please enter a valid email address."
        elif len(pw) < 8:
            error = "Password must be at least 8 characters."
        elif pw != pw2:
            error = "The passwords don't match."
        elif email in ADMINS or email in USERS or Member.query.filter(func.lower(Member.email) == email).first():
            error = "An account with that email already exists."
        else:
            db.session.add(Member(email=email, password_hash=generate_password_hash(pw), status="pending"))
            db.session.commit()
            done = True
    return render_template('signup.html', error=error, done=done)

@app.route('/members')
def members():
    if not _is_admin():
        return redirect(url_for('login'))
    pending = Member.query.filter_by(status='pending').order_by(Member.created_at.desc()).all()
    active = Member.query.filter(Member.status != 'pending').order_by(Member.email.asc()).all()
    return render_template('members.html', pending=pending, active=active)

@app.route('/members/<int:member_id>/<action>', methods=['POST'])
def member_action(member_id, action):
    if not _is_admin():
        return redirect(url_for('login'))
    m = Member.query.get(member_id)
    if m:
        if action == 'approve':
            m.status = 'approved'; db.session.commit(); flash(f"Approved {m.email}.")
        elif action in ('reject', 'disable'):
            m.status = 'disabled'; db.session.commit()
            flash(f"{'Rejected' if action == 'reject' else 'Disabled'} {m.email}.")
        elif action == 'enable':
            m.status = 'approved'; db.session.commit(); flash(f"Re-enabled {m.email}.")
        elif action == 'delete':
            db.session.delete(m); db.session.commit(); flash(f"Removed {m.email}.")
    return redirect(url_for('members'))

@app.route('/api/add', methods=['POST'])
def api_add_item():
    if session.get('user_type') != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json()
    new_item = InventoryItem(
        name=data.get("name"),
        quantity=data.get("quantity"),
        price=data.get("price", 0),
        url=data.get("url", "")
    )
    db.session.add(new_item)
    db.session.commit()

    return jsonify({'status': 'success'})

@app.route('/api/delete', methods=['POST'])
def api_delete_item():
    if session.get('user_type') != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json()
    item = InventoryItem.query.get(data.get("id"))
    if item:
        db.session.delete(item)
        db.session.commit()

    return jsonify({'status': 'success'})

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))

@app.route('/stremioguide')
def stremioguide():
    return render_template('stremioguide.html')


# ---------------- Email inbox ---------------- #
# Cloudflare Email Routing (catch-all) -> Email Worker -> POST /api/inbound-email
# The worker must send the same secret as the INBOUND_EMAIL_SECRET environment variable.
EMAIL_DOMAIN = os.environ.get("EMAIL_DOMAIN", "nixapp.org")
MAX_INBOUND_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_BODY_CHARS = 500_000

def _is_admin():
    return session.get('user_type') == 'admin'

def _is_staff():
    # Full admins and jr admins can both reach the email pages.
    return session.get('user_type') in ('admin', 'user')

def _is_logged_in():
    # Any signed-in account, including approved members (workout + food pages).
    return session.get('user_type') in ('admin', 'user', 'member')

def _account_key():
    # Stable per-account id that owns a person's budget data. Set at login; derived
    # here as a fallback for sessions created before that field existed.
    k = session.get('account_key')
    if k:
        return k
    ut = session.get('user_type'); un = (session.get('username') or '')
    if ut in ('admin', 'user'):
        return 'u:' + un
    if ut == 'member' and un:
        mem = Member.query.filter(func.lower(Member.email) == un.lower()).first()
        if mem:
            return 'm:%d' % mem.id
    return None

def _claim_unowned(key):
    # First admin to open the budget after the multi-user upgrade claims all the
    # pre-existing (un-owned) budget rows. Runs once; afterwards there are none.
    if not key:
        return
    claimed = False
    for Model in (PlaidItem, PlaidTransaction, BudgetItem, IgnoredRecurring,
                  BudgetLimit, ManualAccount, MerchantCategory, Setting):
        for r in Model.query.filter(Model.owner.is_(None)).all():
            r.owner = key; claimed = True
    if claimed:
        db.session.commit()

def _clean_addr(value, limit=320):
    _, addr = email.utils.parseaddr(value or "")
    return (addr or value or "").strip().lower()[:limit]

def _extract_bodies(msg):
    text_body, html_body = None, None
    try:
        part = msg.get_body(preferencelist=('plain',))
        if part is not None:
            text_body = part.get_content()
    except Exception:
        pass
    try:
        part = msg.get_body(preferencelist=('html',))
        if part is not None:
            html_body = part.get_content()
    except Exception:
        pass
    if text_body:
        text_body = text_body[:MAX_BODY_CHARS]
    if html_body:
        html_body = html_body[:MAX_BODY_CHARS]
    return text_body, html_body

@app.route('/api/inbound-email', methods=['POST'])
def inbound_email():
    expected = os.environ.get("INBOUND_EMAIL_SECRET", "")
    provided = request.headers.get("X-Inbound-Secret", "")
    if not expected:
        return jsonify({'error': 'Inbound email not configured'}), 503
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        return jsonify({'error': 'Unauthorized'}), 403
    if (request.content_length or 0) > MAX_INBOUND_BYTES:
        return jsonify({'error': 'Too large'}), 413

    raw = request.get_data(cache=False)
    if not raw or len(raw) > MAX_INBOUND_BYTES:
        return jsonify({'error': 'Bad request'}), 400

    msg = email.message_from_bytes(raw, policy=email.policy.default)
    to_addr = _clean_addr(request.headers.get("X-Envelope-To") or msg.get('To', ''))
    from_addr = _clean_addr(request.headers.get("X-Envelope-From") or msg.get('From', ''))
    subject = str(msg.get('Subject', '') or '')[:500]
    text_body, html_body = _extract_bodies(msg)

    if not to_addr:
        return jsonify({'error': 'No recipient'}), 400

    db.session.add(EmailMessage(
        to_addr=to_addr,
        from_addr=from_addr,
        subject=subject,
        received_at=datetime.now(timezone.utc).replace(tzinfo=None),
        text_body=text_body,
        html_body=html_body,
        message_id=str(msg.get('Message-ID', '') or '').strip()[:500] or None,
    ))
    db.session.commit()
    return jsonify({'status': 'stored'})

@app.route('/inbox')
def inbox():
    if not _is_staff():
        return redirect(url_for('login'))
    rows = db.session.query(
        EmailMessage.to_addr,
        func.count(EmailMessage.id),
        func.max(EmailMessage.received_at),
        func.sum(db.case((EmailMessage.is_read == False, 1), else_=0)),
    ).filter(EmailMessage.is_archived == False).group_by(EmailMessage.to_addr).order_by(func.max(EmailMessage.received_at).desc()).all()
    addresses = [{'addr': r[0], 'count': r[1], 'latest': r[2], 'unread': int(r[3] or 0)} for r in rows]
    new_address = f"{secrets.token_hex(5)}@{EMAIL_DOMAIN}"
    archived_count = EmailMessage.query.filter_by(is_archived=True).count()
    return render_template('inbox.html', addresses=addresses, new_address=new_address, domain=EMAIL_DOMAIN,
                           archived_count=archived_count, can_send=bool(os.environ.get("RESEND_API_KEY")))

@app.route('/inbox/address/<path:addr>')
def inbox_address(addr):
    if not _is_staff():
        return redirect(url_for('login'))
    addr = addr.strip().lower()
    messages = EmailMessage.query.filter_by(to_addr=addr, is_archived=False).order_by(EmailMessage.received_at.desc()).all()
    return render_template('inbox_address.html', addr=addr, messages=messages)

@app.route('/inbox/message/<int:msg_id>')
def inbox_message(msg_id):
    if not _is_staff():
        return redirect(url_for('login'))
    msg = db.session.get(EmailMessage, msg_id)
    if not msg:
        return redirect(url_for('inbox'))
    if not msg.is_read:
        msg.is_read = True
        db.session.commit()
    return render_template('inbox_message.html', msg=msg, can_send=bool(os.environ.get("RESEND_API_KEY")))

@app.route('/inbox/message/<int:msg_id>/delete', methods=['POST'])
def inbox_delete_message(msg_id):
    if not _is_staff():
        return jsonify({'error': 'Unauthorized'}), 403
    msg = db.session.get(EmailMessage, msg_id)
    addr = msg.to_addr if msg else None
    if msg:
        db.session.delete(msg)
        db.session.commit()
    if addr and EmailMessage.query.filter_by(to_addr=addr, is_archived=False).count():
        return redirect(url_for('inbox_address', addr=addr))
    return redirect(url_for('inbox'))

@app.route('/inbox/address/<path:addr>/delete', methods=['POST'])
def inbox_delete_address(addr):
    if not _is_staff():
        return jsonify({'error': 'Unauthorized'}), 403
    EmailMessage.query.filter_by(to_addr=addr.strip().lower()).delete()
    db.session.commit()
    return redirect(url_for('inbox'))

@app.route('/inbox/message/<int:msg_id>/archive', methods=['POST'])
def inbox_archive_message(msg_id):
    if not _is_staff():
        return jsonify({'error': 'Unauthorized'}), 403
    msg = db.session.get(EmailMessage, msg_id)
    if not msg:
        return redirect(url_for('inbox'))
    msg.is_archived = True
    msg.is_read = True
    db.session.commit()
    flash('Email archived.')
    if EmailMessage.query.filter_by(to_addr=msg.to_addr, is_archived=False).count():
        return redirect(url_for('inbox_address', addr=msg.to_addr))
    return redirect(url_for('inbox'))

@app.route('/inbox/message/<int:msg_id>/unarchive', methods=['POST'])
def inbox_unarchive_message(msg_id):
    if not _is_staff():
        return jsonify({'error': 'Unauthorized'}), 403
    msg = db.session.get(EmailMessage, msg_id)
    if msg:
        msg.is_archived = False
        db.session.commit()
        flash('Moved back to inbox.')
    return redirect(url_for('inbox_archived'))

@app.route('/inbox/archive-all', methods=['POST'])
def inbox_archive_all():
    if not _is_staff():
        return jsonify({'error': 'Unauthorized'}), 403
    updated = EmailMessage.query.filter_by(is_archived=False).update(
        {EmailMessage.is_archived: True, EmailMessage.is_read: True},
        synchronize_session=False,
    )
    db.session.commit()
    if updated:
        flash(f'Archived {updated} email{"s" if updated != 1 else ""}.')
    else:
        flash('No emails to archive.')
    return redirect(url_for('inbox'))

@app.route('/inbox/archived')
def inbox_archived():
    if not _is_staff():
        return redirect(url_for('login'))
    messages = EmailMessage.query.filter_by(is_archived=True).order_by(EmailMessage.received_at.desc()).all()
    return render_template('inbox_archived.html', messages=messages)

# ---------------- Sending (Resend) ---------------- #
# Needs RESEND_API_KEY on Render, and nixapp.org verified in Resend.
_LOCAL_PART_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")
MAX_RECIPIENTS = 10

def _parse_recipients(value):
    addrs = []
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        _, addr = email.utils.parseaddr(part)
        addr = addr.strip()
        if not addr or "@" not in addr or " " in addr or len(addr) > 320:
            raise ValueError(f'"{part}" is not a valid email address')
        addrs.append(addr)
    if not addrs:
        raise ValueError("Add at least one recipient")
    if len(addrs) > MAX_RECIPIENTS:
        raise ValueError(f"At most {MAX_RECIPIENTS} recipients")
    return addrs

def _send_via_resend(from_addr, to_addrs, subject, text_body, in_reply_to=None):
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Sending isn't set up yet (RESEND_API_KEY is missing on Render).")
    payload = {"from": from_addr, "to": to_addrs, "subject": subject, "text": text_body}
    if in_reply_to:
        payload["headers"] = {"In-Reply-To": in_reply_to, "References": in_reply_to}
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "nixapp"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except Exception:
            pass
        raise RuntimeError(f"Resend refused the email: {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach Resend: {e.reason}")

@app.route('/inbox/compose', methods=['GET', 'POST'])
def inbox_compose():
    if not _is_staff():
        return redirect(url_for('login'))
    can_send = bool(os.environ.get("RESEND_API_KEY"))
    error = None
    reply_to_id = request.values.get('reply_to', type=int)
    original = db.session.get(EmailMessage, reply_to_id) if reply_to_id else None

    if request.method == 'POST':
        from_local = (request.form.get('from_local') or '').strip().lower()
        to_raw = request.form.get('to', '')
        subject = (request.form.get('subject') or '').strip()[:500]
        body = (request.form.get('body') or '')[:MAX_BODY_CHARS]
        try:
            if not _LOCAL_PART_RE.match(from_local):
                raise ValueError("The From name can only use letters, numbers, dots, dashes, underscores and +")
            if not subject:
                raise ValueError("Add a subject")
            to_addrs = _parse_recipients(to_raw)
            from_addr = f"{from_local}@{EMAIL_DOMAIN}"
            result = _send_via_resend(from_addr, to_addrs, subject, body,
                                      in_reply_to=original.message_id if original else None)
            db.session.add(SentEmail(
                from_addr=from_addr,
                to_addrs=", ".join(to_addrs)[:2000],
                subject=subject,
                text_body=body,
                sent_at=datetime.now(timezone.utc).replace(tzinfo=None),
                provider_id=str(result.get("id", ""))[:200] or None,
            ))
            db.session.commit()
            flash(f"Sent from {from_addr}.")
            return redirect(url_for('inbox_sent'))
        except (ValueError, RuntimeError) as e:
            error = str(e)
        form = {'from_local': from_local, 'to': to_raw, 'subject': subject, 'body': body}
    else:
        if original:
            subj = original.subject or ''
            quoted = "\n".join("> " + line for line in (original.text_body or '').splitlines())
            form = {
                'from_local': original.to_addr.split('@')[0],
                'to': original.from_addr or '',
                'subject': subj if subj.lower().startswith('re:') else f"Re: {subj}",
                'body': f"\n\nOn {est_filter(original.received_at)}, {original.from_addr} wrote:\n{quoted}",
            }
        else:
            from_q = (request.args.get('from') or '').strip().lower()
            form = {
                'from_local': from_q.split('@')[0] if from_q else secrets.token_hex(5),
                'to': request.args.get('to', ''),
                'subject': '',
                'body': '',
            }
    return render_template('inbox_compose.html', form=form, error=error, domain=EMAIL_DOMAIN,
                           can_send=can_send, original=original)

@app.route('/inbox/sent')
def inbox_sent():
    if not _is_staff():
        return redirect(url_for('login'))
    sent = SentEmail.query.order_by(SentEmail.sent_at.desc()).limit(200).all()
    return render_template('inbox_sent.html', sent=sent)

# ---------------- Budget planner (SimpleFIN) ---------------- #

def _get_setting(key, owner, default=""):
    row = Setting.query.filter_by(key=key, owner=owner).first()
    return row.value if row and row.value is not None else default

def _set_setting(key, owner, value):
    row = Setting.query.filter_by(key=key, owner=owner).first()
    if not row:
        row = Setting(key=key, owner=owner); db.session.add(row)
    row.value = value

# Connect a bank through SimpleFIN Bridge (bridge.simplefin.org). The user pastes a
# one-time "setup token"; we exchange it for a long-lived access URL stored in the DB
# (in the PlaidItem.access_token column). No app-level API keys are needed.
# Transactions are stored with a normalized sign: positive = money out (spending),
# negative = money in (income).

def _sf_claim(setup_token):
    """Exchange a one-time SimpleFIN setup token for a permanent access URL."""
    token = (setup_token or "").strip()
    try:
        claim_url = base64.b64decode(token).decode("utf-8").strip()
    except Exception:
        raise RuntimeError("That doesn't look like a valid setup token.")
    if not claim_url.startswith("https://"):
        raise RuntimeError("That doesn't look like a valid setup token.")
    req = urllib.request.Request(claim_url, data=b"", method="POST",
                                 headers={"Content-Length": "0", "User-Agent": "nixapp"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            access_url = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"SimpleFIN rejected the token ({e.code}) — it may already be used.")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach SimpleFIN: {e.reason}")
    if not access_url.startswith("https://"):
        raise RuntimeError("SimpleFIN didn't return a valid access URL.")
    return access_url

def _sf_get(access_url, path):
    parts = urlsplit(access_url)
    netloc, userinfo = parts.netloc, ""
    if "@" in netloc:
        userinfo, netloc = netloc.rsplit("@", 1)
    p, _, q = path.partition("?")
    url = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/") + p, q, ""))
    req = urllib.request.Request(url, headers={"User-Agent": "nixapp"})
    if userinfo:
        req.add_header("Authorization", "Basic " + base64.b64encode(userinfo.encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"SimpleFIN error {e.code}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach SimpleFIN: {e.reason}")
    except Exception as e:
        raise RuntimeError(f"SimpleFIN request failed: {e}")

_CATEGORY_RULES = [
    ("Gas", ("shell", "exxon", "chevron", "bp ", "marathon", "speedway", "circle k", "gas ", "fuel", "sunoco", "valero", "casey", "phillips 66", "76 ", "gas station")),
    ("Groceries", ("kroger", "walmart", "aldi", "meijer", "costco", "trader joe", "whole foods", "grocery", "safeway", "publix", "food lion", "heb")),
    ("Dining", ("mcdonald", "chipotle", "starbucks", "taco", "pizza", "restaurant", "grill", "burger", "wendy", "subway", "doordash", "grubhub", "uber eats", "chick-fil", "dunkin", "cafe")),
    ("Subscriptions", ("netflix", "spotify", "hulu", "disney", "youtube", "prime video", "apple.com", "patreon", "adobe", "xbox", "playstation")),
    ("Shopping", ("amazon", "target", "ebay", "best buy", "etsy", ".com", "store")),
    ("Transport", ("uber", "lyft", "parking", "toll", "transit")),
    ("Bills & Utilities", ("verizon", "at&t", "t-mobile", "comcast", "xfinity", "spectrum", "electric", "water", "insurance", "internet", "utility", "rent", "mortgage")),
    ("Health", ("pharmacy", "cvs", "walgreens", "doctor", "medical", "dental", "clinic")),
    ("Income", ("payroll", "direct dep", "deposit", "salary")),
]
def _categorize(text_in):
    t = (text_in or "").lower()
    for label, keys in _CATEGORY_RULES:
        if any(k in t for k in keys):
            return label
    return "Other"

def _merchant_key(name):
    t = re.sub(r"[^a-z ]", " ", (name or "").lower())
    t = re.sub(r"\b(purchase|pos|debit|card|payment|recurring|autopay|online|www|com|inc|llc|the)\b", " ", t)
    words = [w for w in t.split() if len(w) > 2][:3]
    return " ".join(words) or (name or "").lower().strip()

def _upsert_sf_txn(account, t, owner):
    tid = t.get("id")
    if not tid:
        return
    row = PlaidTransaction.query.filter_by(transaction_id=str(tid), owner=owner).first()
    if row and (getattr(row, "edited", False) or getattr(row, "hidden", False)):
        return   # keep the user's manual edit or deletion; don't let a sync overwrite it
    if not row:
        row = PlaidTransaction(transaction_id=str(tid), owner=owner); db.session.add(row)
    desc = t.get("description") or t.get("payee") or ""
    row.account_id = account.get("id")
    row.name = desc[:500]
    row.merchant_name = (t.get("payee") or desc)[:255]
    try:
        row.amount = -float(t.get("amount") or 0)   # SimpleFIN: negative = out; flip so positive = spending
    except (TypeError, ValueError):
        row.amount = 0.0
    posted = t.get("posted") or t.get("transacted_at") or 0
    try:
        row.date = datetime.fromtimestamp(int(posted), tz=timezone.utc).strftime("%Y-%m-%d") if posted else ""
    except Exception:
        row.date = ""
    row.category = _categorize(desc)
    row.pending = bool(t.get("pending"))

def _sf_sync(item, owner, days=120):
    start = int(datetime.now(timezone.utc).timestamp()) - days * 86400
    data = _sf_get(item.access_token, "/accounts?start-date=" + str(start))
    accounts = data.get("accounts", [])
    n = 0
    for a in accounts:
        for t in a.get("transactions", []):
            _upsert_sf_txn(a, t, owner); n += 1
    names = ", ".join(sorted({(a.get("org") or {}).get("name") for a in accounts if (a.get("org") or {}).get("name")}))
    if names:
        item.institution_name = names[:255]
    item.cursor = json.dumps([{
        "name": a.get("name") or "Account",
        "balance": a.get("balance"),
        "available": a.get("available-balance"),
    } for a in accounts])[:5000]
    _set_setting("sf_last_sync", owner, str(int(datetime.now(timezone.utc).timestamp())))
    db.session.commit()
    return n

_FREQ = [(6, 8, "Weekly", 52/12), (12, 16, "Biweekly", 26/12), (26, 35, "Monthly", 1.0),
         (58, 64, "Bimonthly", 0.5), (85, 95, "Quarterly", 1/3)]
def _freq_from_gap(days):
    for lo, hi, label, factor in _FREQ:
        if lo <= days <= hi:
            return label, factor
    if days < 6:
        return "Weekly", 52/12
    return "Monthly", round(30.0 / max(days, 1), 3)

_FREQ_FACTORS = {"Weekly": 52/12, "Biweekly": 26/12, "Monthly": 1.0, "Quarterly": 1/3, "Yearly": 1/12}
BUDGET_FREQS = ("Weekly", "Biweekly", "Monthly", "Quarterly", "Yearly")

def _freq_to_monthly(amount, frequency):
    return round(abs(float(amount or 0)) * _FREQ_FACTORS.get(frequency, 1.0), 2)

def _detect_recurring(owner):
    ignored = {g.merchant_key for g in IgnoredRecurring.query.filter_by(owner=owner).all()}
    txns = [t for t in PlaidTransaction.query.filter_by(owner=owner).all() if t.date and not getattr(t, "hidden", False)]
    groups = {}
    for t in txns:
        groups.setdefault(_merchant_key(t.merchant_name or t.name), []).append(t)
    bills, income = [], []
    for key, items in groups.items():
        if len(items) < 2 or key in ignored:
            continue
        dts = sorted(datetime.strptime(i.date, "%Y-%m-%d") for i in items)
        gaps = [(dts[k+1]-dts[k]).days for k in range(len(dts)-1) if (dts[k+1]-dts[k]).days > 0]
        if not gaps:
            continue
        med = sorted(gaps)[len(gaps)//2]
        if med < 6 or med > 95:
            continue
        amts = [i.amount for i in items]
        avg = sum(amts) / len(amts)
        if abs(avg) < 1:
            continue
        label, factor = _freq_from_gap(med)
        entry = {
            "name": (items[-1].merchant_name or items[-1].name or "Unknown")[:40],
            "monthly": round(abs(avg) * factor, 2),
            "frequency": label,
            "last": round(abs(amts[-1]), 2),
            "category": items[-1].category,
            "source": "detected",
            "key": key,
        }
        (bills if avg > 0 else income).append(entry)
    bills.sort(key=lambda b: -b["monthly"])
    income.sort(key=lambda i: -i["monthly"])
    return bills, income

_CC_WORDS = ("credit", "card", "visa", "mastercard", "amex", "american express",
            "discover", "freedom", "sapphire", "quicksilver", "venture", "platinum")
def _is_credit_account(name):
    n = (name or "").lower()
    return any(w in n for w in _CC_WORDS)

def _compute_budget(item, owner):
    bills, income = _detect_recurring(owner)
    # Merge in the user's manually-added bills and income.
    for mi in BudgetItem.query.filter_by(owner=owner).all():
        entry = {
            "id": mi.id, "name": mi.name,
            "monthly": _freq_to_monthly(mi.amount, mi.frequency),
            "frequency": mi.frequency, "last": round(abs(mi.amount or 0), 2),
            "category": mi.category or "Other", "source": "manual",
        }
        (bills if mi.kind == "bill" else income).append(entry)
    bills.sort(key=lambda b: -b["monthly"])
    income.sort(key=lambda i: -i["monthly"])
    monthly_bills = round(sum(b["monthly"] for b in bills), 2)
    monthly_income = round(sum(i["monthly"] for i in income), 2)
    ym = datetime.now(EASTERN).strftime("%Y-%m")
    overrides = {o.merchant_key: o.category for o in MerchantCategory.query.filter_by(owner=owner).all()}

    # Monthly commitment per category from recurring bills (detected + manual).
    # Record each bill's merchant key so its card charges aren't also counted as
    # variable spending below (that would double-count, e.g. Spotify's monthly bill
    # AND its December charge).
    bills_by_cat, bill_keys = {}, set()
    for b in bills:
        if b.get("source") == "detected" and b.get("key"):
            bkey = b["key"]
            bcat = overrides.get(bkey, b.get("category") or "Other")
        else:
            bkey = _merchant_key(b.get("name"))
            bcat = b.get("category") or "Other"
        if bkey:
            bill_keys.add(bkey)
        bills_by_cat[bcat] = round(bills_by_cat.get(bcat, 0) + (b.get("monthly") or 0), 2)

    # Variable spending this month = charges NOT already covered by a recurring bill.
    month_txns = [t for t in PlaidTransaction.query.filter_by(owner=owner).all() if (t.date or "").startswith(ym) and not getattr(t, "hidden", False)]
    var_by_cat, month_spend, month_income = {}, 0.0, 0.0
    for t in month_txns:
        if t.amount and t.amount > 0:
            month_spend += t.amount
            key = _merchant_key(t.merchant_name or t.name)
            if key in bill_keys:
                continue  # already represented by its recurring bill
            cat = overrides.get(key, t.category or "Other")
            var_by_cat[cat] = round(var_by_cat.get(cat, 0) + t.amount, 2)
        elif t.amount and t.amount < 0:
            month_income += -t.amount

    # Combine: each category = recurring bills in it + variable spend in it.
    combined = {}
    for cat, amt in bills_by_cat.items():
        combined[cat] = round(combined.get(cat, 0) + amt, 2)
    for cat, amt in var_by_cat.items():
        combined[cat] = round(combined.get(cat, 0) + amt, 2)

    # Match limits to categories case-insensitively, so a limit typed as "ai" lines
    # up with an "AI" category instead of making a second row.
    limit_rows = BudgetLimit.query.filter_by(owner=owner).all()
    limits_ci = {(l.category or "").strip().lower(): l.monthly_limit for l in limit_rows}
    spend_ci = {c.strip().lower() for c in combined.keys()}
    cat_rows = dict(combined)
    for l in limit_rows:
        k = (l.category or "").strip().lower()
        if k and k not in spend_ci:
            cat_rows.setdefault(l.category, 0.0)
    categories = []
    for cat, spent in cat_rows.items():
        spent = round(spent, 2)
        lim = limits_ci.get(cat.strip().lower())
        row = {"category": cat, "spent": spent, "amount": spent, "limit": lim}
        if lim and lim > 0:
            row["pct"] = min(100, round(spent / lim * 100))
            row["over"] = spent > lim
            row["remaining"] = round(lim - spent, 2)
        categories.append(row)
    categories.sort(key=lambda c: (0 if c.get("over") else 1, -c["spent"]))
    try:
        raw_accts = json.loads(item.cursor) if (item and item.cursor) else []
    except Exception:
        raw_accts = []
    accounts = []
    for a in raw_accts:
        bal = a.get("available")
        if bal in (None, ""):
            bal = a.get("balance")
        try:
            bal = float(bal)
        except (TypeError, ValueError):
            bal = None
        accounts.append({"name": a.get("name"), "mask": None, "available": bal, "current": bal, "manual": False})
    for ma in ManualAccount.query.filter_by(owner=owner).all():
        accounts.append({"name": ma.name, "mask": None, "available": ma.balance,
                         "current": ma.balance, "manual": True, "id": ma.id})
    # Total credit-card debt across accounts whose name looks like a card.
    credit_accts = [a for a in accounts if _is_credit_account(a["name"])]
    cc_debt = round(sum(abs(a["available"]) for a in credit_accts if a.get("available") is not None), 2)
    has_credit = len(credit_accts) > 0
    # Bottom-line monthly summary. "monthly_total" is what's going out each month:
    # for a category with a budget limit we reserve the full limit (so spending
    # $40 of a $50 limit still counts as $50), or the actual amount if that's more;
    # categories with no limit count their actual bills + spending.
    monthly_total = round(sum(
        (max(c.get("amount", 0), c["limit"]) if c.get("limit") else c.get("amount", 0))
        for c in categories
    ), 2)
    summary_left = round(monthly_income - monthly_total, 2)
    return {
        "accounts": accounts,
        "cc_debt": cc_debt,
        "has_credit": has_credit,
        "bills": bills,
        "income": income,
        "monthly_bills": monthly_bills,
        "monthly_income": monthly_income,
        "leftover": round(monthly_income - monthly_bills, 2),
        "month_label": datetime.now(EASTERN).strftime("%B %Y"),
        "month_spend": round(month_spend, 2),
        "month_income": round(month_income, 2),
        "categories": categories,
        "monthly_total": monthly_total,
        "summary_left": summary_left,
        "txn_count": PlaidTransaction.query.filter_by(owner=owner).count(),
        "ignored": [{"key": g.merchant_key, "name": g.name} for g in IgnoredRecurring.query.filter_by(owner=owner).all()],
    }

@app.route('/budget')
def budget():
    if not _is_logged_in():
        return redirect(url_for('login'))
    key = _account_key()
    is_admin = _is_admin()
    # Only the admin claims pre-existing un-owned data, and only the admin has a bank.
    if is_admin:
        _claim_unowned(key)
    item = PlaidItem.query.filter_by(owner=key).first()
    # Drop any old connection that isn't a SimpleFIN access URL (e.g. a leftover Plaid test link).
    if item and not str(item.access_token or "").startswith("https://"):
        PlaidTransaction.query.filter_by(owner=key).delete()
        db.session.delete(item)
        db.session.commit()
        item = None
    data, error = None, None
    if item:
        try:
            # SimpleFIN only refreshes once a day, so don't hit it on every page
            # open (that trips their 24-requests/day limit). Auto-sync at most once
            # every 6 hours; the "Refresh now" button and the scheduled job still
            # sync on demand.
            now_ts = int(datetime.now(timezone.utc).timestamp())
            last = int(_get_setting("sf_last_sync", key, "0") or "0")
            if now_ts - last >= 6 * 3600:
                _sf_sync(item, key)
        except Exception as e:
            error = str(e)
    try:
        data = _compute_budget(item, key)
    except Exception as e:
        error = error or str(e)
    return render_template('budget.html', item=item, data=data, error=error,
                           show_connect=(is_admin and not item), is_admin=is_admin,
                           page_title=_get_setting("budget_title", key, "Budget Planner"),
                           page_note=_get_setting("budget_note", key, ""))

@app.route('/budget/connect', methods=['POST'])
def budget_connect():
    if not _is_admin():
        return redirect(url_for('login'))
    key = _account_key()
    try:
        access_url = _sf_claim(request.form.get("setup_token", ""))
        PlaidTransaction.query.filter_by(owner=key).delete()
        for old in PlaidItem.query.filter_by(owner=key).all():
            db.session.delete(old)
        db.session.add(PlaidItem(item_id="simplefin", access_token=access_url,
                                 institution_name="", cursor="",
                                 created_at=datetime.now(timezone.utc).replace(tzinfo=None), owner=key))
        db.session.commit()
        n = _sf_sync(PlaidItem.query.filter_by(owner=key).first(), key)
        flash(f"Connected — pulled {n} transactions.")
    except Exception as e:
        flash(f"Couldn't connect: {e}")
    return redirect(url_for('budget'))

@app.route('/budget/refresh', methods=['POST'])
def budget_refresh():
    if not _is_admin():
        return redirect(url_for('login'))
    key = _account_key()
    item = PlaidItem.query.filter_by(owner=key).first()
    if item:
        try:
            n = _sf_sync(item, key)
            flash(f"Updated — {n} transactions synced.")
        except Exception as e:
            flash(f"Couldn't refresh: {e}")
    return redirect(url_for('budget'))

@app.route('/budget/item/add', methods=['POST'])
def budget_item_add():
    if not _is_logged_in():
        return redirect(url_for('login'))
    key = _account_key()
    kind = request.form.get("kind")
    name = (request.form.get("name") or "").strip()[:120]
    freq = request.form.get("frequency") or "Monthly"
    cat = (request.form.get("category") or "Other").strip()[:60]
    try:
        amount = abs(float(request.form.get("amount") or 0))
    except ValueError:
        amount = 0.0
    if kind in ("bill", "income") and name and amount > 0 and freq in BUDGET_FREQS:
        db.session.add(BudgetItem(kind=kind, name=name, amount=amount, frequency=freq, category=cat, owner=key))
        db.session.commit()
        flash(f"Added {name}.")
    else:
        flash("Please give it a name, an amount over 0, and a frequency.")
    return redirect(url_for('budget'))

@app.route('/budget/item/<int:item_id>/edit', methods=['POST'])
def budget_item_edit(item_id):
    if not _is_logged_in():
        return redirect(url_for('login'))
    bi = BudgetItem.query.filter_by(id=item_id, owner=_account_key()).first()
    if bi:
        name = (request.form.get("name") or bi.name).strip()[:120]
        freq = request.form.get("frequency") or bi.frequency
        cat = (request.form.get("category") or bi.category or "Other").strip()[:60]
        try:
            amount = abs(float(request.form.get("amount") or bi.amount))
        except ValueError:
            amount = bi.amount
        if name and amount > 0 and freq in BUDGET_FREQS:
            bi.name, bi.amount, bi.frequency, bi.category = name, amount, freq, cat
            db.session.commit()
            flash("Updated.")
    return redirect(url_for('budget'))

@app.route('/budget/item/<int:item_id>/delete', methods=['POST'])
def budget_item_delete(item_id):
    if not _is_logged_in():
        return redirect(url_for('login'))
    bi = BudgetItem.query.filter_by(id=item_id, owner=_account_key()).first()
    if bi:
        db.session.delete(bi)
        db.session.commit()
        flash("Removed.")
    return redirect(url_for('budget'))

@app.route('/budget/detected/edit', methods=['POST'])
def budget_detected_edit():
    if not _is_logged_in():
        return redirect(url_for('login'))
    key = _account_key()
    kind = request.form.get("kind")
    key_m = (request.form.get("key") or "").strip()[:160]
    name = (request.form.get("name") or "").strip()[:120]
    freq = request.form.get("frequency") or "Monthly"
    cat = (request.form.get("category") or "Other").strip()[:60]
    try:
        amount = abs(float(request.form.get("amount") or 0))
    except ValueError:
        amount = 0.0
    if kind in ("bill", "income") and name and amount > 0 and freq in BUDGET_FREQS:
        # Replace the auto-detected item with an editable manual copy at the new numbers.
        if key_m and not IgnoredRecurring.query.filter_by(merchant_key=key_m, owner=key).first():
            db.session.add(IgnoredRecurring(merchant_key=key_m, name=name, owner=key))
        db.session.add(BudgetItem(kind=kind, name=name, amount=amount, frequency=freq, category=cat, owner=key))
        db.session.commit()
        flash(f"Updated {name}.")
    return redirect(url_for('budget'))

@app.route('/budget/ignore', methods=['POST'])
def budget_ignore():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    key = (request.form.get("key") or "").strip()[:160]
    name = (request.form.get("name") or "").strip()[:120]
    if key and not IgnoredRecurring.query.filter_by(merchant_key=key, owner=owner).first():
        db.session.add(IgnoredRecurring(merchant_key=key, name=name, owner=owner))
        db.session.commit()
        flash(f"Hid {name or 'that item'}.")
    return redirect(url_for('budget'))

@app.route('/budget/unignore', methods=['POST'])
def budget_unignore():
    if not _is_logged_in():
        return redirect(url_for('login'))
    key = (request.form.get("key") or "").strip()[:160]
    g = IgnoredRecurring.query.filter_by(merchant_key=key, owner=_account_key()).first()
    if g:
        db.session.delete(g)
        db.session.commit()
        flash("Restored.")
    return redirect(url_for('budget'))

@app.route('/budget/transactions')
def budget_transactions():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    overrides = {o.merchant_key: o.category for o in MerchantCategory.query.filter_by(owner=owner).all()}
    rows = []
    for t in PlaidTransaction.query.filter_by(owner=owner).order_by(PlaidTransaction.date.desc()).all():
        if getattr(t, "hidden", False):
            continue
        mk = _merchant_key(t.merchant_name or t.name)
        rows.append({"date": t.date, "name": t.name or t.merchant_name,
                     "category": overrides.get(mk, t.category or "Other"),
                     "amount": t.amount, "pending": t.pending, "key": mk})
    return render_template('transactions.html', txns=rows,
                           page_title=_get_setting("budget_title", owner, "Budget Planner"))

@app.route('/budget/account/add', methods=['POST'])
def budget_account_add():
    if not _is_logged_in():
        return redirect(url_for('login'))
    name = (request.form.get("name") or "").strip()[:80]
    try:
        bal = float(request.form.get("balance") or 0)
    except ValueError:
        bal = 0.0
    if name:
        db.session.add(ManualAccount(name=name, balance=bal, owner=_account_key()))
        db.session.commit()
        flash(f"Added {name}.")
    return redirect(url_for('budget'))

@app.route('/budget/account/<int:acct_id>/edit', methods=['POST'])
def budget_account_edit(acct_id):
    if not _is_logged_in():
        return redirect(url_for('login'))
    ma = ManualAccount.query.filter_by(id=acct_id, owner=_account_key()).first()
    if ma:
        ma.name = (request.form.get("name") or ma.name).strip()[:80]
        try:
            ma.balance = float(request.form.get("balance") or ma.balance)
        except ValueError:
            pass
        db.session.commit()
        flash("Account updated.")
    return redirect(url_for('budget'))

@app.route('/budget/account/<int:acct_id>/delete', methods=['POST'])
def budget_account_delete(acct_id):
    if not _is_logged_in():
        return redirect(url_for('login'))
    ma = ManualAccount.query.filter_by(id=acct_id, owner=_account_key()).first()
    if ma:
        db.session.delete(ma)
        db.session.commit()
        flash("Account removed.")
    return redirect(url_for('budget'))

@app.route('/budget/txn-category', methods=['POST'])
def budget_txn_category():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    key = (request.form.get("key") or "").strip()[:160]
    cat = (request.form.get("category") or "").strip()[:60]
    if key and cat:
        o = MerchantCategory.query.filter_by(merchant_key=key, owner=owner).first()
        if not o:
            o = MerchantCategory(merchant_key=key, owner=owner); db.session.add(o)
        o.category = cat
        db.session.commit()
        flash("Category saved — applies to every charge from this merchant.")
    return redirect(url_for('budget_transactions'))

@app.route('/budget/cron-refresh')
def budget_cron_refresh():
    # Called on a schedule (GitHub Action) to sync in the background. Auth by a shared secret header.
    expected = os.environ.get("CRON_SECRET", "")
    provided = request.headers.get("X-Cron-Key", "")
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        return ("", 403)
    item = next((i for i in PlaidItem.query.all()
                 if str(i.access_token or "").startswith("https://")), None)
    if item:
        try:
            n = _sf_sync(item, item.owner)
            return jsonify({"ok": True, "synced": n})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 502
    return jsonify({"ok": True, "synced": 0, "note": "no bank connected"})

@app.route('/budget/limit/set', methods=['POST'])
def budget_limit_set():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    cat = (request.form.get("category") or "").strip()[:60]
    raw = request.form.get("amount")
    try:
        amt = float(raw) if raw not in (None, "") else 0.0
    except ValueError:
        amt = 0.0
    if cat:
        row = next((r for r in BudgetLimit.query.filter_by(owner=owner).all()
                    if (r.category or "").strip().lower() == cat.lower()), None)
        if amt and amt > 0:
            if not row:
                row = BudgetLimit(category=cat, owner=owner); db.session.add(row)
            row.monthly_limit = amt
            db.session.commit()
            flash(f"Limit for {cat}: ${amt:.0f}/mo.")
        elif row:
            db.session.delete(row); db.session.commit()
            flash(f"Removed the limit for {cat}.")
    return redirect(url_for('budget'))

@app.route('/budget/settings', methods=['POST'])
def budget_settings():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    title = (request.form.get("title") or "").strip()[:80] or "Budget Planner"
    note = (request.form.get("note") or "").strip()[:300]
    _set_setting("budget_title", owner, title)
    _set_setting("budget_note", owner, note)
    db.session.commit()
    flash("Page updated.")
    return redirect(url_for('budget'))

@app.route('/budget/disconnect', methods=['POST'])
def budget_disconnect():
    if not _is_admin():
        return redirect(url_for('login'))
    key = _account_key()
    PlaidTransaction.query.filter_by(owner=key).delete()
    for it in PlaidItem.query.filter_by(owner=key).all():
        db.session.delete(it)
    db.session.commit()
    flash("Bank disconnected.")
    return redirect(url_for('budget'))

# ---------------- Workout scheduler & diet plan (members and up) ----------------

WEEK_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MEAL_TYPES = ["Breakfast", "Lunch", "Dinner", "Snack"]
WORKOUT_CATS = ["Chest day", "Back day", "Leg day", "Shoulder day", "Arm day", "Cardio", "Abs", "Other"]

def _group_by_day(entries):
    groups = {d: [] for d in WEEK_DAYS}
    for e in entries:
        groups.setdefault(e.day if e.day in groups else "Other", []).append(e)
    if not groups.get("Other"):
        groups.pop("Other", None)
    return groups

@app.route('/workout')
def workout():
    if not _is_logged_in():
        return redirect(url_for('login'))
    key = _account_key()
    entries = WorkoutEntry.query.filter_by(owner=key).all()
    entries.sort(key=lambda e: (e.time or "~", e.id))
    day_cats = {d: _get_setting('wksplit_' + d, key, "") for d in WEEK_DAYS}
    return render_template('workout.html', by_day=_group_by_day(entries),
                           days=WEEK_DAYS, cats=WORKOUT_CATS, day_cats=day_cats,
                           total=len(entries))

@app.route('/workout/split', methods=['POST'])
def workout_split():
    if not _is_logged_in():
        return redirect(url_for('login'))
    owner = _account_key()
    for d in WEEK_DAYS:
        val = (request.form.get('cat_' + d) or '').strip()[:30]
        _set_setting('wksplit_' + d, owner, val)
    db.session.commit()
    flash("Weekly split saved.")
    return redirect(url_for('workout'))

@app.route('/workout/add', methods=['POST'])
def workout_add():
    if not _is_logged_in():
        return redirect(url_for('login'))
    day = request.form.get('day')
    title = (request.form.get('title') or '').strip()[:120]
    tm = (request.form.get('time') or '').strip()[:20]
    cat = (request.form.get('category') or '').strip()[:30]
    machine = (request.form.get('machine') or '').strip()[:120]
    muscle = (request.form.get('muscle') or '').strip()[:80]
    reps = (request.form.get('reps') or '').strip()[:40]
    weight = (request.form.get('weight') or '').strip()[:40]
    detail = (request.form.get('detail') or '').strip()[:2000]
    if title and day in WEEK_DAYS:
        db.session.add(WorkoutEntry(owner=_account_key(), day=day, time=tm, title=title,
                                    category=cat, machine=machine, muscle=muscle,
                                    reps=reps, weight=weight, detail=detail))
        db.session.commit()
        flash(f"Added {title}.")
    return redirect(url_for('workout'))

@app.route('/workout/edit/<int:eid>', methods=['POST'])
def workout_edit(eid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    e = WorkoutEntry.query.filter_by(id=eid, owner=_account_key()).first()
    if e:
        day = request.form.get('day')
        if day in WEEK_DAYS:
            e.day = day
        e.time = (request.form.get('time') or '').strip()[:20]
        e.title = (request.form.get('title') or e.title).strip()[:120]
        e.category = (request.form.get('category') or '').strip()[:30]
        e.machine = (request.form.get('machine') or '').strip()[:120]
        e.muscle = (request.form.get('muscle') or '').strip()[:80]
        e.reps = (request.form.get('reps') or '').strip()[:40]
        e.weight = (request.form.get('weight') or '').strip()[:40]
        e.detail = (request.form.get('detail') or '').strip()[:2000]
        db.session.commit()
        flash("Updated.")
    return redirect(url_for('workout'))

@app.route('/workout/delete/<int:eid>', methods=['POST'])
def workout_delete(eid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    e = WorkoutEntry.query.filter_by(id=eid, owner=_account_key()).first()
    if e:
        db.session.delete(e); db.session.commit()
        flash("Removed.")
    return redirect(url_for('workout'))

@app.route('/diet')
def diet():
    if not _is_logged_in():
        return redirect(url_for('login'))
    entries = MealEntry.query.filter_by(owner=_account_key()).all()
    order = {m: i for i, m in enumerate(MEAL_TYPES)}
    entries.sort(key=lambda e: (order.get(e.meal, 9), e.id))
    groups = {d: [] for d in (["Everyday"] + WEEK_DAYS)}
    for e in entries:
        groups.setdefault(e.day if e.day in groups else "Other", []).append(e)
    everyday = groups.get("Everyday", [])
    ev_cal = sum((e.calories or 0) for e in everyday)
    ev_pro = sum((e.protein or 0) for e in everyday)
    # Each weekday's totals include the everyday items.
    day_totals = {}
    for d in WEEK_DAYS:
        day_totals[d] = {
            "cal": sum((e.calories or 0) for e in groups.get(d, [])) + ev_cal,
            "protein": sum((e.protein or 0) for e in groups.get(d, [])) + ev_pro,
        }
    return render_template('diet.html', by_day=groups, days=WEEK_DAYS,
                           diet_days=(WEEK_DAYS + ["Everyday"]), meals=MEAL_TYPES,
                           day_totals=day_totals, ev_cal=ev_cal, ev_pro=ev_pro,
                           total=len(entries))

@app.route('/diet/add', methods=['POST'])
def diet_add():
    if not _is_logged_in():
        return redirect(url_for('login'))
    day = request.form.get('day')
    meal = request.form.get('meal')
    name = (request.form.get('name') or '').strip()[:160]
    detail = (request.form.get('detail') or '').strip()[:2000]
    def _intf(k):
        try:
            return int(request.form.get(k)) if (request.form.get(k) or '').strip() else None
        except ValueError:
            return None
    cals = _intf('calories'); prot = _intf('protein')
    if name and (day in WEEK_DAYS or day == "Everyday"):
        db.session.add(MealEntry(owner=_account_key(), day=day,
                                 meal=meal if meal in MEAL_TYPES else "Meal",
                                 name=name, detail=detail, calories=cals, protein=prot))
        db.session.commit()
        flash(f"Added {name}.")
    return redirect(url_for('diet'))

@app.route('/diet/edit/<int:eid>', methods=['POST'])
def diet_edit(eid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    e = MealEntry.query.filter_by(id=eid, owner=_account_key()).first()
    if e:
        day = request.form.get('day')
        if day in WEEK_DAYS or day == "Everyday":
            e.day = day
        meal = request.form.get('meal')
        if meal in MEAL_TYPES:
            e.meal = meal
        e.name = (request.form.get('name') or e.name).strip()[:160]
        e.detail = (request.form.get('detail') or '').strip()[:2000]
        for attr, k in (("calories", "calories"), ("protein", "protein")):
            raw = request.form.get(k)
            if raw is not None:
                try:
                    setattr(e, attr, int(raw) if raw.strip() else None)
                except ValueError:
                    pass
        db.session.commit()
        flash("Updated.")
    return redirect(url_for('diet'))

@app.route('/diet/delete/<int:eid>', methods=['POST'])
def diet_delete(eid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    e = MealEntry.query.filter_by(id=eid, owner=_account_key()).first()
    if e:
        db.session.delete(e); db.session.commit()
        flash("Removed.")
    return redirect(url_for('diet'))

# ---------------- Private notes (members and up) ----------------

@app.route('/notes')
def notes():
    if not _is_logged_in():
        return redirect(url_for('login'))
    items = Note.query.filter_by(owner=_account_key()).all()
    items.sort(key=lambda n: (n.updated_at or n.created_at or datetime.min), reverse=True)
    return render_template('notes.html', notes=items)

@app.route('/notes/new', methods=['POST'])
def notes_new():
    if not _is_logged_in():
        return redirect(url_for('login'))
    now = datetime.now(timezone.utc)
    n = Note(owner=_account_key(), title='', body='', created_at=now, updated_at=now)
    db.session.add(n); db.session.commit()
    return redirect(url_for('note_view', nid=n.id))

@app.route('/notes/<int:nid>')
def note_view(nid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    n = Note.query.filter_by(id=nid, owner=_account_key()).first()
    if not n:
        return redirect(url_for('notes'))
    return render_template('note.html', note=n)

@app.route('/notes/edit/<int:nid>', methods=['POST'])
def notes_edit(nid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    n = Note.query.filter_by(id=nid, owner=_account_key()).first()
    if n:
        n.title = (request.form.get('title') or '').strip()[:200]
        n.body = (request.form.get('body') or '').strip()[:20000]
        n.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        flash("Saved.")
    return redirect(url_for('note_view', nid=nid))

@app.route('/notes/delete/<int:nid>', methods=['POST'])
def notes_delete(nid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    n = Note.query.filter_by(id=nid, owner=_account_key()).first()
    if n:
        db.session.delete(n); db.session.commit()
        flash("Note deleted.")
    return redirect(url_for('notes'))

# ---------------- Trading journal (members and up) ----------------

TRADE_KINDS = ["Watch", "Buy", "Sell", "Research", "Note"]
TRADE_ACTIONS = ["Buy Call", "Sell Call", "Buy Put", "Sell Put", "Buy Shares", "Sell Shares"]


def _split_action(action):
    """'Buy Call' -> ('Buy','Call'). Falls back safely."""
    action = (action or "").strip()
    parts = action.split(" ", 1)
    kind = parts[0] if parts and parts[0] in ("Buy", "Sell") else "Buy"
    opt = parts[1].strip() if len(parts) > 1 else ""
    return kind, opt


def _derive_levels(premium):
    """From an option premium, derive stop (-20%) and the two trims (+40% / +80%)."""
    try:
        p = float(premium)
    except (TypeError, ValueError):
        return "", "", ""
    return f"{p * 0.80:.2f}", f"{p * 1.40:.2f}", f"{p * 1.80:.2f}"

@app.route('/journal')
def journal():
    if not _is_logged_in():
        return redirect(url_for('login'))
    items = Trade.query.filter_by(owner=_account_key()).all()
    items.sort(key=lambda t: (t.created_at or datetime.min), reverse=True)
    active = [t for t in items if not t.archived]
    archived = [t for t in items if t.archived]

    def _f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0
    net = sum(_f(t.pnl) for t in archived)
    net_pnl = ('+$%.2f' % net) if net >= 0 else ('-$%.2f' % abs(net))
    wins = sum(1 for t in archived if _f(t.pnl) > 0)
    losses = sum(1 for t in archived if _f(t.pnl) < 0)

    rules = _get_setting('trading_rules', _account_key(), '')
    balance = _get_setting('account_balance', _account_key(), '')
    return render_template('journal.html', active=active, archived=archived,
                           net_pnl=net_pnl, wins=wins, losses=losses,
                           actions=TRADE_ACTIONS, rules=rules, balance=balance)


@app.route('/journal/rules', methods=['POST'])
def journal_rules():
    if not _is_logged_in():
        return redirect(url_for('login'))
    raw = (request.form.get('rules') or '').replace('\r\n', '\n').replace('\r', '\n')
    _set_setting('trading_rules', _account_key(), raw.strip()[:20000])
    db.session.commit()
    flash('Trading rules saved.')
    return redirect(url_for('journal'))


@app.route('/journal/balance', methods=['POST'])
def journal_balance():
    if not _is_logged_in():
        return redirect(url_for('login'))
    raw = request.form.get('account_balance') or ''
    clean = ''.join(c for c in raw if c.isdigit() or c == '.')[:20]
    _set_setting('account_balance', _account_key(), clean)
    db.session.commit()
    flash('Account balance saved.')
    return redirect(url_for('journal'))


@app.route('/journal/archive/<int:tid>', methods=['POST'])
def journal_archive(tid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    t = Trade.query.filter_by(id=tid, owner=_account_key()).first()
    if t:
        raw = request.form.get('pnl') or ''
        t.pnl = ''.join(c for c in raw if c.isdigit() or c in '.-')[:20]
        t.archived = True
        db.session.commit()
        flash('Trade archived.')
    return redirect(url_for('journal'))


@app.route('/journal/unarchive/<int:tid>', methods=['POST'])
def journal_unarchive(tid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    t = Trade.query.filter_by(id=tid, owner=_account_key()).first()
    if t:
        t.archived = False
        db.session.commit()
    return redirect(url_for('journal'))

@app.route('/journal/add', methods=['POST'])
def journal_add():
    if not _is_logged_in():
        return redirect(url_for('login'))
    ticker = (request.form.get('ticker') or '').strip().upper()[:12]
    kind, opt_type = _split_action(request.form.get('atype'))
    strike = (request.form.get('strike') or '').strip()[:20]
    expiration = (request.form.get('expiration') or '').strip()[:20]
    shares = (request.form.get('shares') or '').strip()[:20]
    price = (request.form.get('price') or '').strip()[:20]
    delta = (request.form.get('delta') or '').strip()[:20]
    stock_entry = (request.form.get('stock_entry') or '').strip()[:20]
    take_profit = (request.form.get('take_profit') or '').strip()[:20]
    stop_loss = (request.form.get('stop_loss') or '').strip()[:20]
    notes = (request.form.get('notes') or '').strip()[:20000]
    if ticker or notes:
        db.session.add(Trade(owner=_account_key(), ticker=ticker,
                             kind=kind, opt_type=opt_type, strike=strike,
                             expiration=expiration, shares=shares, price=price,
                             delta=delta, stock_entry=stock_entry,
                             take_profit=take_profit, stop_loss=stop_loss, notes=notes,
                             pnl='', archived=False,
                             created_at=datetime.now(timezone.utc)))
        db.session.commit()
        flash("Logged to journal.")
    return redirect(url_for('journal'))

@app.route('/journal/edit/<int:tid>', methods=['POST'])
def journal_edit(tid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    t = Trade.query.filter_by(id=tid, owner=_account_key()).first()
    if t:
        t.ticker = (request.form.get('ticker') or '').strip().upper()[:12]
        t.kind, t.opt_type = _split_action(request.form.get('atype'))
        t.strike = (request.form.get('strike') or '').strip()[:20]
        t.expiration = (request.form.get('expiration') or '').strip()[:20]
        t.shares = (request.form.get('shares') or '').strip()[:20]
        t.price = (request.form.get('price') or '').strip()[:20]
        t.delta = (request.form.get('delta') or '').strip()[:20]
        t.stock_entry = (request.form.get('stock_entry') or '').strip()[:20]
        t.take_profit = (request.form.get('take_profit') or '').strip()[:20]
        t.stop_loss = (request.form.get('stop_loss') or '').strip()[:20]
        t.notes = (request.form.get('notes') or '').strip()[:20000]
        db.session.commit()
        flash("Entry updated.")
    return redirect(url_for('journal'))

@app.route('/journal/delete/<int:tid>', methods=['POST'])
def journal_delete(tid):
    if not _is_logged_in():
        return redirect(url_for('login'))
    t = Trade.query.filter_by(id=tid, owner=_account_key()).first()
    if t:
        db.session.delete(t); db.session.commit()
        flash("Entry deleted.")
    return redirect(url_for('journal'))

# ---------------------------- #

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True, port=5050)
