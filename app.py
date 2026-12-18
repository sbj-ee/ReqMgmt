import csv
import io
import os
import re
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from urllib.parse import urlparse

import pymysql
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from config import DEFAULT_CONFIG_NAME, config, env_bool

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "login"
migrate = Migrate()
csrf = CSRFProtect()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default="user")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    requirements = db.relationship("Requirement", backref="author", lazy="dynamic")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.role == "admin"


class Project(db.Model):
    __tablename__ = "projects"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class Category(db.Model):
    __tablename__ = "categories"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    requirements = db.relationship("Requirement", backref="category_ref", lazy="dynamic")


class Requirement(db.Model):
    __tablename__ = "requirements"
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"))
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"))
    project_ref = db.relationship("Project", backref=db.backref("requirements", lazy="dynamic"))
    priority = db.Column(db.String(20), default="Medium")
    status = db.Column(db.String(20), default="Draft")
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    PRIORITIES = ["Critical", "High", "Medium", "Low"]
    STATUSES = ["Draft", "Active", "In Review", "Approved", "Deprecated"]


ALLOWED_PRIORITIES = frozenset(Requirement.PRIORITIES)
ALLOWED_STATUSES = frozenset(Requirement.STATUSES)
ALLOWED_ROLES = frozenset({"admin", "user"})

REQUIREMENT_LOADS = (
    joinedload(Requirement.project_ref),
    joinedload(Requirement.category_ref),
    joinedload(Requirement.author),
)


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
USERNAME_RE = re.compile(r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]{0,78}[^\s\x00-\x1f\x7f])?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

REGISTRATION_CLOSED_MESSAGE = (
    "Public registration is disabled. Accounts are created by an administrator."
)


def is_safe_next(target):
    """Return True if target is a safe same-site relative redirect path."""
    if not target or not isinstance(target, str):
        return False
    if "\\" in target:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return False
    return True


def safe_next_url(target, fallback):
    return target if is_safe_next(target) else fallback


def escape_like(value, escape_char="\\"):
    """Escape LIKE wildcards so user input is matched literally."""
    return (
        value.replace(escape_char, escape_char * 2)
        .replace("%", escape_char + "%")
        .replace("_", escape_char + "_")
    )


CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value):
    """Neutralize spreadsheet formula injection in an exported CSV cell."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return text
    if text[0] in CSV_FORMULA_PREFIXES or text.lstrip()[:1] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def password_error(password, minimum):
    if not password:
        return "Password is required."
    if len(password) < minimum:
        return f"Password must be at least {minimum} characters long."
    return None


def validate_username(username):
    if not username:
        return "Username is required."
    if not USERNAME_RE.match(username):
        return (
            "Username must be 1-80 characters, without control characters or "
            "leading/trailing spaces."
        )
    return None


def validate_email(email):
    if not email:
        return "Email is required."
    if len(email) > 120 or not EMAIL_RE.match(email):
        return "Please enter a valid email address."
    return None


def admin_count():
    return User.query.filter_by(role="admin").count()


class SlidingWindowRateLimiter:
    """Simple in-memory sliding-window limiter keyed by arbitrary strings.

    State is per process; with several Gunicorn workers each worker keeps its
    own counters, which is acceptable for a small self-hosted deployment.
    """

    def __init__(self):
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key, now, window):
        hits = self._hits[key]
        while hits and hits[0] <= now - window:
            hits.popleft()
        return hits

    def is_limited(self, keys, limit, window, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            return any(len(self._prune(k, now, window)) >= limit for k in keys)

    def record(self, keys, window, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            for k in keys:
                self._prune(k, now, window).append(now)

    def clear(self, keys):
        with self._lock:
            for k in keys:
                self._hits.pop(k, None)

    def reset(self):
        with self._lock:
            self._hits.clear()


login_rate_limiter = SlidingWindowRateLimiter()


def reset_login_rate_limiter():
    """Clear all login rate-limit counters (used by tests)."""
    login_rate_limiter.reset()


CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' https://cdn.jsdelivr.net",
        # 'unsafe-inline' for styles: templates use a few style="" attributes,
        # and Bootstrap sets inline styles for dropdown positioning.
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "img-src 'self' data:",
        "font-src 'self' https://cdn.jsdelivr.net",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

DEFAULT_CATEGORIES = [
    "Compliance",
    "Regulatory",
    "Business Rule",
    "Security",
    "Operational",
]


def ensure_database_exists(app):
    """Create the MySQL/MariaDB database if it doesn't exist.

    Skipped for SQLite, when AUTO_CREATE_DB is false (so a least-privilege
    application user without CREATE DATABASE works), and when no database is
    configured.
    """
    if not app.config.get("AUTO_CREATE_DB", True):
        return
    uri = app.config.get("SQLALCHEMY_DATABASE_URI")
    if not uri:
        return
    url = make_url(uri)
    if url.get_backend_name() not in ("mysql", "mariadb"):
        return

    db_name = url.database or os.environ.get("DB_NAME", "requirements")
    if not DB_NAME_RE.match(db_name):
        raise RuntimeError(
            "Invalid database name: only letters, digits, and underscores are allowed."
        )
    conn = pymysql.connect(
        host=url.host or "localhost",
        port=url.port or 3306,
        user=url.username,
        password=url.password or "",
    )
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}`")
    finally:
        conn.close()


def seed_categories():
    """Insert default categories if the table is empty."""
    if Category.query.count() == 0:
        for name in DEFAULT_CATEGORIES:
            db.session.add(Category(name=name))
        db.session.commit()


def _running_migration_command():
    """Return True when invoked as a Flask-Migrate CLI command (flask db ...)."""
    argv = sys.argv
    if not argv:
        return False
    prog = os.path.basename(argv[0])
    # "flask db ..." or "python -m flask db ..." (argv[0] is flask/__main__.py).
    is_flask = prog.startswith("flask") or (
        prog == "__main__.py" and os.path.basename(os.path.dirname(argv[0])) == "flask"
    )
    return is_flask and "db" in argv[1:]


def create_app(config_name=None):
    if config_name is None:
        config_name = os.environ.get("FLASK_CONFIG") or DEFAULT_CONFIG_NAME
    if config_name not in config:
        raise RuntimeError(
            f"Unknown FLASK_CONFIG {config_name!r}; expected one of: "
            + ", ".join(sorted(k for k in config if k != "default"))
        )

    app = Flask(__name__)
    app.config.from_object(config[config_name])
    config[config_name].init_app(app)

    if "AUTO_CREATE_DB" in os.environ and config_name != "testing":
        app.config["AUTO_CREATE_DB"] = env_bool("AUTO_CREATE_DB", True)

    if app.config.get("USE_PROXY_FIX"):
        app.wsgi_app = ProxyFix(
            app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
        )

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    csrf.init_app(app)

    ensure_database_exists(app)

    # Keep the historical create_all() bootstrap for normal startup, but skip
    # it for "flask db ..." commands so that "flask db upgrade" can build a
    # fresh database from the migration scripts.
    if not _running_migration_command():
        with app.app_context():
            db.create_all()
            seed_categories()

    register_hooks(app)
    register_routes(app)
    return app


def register_hooks(app):
    @app.after_request
    def set_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000"
            )
        return response

    @app.context_processor
    def inject_globals():
        try:
            registration_open = db.session.query(User.id).first() is None
        except Exception:  # database unavailable (e.g. error pages)
            registration_open = False
        return {
            "registration_open": registration_open,
            "min_password_length": app.config.get("MIN_PASSWORD_LENGTH", 8),
            "app_version": app.config.get("APP_VERSION", "unknown"),
        }

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        return (
            render_template(
                "error.html",
                code=400,
                message="The form submission could not be verified (invalid or "
                "missing CSRF token). Please go back, reload the page, and try again.",
            ),
            400,
        )

    @app.errorhandler(429)
    def handle_rate_limited(error):
        return (
            render_template(
                "error.html",
                code=429,
                message="Too many login attempts. Please wait a few minutes and try again.",
            ),
            429,
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

ITEMS_PER_PAGE = 20


def register_routes(app):

    def min_pw():
        return app.config.get("MIN_PASSWORD_LENGTH", 8)

    def requirement_filters_query():
        """Build the filtered requirements query shared by the list and export."""
        query = Requirement.query.options(*REQUIREMENT_LOADS)

        search = request.args.get("q", "").strip()
        if search:
            pattern = f"%{escape_like(search)}%"
            query = query.filter(
                db.or_(
                    Requirement.title.ilike(pattern, escape="\\"),
                    Requirement.description.ilike(pattern, escape="\\"),
                )
            )

        status = request.args.get("status", "")
        if status:
            query = query.filter_by(status=status)

        category = request.args.get("category", "", type=int)
        if category:
            query = query.filter_by(category_id=category)

        priority = request.args.get("priority", "")
        if priority:
            query = query.filter_by(priority=priority)

        project = request.args.get("project", "", type=int)
        if project:
            query = query.filter_by(project_id=project)

        filters = {
            "q": search,
            "status": status,
            "category": category,
            "priority": priority,
            "project": project,
        }
        return query, filters

    def commit_or_flash(message):
        """Commit; on integrity errors roll back and flash a message.

        Returns True on success, False on IntegrityError.
        """
        try:
            db.session.commit()
            return True
        except IntegrityError:
            db.session.rollback()
            flash(message, "danger")
            return False

    def requirement_form_values():
        """Read and validate requirement form fields."""
        values = {
            "title": request.form.get("title", "").strip(),
            "description": request.form.get("description", "").strip(),
            "category_id": request.form.get("category_id", type=int) or None,
            "project_id": request.form.get("project_id", type=int) or None,
            "priority": request.form.get("priority", ""),
            "status": request.form.get("status", ""),
        }
        errors = []
        if not values["title"]:
            errors.append("Title is required.")
        elif len(values["title"]) > 200:
            errors.append("Title must be 200 characters or fewer.")
        if values["priority"] not in ALLOWED_PRIORITIES:
            errors.append("Invalid priority.")
        if values["status"] not in ALLOWED_STATUSES:
            errors.append("Invalid status.")
        if values["category_id"] and db.session.get(Category, values["category_id"]) is None:
            errors.append("Selected category does not exist.")
        if values["project_id"] and db.session.get(Project, values["project_id"]) is None:
            errors.append("Selected project does not exist.")
        return values, errors

    def render_requirement_form(requirement, submitted=None, status_code=200):
        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        return (
            render_template(
                "requirement_form.html",
                requirement=requirement,
                submitted=submitted,
                categories=categories,
                projects=projects,
                statuses=Requirement.STATUSES,
                priorities=Requirement.PRIORITIES,
            ),
            status_code,
        )

    # -- Health -------------------------------------------------------------

    @app.route("/health")
    def health():
        try:
            db.session.execute(db.text("SELECT 1"))
            return (
                jsonify(
                    status="ok",
                    database="ok",
                    version=app.config.get("APP_VERSION", "unknown"),
                ),
                200,
            )
        except Exception:
            db.session.rollback()
            return (
                jsonify(
                    status="error",
                    database="unavailable",
                    version=app.config.get("APP_VERSION", "unknown"),
                ),
                503,
            )

    # -- Auth ---------------------------------------------------------------

    @app.route("/register", methods=["GET", "POST"])
    def register():
        # Public registration is only available to bootstrap the first
        # (administrator) account. After that, admins create accounts.
        if db.session.query(User.id).first() is not None:
            flash(REGISTRATION_CLOSED_MESSAGE, "warning")
            return redirect(url_for("login"))

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "")

            errors = [
                e
                for e in (
                    validate_username(username),
                    validate_email(email),
                    password_error(password, min_pw()),
                )
                if e
            ]
            if errors:
                for e in errors:
                    flash(e, "danger")
                return render_template("register.html"), 400

            user = User(username=username, email=email, role="admin")
            user.set_password(password)
            db.session.add(user)
            if not commit_or_flash("Could not create the account. Please try again."):
                return redirect(url_for("register"))
            flash("Administrator account created. Please log in.", "success")
            return redirect(url_for("login"))
        return render_template("register.html")

    def login_limit_keys(username):
        ip = request.remote_addr or "unknown"
        return [f"ip:{ip}", f"user:{username.lower()}"]

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            from flask import session

            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            limit_enabled = app.config.get("RATELIMIT_ENABLED", True)
            keys = login_limit_keys(username)
            limit = app.config.get("LOGIN_RATE_LIMIT_ATTEMPTS", 10)
            window = app.config.get("LOGIN_RATE_LIMIT_WINDOW", 300)

            if limit_enabled and login_rate_limiter.is_limited(keys, limit, window):
                body = render_template(
                    "error.html",
                    code=429,
                    message="Too many login attempts. Please wait a few minutes and try again.",
                )
                return body, 429, {"Retry-After": str(window)}

            user = User.query.filter_by(username=username).first() if username else None
            if user and user.check_password(password):
                if limit_enabled:
                    login_rate_limiter.clear(keys)
                login_user(user)
                session.permanent = True
                next_page = request.args.get("next")
                return redirect(safe_next_url(next_page, url_for("index")))

            if limit_enabled:
                login_rate_limiter.record(keys, window)
            flash("Invalid username or password.", "danger")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout():
        logout_user()
        flash("Logged out.", "info")
        return redirect(url_for("login"))

    # -- Requirements -------------------------------------------------------

    @app.route("/")
    @login_required
    def index():
        page = request.args.get("page", 1, type=int)
        query, filters = requirement_filters_query()
        query = query.order_by(Requirement.updated_at.desc())
        pagination = query.paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)

        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        return render_template(
            "requirements.html",
            requirements=pagination.items,
            pagination=pagination,
            categories=categories,
            projects=projects,
            statuses=Requirement.STATUSES,
            priorities=Requirement.PRIORITIES,
            filters=filters,
        )

    @app.route("/requirement/new", methods=["GET", "POST"])
    @login_required
    def requirement_new():
        if request.method == "POST":
            values, errors = requirement_form_values()
            if errors:
                for e in errors:
                    flash(e, "danger")
                return render_requirement_form(None, submitted=values, status_code=400)
            req = Requirement(
                title=values["title"],
                description=values["description"],
                category_id=values["category_id"],
                project_id=values["project_id"],
                priority=values["priority"],
                status=values["status"],
                author_id=current_user.id,
            )
            db.session.add(req)
            db.session.commit()
            flash("Requirement created.", "success")
            return redirect(url_for("requirement_view", id=req.id))
        return render_requirement_form(None)

    @app.route("/requirement/<int:id>")
    @login_required
    def requirement_view(id):
        req = db.session.get(Requirement, id) or abort(404)
        return render_template("requirement.html", requirement=req)

    @app.route("/requirement/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def requirement_edit(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)

        if request.method == "POST":
            values, errors = requirement_form_values()
            if errors:
                for e in errors:
                    flash(e, "danger")
                return render_requirement_form(req, submitted=values, status_code=400)
            req.title = values["title"]
            req.description = values["description"]
            req.category_id = values["category_id"]
            req.project_id = values["project_id"]
            req.priority = values["priority"]
            req.status = values["status"]
            db.session.commit()
            flash("Requirement updated.", "success")
            return redirect(url_for("requirement_view", id=req.id))
        return render_requirement_form(req)

    @app.route("/requirement/<int:id>/delete", methods=["POST"])
    @login_required
    def requirement_delete(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        db.session.delete(req)
        db.session.commit()
        flash("Requirement deleted.", "info")
        return redirect(url_for("index"))

    # -- Export -------------------------------------------------------------

    @app.route("/export")
    @login_required
    def export_csv():
        query, _filters = requirement_filters_query()
        requirements = query.order_by(Requirement.updated_at.desc()).all()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Title", "Description", "Project", "Category", "Priority", "Status", "Author", "Created", "Updated"])
        for req in requirements:
            row = [
                req.id,
                req.title,
                req.description or "",
                req.project_ref.name if req.project_ref else "",
                req.category_ref.name if req.category_ref else "",
                req.priority,
                req.status,
                req.author.username,
                req.created_at.strftime("%Y-%m-%d %H:%M") if req.created_at else "",
                req.updated_at.strftime("%Y-%m-%d %H:%M") if req.updated_at else "",
            ]
            writer.writerow([csv_safe(cell) for cell in row])

        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=requirements.csv"},
        )

    # -- Users (admin) -----------------------------------------------------

    def user_form_errors(username, email, role, password, require_password):
        errors = [e for e in (validate_username(username), validate_email(email)) if e]
        if role not in ALLOWED_ROLES:
            errors.append("Invalid role.")
        if require_password or password:
            err = password_error(password, min_pw())
            if err:
                errors.append(err)
        return errors

    @app.route("/users")
    @login_required
    def users():
        if not current_user.is_admin:
            abort(403)
        all_users = User.query.order_by(User.username).all()
        counts = dict(
            db.session.query(Requirement.author_id, db.func.count(Requirement.id))
            .group_by(Requirement.author_id)
            .all()
        )
        return render_template("users.html", users=all_users, requirement_counts=counts)

    @app.route("/user/new", methods=["GET", "POST"])
    @login_required
    def user_new():
        if not current_user.is_admin:
            abort(403)
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            role = request.form.get("role", "")

            errors = user_form_errors(username, email, role, password, require_password=True)
            if User.query.filter_by(username=username).first():
                errors.append("Username already taken.")
            if User.query.filter_by(email=email).first():
                errors.append("Email already registered.")
            if errors:
                for e in errors:
                    flash(e, "danger")
                return redirect(url_for("user_new"))

            user = User(username=username, email=email, role=role)
            user.set_password(password)
            db.session.add(user)
            if not commit_or_flash("Username or email already registered."):
                return redirect(url_for("user_new"))
            flash("User created.", "success")
            return redirect(url_for("users"))
        return render_template("user_form.html", edit_user=None, roles=["admin", "user"])

    @app.route("/user/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def user_edit(id):
        if not current_user.is_admin:
            abort(403)
        user = db.session.get(User, id) or abort(404)
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip()
            role = request.form.get("role", "")
            password = request.form.get("password", "")

            errors = user_form_errors(username, email, role, password, require_password=False)
            dup_name = User.query.filter(User.username == username, User.id != user.id).first()
            if dup_name:
                errors.append("Username already taken.")
            dup_email = User.query.filter(User.email == email, User.id != user.id).first()
            if dup_email:
                errors.append("Email already registered.")

            if role in ALLOWED_ROLES and user.role == "admin" and role != "admin":
                if user.id == current_user.id:
                    errors.append("You cannot remove your own administrator role.")
                elif admin_count() <= 1:
                    errors.append("Cannot demote the last remaining administrator.")

            if errors:
                for e in errors:
                    flash(e, "danger")
                return redirect(url_for("user_edit", id=user.id))

            user.username = username
            user.email = email
            user.role = role
            if password:
                user.set_password(password)
            if not commit_or_flash("Username or email already registered."):
                return redirect(url_for("user_edit", id=user.id))
            flash("User updated.", "success")
            return redirect(url_for("users"))
        return render_template("user_form.html", edit_user=user, roles=["admin", "user"])

    @app.route("/user/<int:id>/delete", methods=["POST"])
    @login_required
    def user_delete(id):
        if not current_user.is_admin:
            abort(403)
        user = db.session.get(User, id) or abort(404)
        if user.id == current_user.id:
            flash("Cannot delete your own account.", "danger")
            return redirect(url_for("users"))
        if user.role == "admin" and admin_count() <= 1:
            flash("Cannot delete the last remaining administrator.", "danger")
            return redirect(url_for("users"))
        if user.requirements.count() > 0:
            flash("Cannot delete a user that has requirements. Reassign them first.", "danger")
            return redirect(url_for("users"))
        db.session.delete(user)
        if not commit_or_flash("Could not delete the user."):
            return redirect(url_for("users"))
        flash("User deleted.", "info")
        return redirect(url_for("users"))

    @app.route("/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        if request.method == "POST":
            current_pw = request.form.get("current_password", "")
            new_pw = request.form.get("new_password", "")
            if not current_user.check_password(current_pw):
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("change_password"))
            err = password_error(new_pw, min_pw())
            if err:
                flash(err.replace("Password", "New password", 1), "danger")
                return redirect(url_for("change_password"))
            current_user.set_password(new_pw)
            db.session.commit()
            flash("Password changed.", "success")
            return redirect(url_for("index"))
        return render_template("change_password.html")

    # -- Categories (admin) -------------------------------------------------

    def category_name_error(name):
        if not name:
            return "Category name is required."
        if len(name) > 80:
            return "Category name must be 80 characters or fewer."
        return None

    @app.route("/categories")
    @login_required
    def categories():
        if not current_user.is_admin:
            abort(403)
        all_categories = Category.query.order_by(Category.name).all()
        counts = dict(
            db.session.query(Requirement.category_id, db.func.count(Requirement.id))
            .group_by(Requirement.category_id)
            .all()
        )
        return render_template(
            "categories.html", categories=all_categories, requirement_counts=counts
        )

    @app.route("/category/new", methods=["GET", "POST"])
    @login_required
    def category_new():
        if not current_user.is_admin:
            abort(403)
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            err = category_name_error(name)
            if not err and Category.query.filter_by(name=name).first():
                err = "Category already exists."
            if err:
                flash(err, "danger")
                return redirect(url_for("category_new"))
            db.session.add(Category(name=name))
            if not commit_or_flash("Category already exists."):
                return redirect(url_for("category_new"))
            flash("Category created.", "success")
            return redirect(url_for("categories"))
        return render_template("category_form.html", category=None)

    @app.route("/category/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def category_edit(id):
        if not current_user.is_admin:
            abort(403)
        cat = db.session.get(Category, id) or abort(404)
        if request.method == "POST":
            new_name = request.form.get("name", "").strip()
            err = category_name_error(new_name)
            if not err:
                existing = Category.query.filter_by(name=new_name).first()
                if existing and existing.id != cat.id:
                    err = "Category already exists."
            if err:
                flash(err, "danger")
                return redirect(url_for("category_edit", id=cat.id))
            cat.name = new_name
            if not commit_or_flash("Category already exists."):
                return redirect(url_for("category_edit", id=cat.id))
            flash("Category updated.", "success")
            return redirect(url_for("categories"))
        return render_template("category_form.html", category=cat)

    @app.route("/category/<int:id>/delete", methods=["POST"])
    @login_required
    def category_delete(id):
        if not current_user.is_admin:
            abort(403)
        cat = db.session.get(Category, id) or abort(404)
        if cat.requirements.count() > 0:
            flash("Cannot delete a category that has requirements.", "danger")
            return redirect(url_for("categories"))
        db.session.delete(cat)
        db.session.commit()
        flash("Category deleted.", "info")
        return redirect(url_for("categories"))

    # -- Projects -----------------------------------------------------------

    def project_name_error(name):
        if not name:
            return "Project name is required."
        if len(name) > 120:
            return "Project name must be 120 characters or fewer."
        return None

    @app.route("/projects")
    @login_required
    def projects():
        all_projects = Project.query.order_by(Project.name).all()
        counts = dict(
            db.session.query(Requirement.project_id, db.func.count(Requirement.id))
            .group_by(Requirement.project_id)
            .all()
        )
        return render_template(
            "projects.html", projects=all_projects, requirement_counts=counts
        )

    @app.route("/project/new", methods=["GET", "POST"])
    @login_required
    def project_new():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            err = project_name_error(name)
            if not err and Project.query.filter_by(name=name).first():
                err = "Project name already exists."
            if err:
                flash(err, "danger")
                return redirect(url_for("project_new"))
            proj = Project(
                name=name,
                description=request.form.get("description", "").strip(),
            )
            db.session.add(proj)
            if not commit_or_flash("Project name already exists."):
                return redirect(url_for("project_new"))
            flash("Project created.", "success")
            return redirect(url_for("project_view", id=proj.id))
        return render_template("project_form.html", project=None)

    @app.route("/project/<int:id>")
    @login_required
    def project_view(id):
        proj = db.session.get(Project, id) or abort(404)
        page = request.args.get("page", 1, type=int)
        pagination = (
            proj.requirements.options(*REQUIREMENT_LOADS)
            .order_by(Requirement.updated_at.desc())
            .paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)
        )
        return render_template(
            "project.html",
            project=proj,
            requirements=pagination.items,
            pagination=pagination,
        )

    @app.route("/project/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def project_edit(id):
        if not current_user.is_admin:
            abort(403)
        proj = db.session.get(Project, id) or abort(404)
        if request.method == "POST":
            new_name = request.form.get("name", "").strip()
            err = project_name_error(new_name)
            if not err:
                existing = Project.query.filter_by(name=new_name).first()
                if existing and existing.id != proj.id:
                    err = "Project name already exists."
            if err:
                flash(err, "danger")
                return redirect(url_for("project_edit", id=proj.id))
            proj.name = new_name
            proj.description = request.form.get("description", "").strip()
            if not commit_or_flash("Project name already exists."):
                return redirect(url_for("project_edit", id=proj.id))
            flash("Project updated.", "success")
            return redirect(url_for("project_view", id=proj.id))
        return render_template("project_form.html", project=proj)

    @app.route("/project/<int:id>/delete", methods=["POST"])
    @login_required
    def project_delete(id):
        if not current_user.is_admin:
            abort(403)
        proj = db.session.get(Project, id) or abort(404)
        if proj.requirements.count() > 0:
            flash("Cannot delete a project that has requirements.", "danger")
            return redirect(url_for("project_view", id=proj.id))
        db.session.delete(proj)
        db.session.commit()
        flash("Project deleted.", "info")
        return redirect(url_for("projects"))


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    application = create_app()
    application.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5003")),
        debug=env_bool("FLASK_DEBUG", False),
    )
