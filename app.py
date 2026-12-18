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
import sqlalchemy as sa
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
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from config import DEFAULT_CONFIG_NAME, config, env_bool
import transfer
from rm import (
    ALLOWED_LINK_TYPES,
    ALLOWED_WORKFLOW_STATUSES,
    CREATION_STATUSES,
    LINK_TYPE_LABELS,
    LINK_TYPES,
    UNASSIGNED_PROJECT_KEY,
    WORKFLOW_STATUSES,
    allowed_transitions,
    build_requirement_tree,
    can_transition,
    compute_revision_diff,
    derive_project_key,
    format_req_key,
    normalize_project_key,
    validate_project_key,
    would_create_cycle,
)

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "login"
migrate = Migrate()
csrf = CSRFProtect()

import apitokens  # noqa: E402

ApiToken = apitokens.make_model(db)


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
    requirements = db.relationship(
        "Requirement",
        foreign_keys="Requirement.author_id",
        backref="author",
        lazy="dynamic",
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.role == "admin"


class Project(db.Model):
    __tablename__ = "projects"
    __table_args__ = (
        db.UniqueConstraint("key", name="uq_projects_key"),
    )
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    key = db.Column(db.String(12), nullable=False)
    next_req_seq = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class Category(db.Model):
    __tablename__ = "categories"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    requirements = db.relationship("Requirement", backref="category_ref", lazy="dynamic")


class Requirement(db.Model):
    __tablename__ = "requirements"
    __table_args__ = (
        db.UniqueConstraint("req_key", name="uq_requirements_req_key"),
        db.Index("ix_requirements_req_key", "req_key"),
        db.Index("ix_requirements_is_deleted", "is_deleted"),
        db.Index("ix_requirements_parent_id", "parent_id"),
    )
    id = db.Column(db.Integer, primary_key=True)
    req_key = db.Column(db.String(32), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"))
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"))
    project_ref = db.relationship("Project", backref=db.backref("requirements", lazy="dynamic"))
    priority = db.Column(db.String(20), default="Medium")
    status = db.Column(db.String(20), default="Draft")
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    revision_number = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    is_deleted = db.Column(db.Boolean, nullable=False, default=False, server_default=sa.false())
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_requirements_deleted_by_id"),
        nullable=True,
    )
    approved_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_requirements_approved_by_id"),
        nullable=True,
    )
    approved_at = db.Column(db.DateTime, nullable=True)
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey("requirements.id", name="fk_requirements_parent_id"),
        nullable=True,
    )
    sort_order = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    deleted_by = db.relationship("User", foreign_keys=[deleted_by_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    parent = db.relationship(
        "Requirement",
        remote_side=[id],
        foreign_keys=[parent_id],
        backref=db.backref("children", lazy="dynamic"),
    )

    PRIORITIES = ["Critical", "High", "Medium", "Low"]
    STATUSES = WORKFLOW_STATUSES


class RequirementRevision(db.Model):
    __tablename__ = "requirement_revisions"
    __table_args__ = (
        db.UniqueConstraint("requirement_id", "revision_number", name="uq_req_revisions_req_rev"),
        db.Index("ix_req_revisions_requirement_id", "requirement_id"),
    )
    id = db.Column(db.Integer, primary_key=True)
    requirement_id = db.Column(
        db.Integer,
        db.ForeignKey("requirements.id", name="fk_req_revisions_requirement_id", ondelete="CASCADE"),
        nullable=False,
    )
    revision_number = db.Column(db.Integer, nullable=False)
    action = db.Column(db.String(32), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    category_id = db.Column(
        db.Integer,
        db.ForeignKey("categories.id", name="fk_req_revisions_category_id", ondelete="SET NULL"),
        nullable=True,
    )
    priority = db.Column(db.String(20), nullable=True)
    status = db.Column(db.String(20), nullable=True)
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey("requirements.id", name="fk_req_revisions_parent_id", ondelete="SET NULL"),
        nullable=True,
    )
    change_rationale = db.Column(db.Text, nullable=True)
    changed_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_req_revisions_changed_by_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    requirement = db.relationship(
        "Requirement",
        foreign_keys=[requirement_id],
        backref=db.backref(
            "revisions",
            lazy="dynamic",
            order_by="RequirementRevision.revision_number.desc()",
            cascade="all, delete-orphan",
        ),
    )
    changed_by = db.relationship("User", foreign_keys=[changed_by_id])
    category_ref = db.relationship("Category", foreign_keys=[category_id])
    parent_ref = db.relationship("Requirement", foreign_keys=[parent_id])


class RequirementLink(db.Model):
    __tablename__ = "requirement_links"
    __table_args__ = (
        db.UniqueConstraint("source_id", "target_id", "link_type", name="uq_req_links_src_tgt_type"),
        db.Index("ix_req_links_source_id", "source_id"),
        db.Index("ix_req_links_target_id", "target_id"),
        db.Index("ix_req_links_is_suspect", "is_suspect"),
    )
    id = db.Column(db.Integer, primary_key=True)
    source_id = db.Column(
        db.Integer,
        db.ForeignKey("requirements.id", name="fk_req_links_source_id", ondelete="CASCADE"),
        nullable=False,
    )
    target_id = db.Column(
        db.Integer,
        db.ForeignKey("requirements.id", name="fk_req_links_target_id", ondelete="CASCADE"),
        nullable=False,
    )
    link_type = db.Column(db.String(32), nullable=False)
    is_suspect = db.Column(db.Boolean, nullable=False, default=False, server_default=sa.false())
    suspect_reason = db.Column(db.String(255), nullable=True)
    suspect_at = db.Column(db.DateTime, nullable=True)
    created_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_req_links_created_by_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    cleared_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_req_links_cleared_by_id", ondelete="SET NULL"),
        nullable=True,
    )
    cleared_at = db.Column(db.DateTime, nullable=True)

    source = db.relationship(
        "Requirement",
        foreign_keys=[source_id],
        backref=db.backref("outgoing_links", lazy="dynamic", cascade="all, delete-orphan"),
    )
    target = db.relationship(
        "Requirement",
        foreign_keys=[target_id],
        backref=db.backref("incoming_links", lazy="dynamic", cascade="all, delete-orphan"),
    )
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    cleared_by = db.relationship("User", foreign_keys=[cleared_by_id])


ALLOWED_PRIORITIES = frozenset(Requirement.PRIORITIES)
ALLOWED_STATUSES = ALLOWED_WORKFLOW_STATUSES
ALLOWED_ROLES = frozenset({"admin", "user"})

REQUIREMENT_LOADS = (
    joinedload(Requirement.project_ref),
    joinedload(Requirement.category_ref),
    joinedload(Requirement.author),
    joinedload(Requirement.parent),
    joinedload(Requirement.approved_by),
)


def _next_unassigned_seq(session, pending_keys):
    """Return the next unused integer sequence for GEN-REQ-NNNN."""
    prefix = f"{UNASSIGNED_PROJECT_KEY}-REQ-"
    existing = [
        row[0]
        for row in session.query(Requirement.req_key)
        .filter(Requirement.req_key.like(f"{prefix}%"))
        .all()
    ]
    existing.extend(k for k in pending_keys if k.startswith(prefix))
    max_seq = 0
    for key in existing:
        tail = key[len(prefix) :]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return max_seq + 1


@event.listens_for(db.session, "before_flush")
def _auto_assign_keys(session, flush_context, instances):
    """Ensure new Project.key and Requirement.req_key values are always assigned."""
    new_projects = [obj for obj in session.new if isinstance(obj, Project)]
    if new_projects:
        existing_proj_keys = {
            row[0] for row in session.query(Project.key).all() if row[0]
        }
        for proj in new_projects:
            if proj.next_req_seq is None:
                proj.next_req_seq = 1
            if proj.key:
                proj.key = normalize_project_key(proj.key)
            else:
                proj.key = derive_project_key(proj.name, existing_proj_keys)
            existing_proj_keys.add(proj.key)

    new_reqs = [obj for obj in session.new if isinstance(obj, Requirement)]
    if new_reqs:
        pending_req_keys = {r.req_key for r in new_reqs if r.req_key}
        for req in new_reqs:
            if req.revision_number is None:
                req.revision_number = 1
            if req.is_deleted is None:
                req.is_deleted = False
            if req.sort_order is None:
                req.sort_order = 0
            if req.req_key:
                continue

            proj = req.project_ref
            if proj is None and req.project_id is not None:
                proj = session.get(Project, req.project_id)

            if proj is not None:
                if not proj.key:
                    existing_proj_keys = {
                        row[0] for row in session.query(Project.key).all() if row[0]
                    }
                    proj.key = derive_project_key(proj.name, existing_proj_keys)
                seq = proj.next_req_seq or 1
                candidate = format_req_key(proj.key, seq)
                while (
                    candidate in pending_req_keys
                    or session.query(Requirement.id)
                    .filter_by(req_key=candidate)
                    .first()
                    is not None
                ):
                    seq += 1
                    candidate = format_req_key(proj.key, seq)
                req.req_key = candidate
                proj.next_req_seq = seq + 1
            else:
                seq = _next_unassigned_seq(session, pending_req_keys)
                req.req_key = format_req_key(UNASSIGNED_PROJECT_KEY, seq)
            pending_req_keys.add(req.req_key)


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


def record_revision(req, action, user_id, rationale=None, increment=True):
    """Record a RequirementRevision snapshot for req.

    For initial creation pass increment=False (revision_number is already 1).
    """
    if increment:
        req.revision_number = (req.revision_number or 0) + 1
    else:
        req.revision_number = req.revision_number or 1

    db.session.flush()
    rev = RequirementRevision(
        requirement_id=req.id,
        revision_number=req.revision_number,
        action=action,
        title=req.title,
        description=req.description,
        category_id=req.category_id,
        priority=req.priority,
        status=req.status,
        parent_id=req.parent_id,
        change_rationale=(rationale or "").strip() or None,
        changed_by_id=user_id,
        created_at=datetime.now(timezone.utc),
    )
    db.session.add(rev)
    return rev


def flag_suspect_links(req, reason):
    """Mark all trace links attached to req as suspect."""
    now = datetime.now(timezone.utc)
    links = RequirementLink.query.filter(
        db.or_(RequirementLink.source_id == req.id, RequirementLink.target_id == req.id)
    ).all()
    for link in links:
        link.is_suspect = True
        link.suspect_reason = reason[:255]
        link.suspect_at = now
        link.cleared_by_id = None
        link.cleared_at = None
    return len(links)


def suspect_link_counts(req_ids):
    """Return {req_id: suspect_link_count} in one query (avoids N+1)."""
    if not req_ids:
        return {}
    id_set = set(req_ids)
    counts = defaultdict(int)
    rows = (
        db.session.query(RequirementLink.source_id, RequirementLink.target_id)
        .filter(
            RequirementLink.is_suspect.is_(True),
            db.or_(
                RequirementLink.source_id.in_(id_set),
                RequirementLink.target_id.in_(id_set),
            ),
        )
        .all()
    )
    for src_id, tgt_id in rows:
        if src_id in id_set:
            counts[src_id] += 1
        if tgt_id in id_set:
            counts[tgt_id] += 1
    return dict(counts)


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
    helpers = register_routes(app)

    import api_v1

    # Bearer-token requests to /api/v1 carry no cookies, so CSRF does not apply
    # to them; api_v1 enforces CSRF itself for session-authenticated writes.
    api_v1.register_api(app, helpers)
    api_v1.register_error_handlers(app)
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
            "link_type_labels": LINK_TYPE_LABELS,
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

SORT_COLUMNS = {
    "req_key": Requirement.req_key,
    "title": Requirement.title,
    "priority": Requirement.priority,
    "status": Requirement.status,
    "updated_at": Requirement.updated_at,
}


def register_routes(app):

    def min_pw():
        return app.config.get("MIN_PASSWORD_LENGTH", 8)

    def requirement_filters_query():
        """Build the filtered active requirements query shared by list and export."""
        query = Requirement.query.options(*REQUIREMENT_LOADS).filter(
            Requirement.is_deleted.is_(False)
        )

        search = request.args.get("q", "").strip()
        if search:
            pattern = f"%{escape_like(search)}%"
            query = query.filter(
                db.or_(
                    Requirement.req_key.ilike(pattern, escape="\\"),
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

        suspect = request.args.get("suspect", "")
        if suspect == "1":
            suspect_src = db.session.query(RequirementLink.source_id).filter(
                RequirementLink.is_suspect.is_(True)
            )
            suspect_tgt = db.session.query(RequirementLink.target_id).filter(
                RequirementLink.is_suspect.is_(True)
            )
            query = query.filter(
                db.or_(
                    Requirement.id.in_(suspect_src),
                    Requirement.id.in_(suspect_tgt),
                )
            )

        sort = request.args.get("sort", "updated_at")
        if sort not in SORT_COLUMNS:
            sort = "updated_at"
        sort_dir = request.args.get("dir", "desc" if sort == "updated_at" else "asc")
        if sort_dir not in ("asc", "desc"):
            sort_dir = "desc" if sort == "updated_at" else "asc"

        col = SORT_COLUMNS[sort]
        order_expr = col.asc() if sort_dir == "asc" else col.desc()
        query = query.order_by(order_expr, Requirement.id.asc())

        filters = {
            "q": search,
            "status": status,
            "category": category,
            "priority": priority,
            "project": project,
            "suspect": suspect,
            "sort": sort,
            "dir": sort_dir,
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

    def validate_parent(parent_id, project_id, req_id=None):
        """Validate parent_id for same-project, non-deleted, and cycle safety."""
        if parent_id is None:
            return None
        if req_id is not None and parent_id == req_id:
            return "A requirement cannot be its own parent."
        parent = db.session.get(Requirement, parent_id)
        if parent is None or parent.is_deleted:
            return "Selected parent requirement does not exist."
        if project_id is None or parent.project_id != project_id:
            return "Parent requirement must belong to the same project."
        rows = (
            db.session.query(Requirement.id, Requirement.parent_id)
            .filter(
                Requirement.project_id == project_id,
                Requirement.is_deleted.is_(False),
            )
            .all()
        )
        parent_lookup = {rid: pid for rid, pid in rows}
        if would_create_cycle(req_id, parent_id, parent_lookup):
            return "Cannot set parent: this would create a circular hierarchy."
        return None

    def requirement_form_values(existing_req=None):
        """Read and validate requirement form fields."""
        raw_sort_order = request.form.get("sort_order", "0").strip()
        sort_order_err = None
        if raw_sort_order == "":
            sort_order = existing_req.sort_order if existing_req else 0
        else:
            try:
                sort_order = int(raw_sort_order)
            except ValueError:
                sort_order = 0
                sort_order_err = "Sort order must be an integer."

        project_id = (
            existing_req.project_id
            if existing_req is not None
            else (request.form.get("project_id", type=int) or None)
        )
        if existing_req is not None:
            submitted_status = request.form.get("status", "").strip()
            status_val = submitted_status if submitted_status else existing_req.status
        else:
            status_val = request.form.get("status", "").strip()

        values = {
            "title": request.form.get("title", "").strip(),
            "description": request.form.get("description", "").strip(),
            "category_id": request.form.get("category_id", type=int) or None,
            "project_id": project_id,
            "parent_id": request.form.get("parent_id", type=int) or None,
            "sort_order": sort_order,
            "priority": request.form.get("priority", ""),
            "status": status_val,
            "change_rationale": request.form.get("change_rationale", "").strip(),
        }
        errors = []
        http_status = 400

        if not values["title"]:
            errors.append("Title is required.")
        elif len(values["title"]) > 200:
            errors.append("Title must be 200 characters or fewer.")
        if values["priority"] not in ALLOWED_PRIORITIES:
            errors.append("Invalid priority.")
        if sort_order_err:
            errors.append(sort_order_err)

        if existing_req is None:
            if values["status"] not in ALLOWED_STATUSES:
                errors.append("Invalid status.")
            elif values["status"] not in CREATION_STATUSES:
                errors.append(
                    "New requirements must start in Draft or In Review status."
                )
        else:
            submitted_project_id = request.form.get("project_id", type=int) or None
            if (
                "project_id" in request.form
                and submitted_project_id != existing_req.project_id
            ):
                errors.append(
                    "Project cannot be changed after creation to preserve stable requirement IDs."
                )
            if values["status"] not in ALLOWED_STATUSES:
                errors.append("Invalid status.")
            elif values["status"] != existing_req.status:
                ok, reason, code = can_transition(
                    existing_req.status,
                    values["status"],
                    is_author=(existing_req.author_id == current_user.id),
                    is_admin=current_user.is_admin,
                )
                if not ok:
                    errors.append(reason)
                    if code == 403:
                        http_status = 403

        if values["category_id"] and db.session.get(Category, values["category_id"]) is None:
            errors.append("Selected category does not exist.")
        if (
            existing_req is None
            and values["project_id"]
            and db.session.get(Project, values["project_id"]) is None
        ):
            errors.append("Selected project does not exist.")

        parent_err = validate_parent(
            values["parent_id"],
            values["project_id"],
            req_id=existing_req.id if existing_req is not None else None,
        )
        if parent_err:
            errors.append(parent_err)

        return values, errors, http_status

    def render_requirement_form(requirement, submitted=None, status_code=200):
        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        active_project_id = (
            submitted.get("project_id")
            if submitted is not None
            else (requirement.project_id if requirement is not None else None)
        )
        parent_query = Requirement.query.filter(Requirement.is_deleted.is_(False))
        if requirement is not None:
            parent_query = parent_query.filter(Requirement.id != requirement.id)
        if active_project_id is not None:
            parent_query = parent_query.filter(Requirement.project_id == active_project_id)
        elif requirement is not None:
            parent_query = parent_query.filter(sa.false())
        parent_candidates = parent_query.order_by(Requirement.req_key.asc()).all()

        return (
            render_template(
                "requirement_form.html",
                requirement=requirement,
                submitted=submitted,
                categories=categories,
                projects=projects,
                parent_candidates=parent_candidates,
                statuses=CREATION_STATUSES if requirement is None else Requirement.STATUSES,
                priorities=Requirement.PRIORITIES,
            ),
            status_code,
        )

    # -- Health -------------------------------------------------------------

    @app.route("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.ico")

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
        pagination = query.paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)
        req_ids = [r.id for r in pagination.items]
        s_counts = suspect_link_counts(req_ids)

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
            suspect_counts=s_counts,
        )

    @app.route("/requirements/trash")
    @login_required
    def requirements_trash():
        query = Requirement.query.options(*REQUIREMENT_LOADS).filter(
            Requirement.is_deleted.is_(True)
        )
        if not current_user.is_admin:
            query = query.filter(Requirement.author_id == current_user.id)
        deleted_reqs = query.order_by(Requirement.deleted_at.desc(), Requirement.id.desc()).all()
        return render_template("trash.html", requirements=deleted_reqs)

    @app.route("/requirement/new", methods=["GET", "POST"])
    @login_required
    def requirement_new():
        if request.method == "POST":
            values, errors, http_status = requirement_form_values(existing_req=None)
            if errors:
                for e in errors:
                    flash(e, "danger")
                return render_requirement_form(None, submitted=values, status_code=http_status)
            req = Requirement(
                title=values["title"],
                description=values["description"],
                category_id=values["category_id"],
                project_id=values["project_id"],
                parent_id=values["parent_id"],
                sort_order=values["sort_order"],
                priority=values["priority"],
                status=values["status"],
                author_id=current_user.id,
                revision_number=1,
            )
            db.session.add(req)
            db.session.flush()
            record_revision(
                req,
                action="created",
                user_id=current_user.id,
                rationale=values["change_rationale"],
                increment=False,
            )
            db.session.commit()
            flash(f"Requirement {req.req_key} created.", "success")
            return redirect(url_for("requirement_view", id=req.id))

        prefill = None
        pre_proj = request.args.get("project_id", type=int)
        pre_parent = request.args.get("parent_id", type=int)
        if pre_proj or pre_parent:
            if pre_parent and not pre_proj:
                p_obj = db.session.get(Requirement, pre_parent)
                if p_obj and not p_obj.is_deleted:
                    pre_proj = p_obj.project_id
            prefill = {
                "title": "",
                "description": "",
                "category_id": None,
                "project_id": pre_proj,
                "parent_id": pre_parent,
                "sort_order": 0,
                "priority": "Medium",
                "status": "Draft",
                "change_rationale": "",
            }
        return render_requirement_form(None, submitted=prefill)

    @app.route("/requirement/<int:id>")
    @login_required
    def requirement_view(id):
        req = (
            Requirement.query.options(
                *REQUIREMENT_LOADS,
                joinedload(Requirement.deleted_by),
            )
            .filter_by(id=id)
            .first()
            or abort(404)
        )
        can_manage = current_user.is_admin or current_user.id == req.author_id
        transitions = (
            []
            if req.is_deleted
            else allowed_transitions(
                req.status,
                is_author=(req.author_id == current_user.id),
                is_admin=current_user.is_admin,
            )
        )
        children = (
            Requirement.query.filter(
                Requirement.parent_id == req.id,
                Requirement.is_deleted.is_(False),
            )
            .order_by(Requirement.sort_order.asc(), Requirement.req_key.asc())
            .all()
        )
        outgoing = (
            RequirementLink.query.options(
                joinedload(RequirementLink.target),
                joinedload(RequirementLink.cleared_by),
            )
            .filter(RequirementLink.source_id == req.id)
            .order_by(RequirementLink.id.asc())
            .all()
        )
        incoming = (
            RequirementLink.query.options(
                joinedload(RequirementLink.source),
                joinedload(RequirementLink.cleared_by),
            )
            .filter(RequirementLink.target_id == req.id)
            .order_by(RequirementLink.id.asc())
            .all()
        )
        link_candidates = (
            Requirement.query.filter(
                Requirement.is_deleted.is_(False),
                Requirement.id != req.id,
            )
            .order_by(Requirement.req_key.asc())
            .all()
        )
        revision_count = req.revisions.count()
        return render_template(
            "requirement.html",
            requirement=req,
            can_manage=can_manage,
            transitions=transitions,
            children=children,
            outgoing_links=outgoing,
            incoming_links=incoming,
            link_candidates=link_candidates,
            link_types=LINK_TYPES,
            revision_count=revision_count,
        )

    @app.route("/requirement/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def requirement_edit(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        if req.is_deleted:
            flash("Restore this requirement before editing it.", "warning")
            return redirect(url_for("requirement_view", id=req.id))

        if request.method == "POST":
            values, errors, http_status = requirement_form_values(existing_req=req)
            if errors:
                for e in errors:
                    flash(e, "danger")
                return render_requirement_form(req, submitted=values, status_code=http_status)

            content_changed = (
                values["title"] != req.title
                or values["description"] != (req.description or "")
            )
            substantive_changed = (
                content_changed
                or values["priority"] != req.priority
                or values["category_id"] != req.category_id
                or values["parent_id"] != req.parent_id
            )
            was_approved = req.status == "Approved"

            req.title = values["title"]
            req.description = values["description"]
            req.category_id = values["category_id"]
            req.parent_id = values["parent_id"]
            req.sort_order = values["sort_order"]
            req.priority = values["priority"]

            rationale = values["change_rationale"]
            auto_demoted = False
            if was_approved and substantive_changed:
                req.status = "Draft"
                req.approved_by_id = None
                req.approved_at = None
                auto_demoted = True
                note = "Auto-moved from Approved to Draft due to substantive edit."
                rationale = f"{rationale} ({note})" if rationale else note
            elif values["status"] != req.status:
                req.status = values["status"]
                if req.status == "Approved":
                    req.approved_by_id = current_user.id
                    req.approved_at = datetime.now(timezone.utc)
                else:
                    req.approved_by_id = None
                    req.approved_at = None

            record_revision(
                req,
                action="updated",
                user_id=current_user.id,
                rationale=rationale,
                increment=True,
            )

            flagged = 0
            if content_changed:
                flagged = flag_suspect_links(
                    req, f"Updated {req.req_key} to rev {req.revision_number}"
                )

            db.session.commit()

            if auto_demoted:
                flash(
                    "Approved requirement was modified and automatically moved back to Draft for re-review.",
                    "warning",
                )
            if flagged:
                flash(
                    f"Requirement updated ({flagged} connected trace link(s) flagged as suspect).",
                    "info",
                )
            elif not auto_demoted:
                flash("Requirement updated.", "success")
            return redirect(url_for("requirement_view", id=req.id))
        return render_requirement_form(req)

    @app.route("/requirement/<int:id>/transition", methods=["POST"])
    @login_required
    def requirement_transition(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.is_deleted:
            flash("Cannot change status of a deleted requirement.", "danger")
            return redirect(url_for("requirement_view", id=req.id))

        target_status = request.form.get("target_status", "").strip()
        rationale = request.form.get("change_rationale", "").strip()

        ok, reason, code = can_transition(
            req.status,
            target_status,
            is_author=(req.author_id == current_user.id),
            is_admin=current_user.is_admin,
        )
        if not ok:
            if code == 403:
                abort(403)
            flash(reason, "danger")
            return redirect(url_for("requirement_view", id=req.id))

        old_status = req.status
        req.status = target_status
        if target_status == "Approved":
            req.approved_by_id = current_user.id
            req.approved_at = datetime.now(timezone.utc)
        elif old_status == "Approved" or target_status == "Draft":
            req.approved_by_id = None
            req.approved_at = None

        transition_note = f"{old_status} -> {target_status}"
        full_rationale = f"{transition_note}: {rationale}" if rationale else transition_note
        record_revision(
            req,
            action="status_changed",
            user_id=current_user.id,
            rationale=full_rationale,
            increment=True,
        )
        db.session.commit()
        flash(f"Status changed from {old_status} to {target_status}.", "success")
        return redirect(url_for("requirement_view", id=req.id))

    @app.route("/requirement/<int:id>/delete", methods=["POST"])
    @login_required
    def requirement_delete(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        if req.is_deleted:
            flash("Requirement is already deleted.", "info")
            return redirect(url_for("requirements_trash"))

        rationale = request.form.get("change_rationale", "").strip()
        req.is_deleted = True
        req.deleted_at = datetime.now(timezone.utc)
        req.deleted_by_id = current_user.id
        record_revision(
            req,
            action="deleted",
            user_id=current_user.id,
            rationale=rationale or "Soft-deleted requirement.",
            increment=True,
        )
        db.session.commit()
        flash(f"Requirement {req.req_key} moved to Trash.", "info")
        return redirect(url_for("index"))

    @app.route("/requirement/<int:id>/restore", methods=["POST"])
    @login_required
    def requirement_restore(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        if not req.is_deleted:
            flash("Requirement is not deleted.", "info")
            return redirect(url_for("requirement_view", id=req.id))

        rationale = request.form.get("change_rationale", "").strip()
        req.is_deleted = False
        req.deleted_at = None
        req.deleted_by_id = None
        record_revision(
            req,
            action="restored",
            user_id=current_user.id,
            rationale=rationale or "Restored requirement from Trash.",
            increment=True,
        )
        db.session.commit()
        flash(f"Requirement {req.req_key} restored.", "success")
        return redirect(url_for("requirement_view", id=req.id))

    @app.route("/requirement/<int:id>/history")
    @login_required
    def requirement_history(id):
        req = db.session.get(Requirement, id) or abort(404)
        revisions = (
            RequirementRevision.query.options(
                joinedload(RequirementRevision.changed_by),
                joinedload(RequirementRevision.category_ref),
                joinedload(RequirementRevision.parent_ref),
            )
            .filter_by(requirement_id=req.id)
            .order_by(RequirementRevision.revision_number.desc())
            .all()
        )
        return render_template(
            "requirement_history.html",
            requirement=req,
            revisions=revisions,
        )

    @app.route("/requirement/<int:id>/diff")
    @login_required
    def requirement_diff(id):
        req = db.session.get(Requirement, id) or abort(404)
        revisions = (
            RequirementRevision.query.options(joinedload(RequirementRevision.changed_by))
            .filter_by(requirement_id=req.id)
            .order_by(RequirementRevision.revision_number.asc())
            .all()
        )
        if len(revisions) < 2:
            flash("At least two revisions are required to view a diff.", "info")
            return redirect(url_for("requirement_history", id=req.id))

        by_num = {r.revision_number: r for r in revisions}
        to_num = request.args.get("to_rev", type=int) or revisions[-1].revision_number
        from_num = request.args.get("from_rev", type=int)
        if from_num is None:
            earlier = [r.revision_number for r in revisions if r.revision_number < to_num]
            from_num = earlier[-1] if earlier else revisions[0].revision_number

        old_rev = by_num.get(from_num) or abort(404)
        new_rev = by_num.get(to_num) or abort(404)

        cat_ids = {c for c in (old_rev.category_id, new_rev.category_id) if c}
        cat_names = (
            dict(
                db.session.query(Category.id, Category.name)
                .filter(Category.id.in_(cat_ids))
                .all()
            )
            if cat_ids
            else {}
        )
        parent_ids = {p for p in (old_rev.parent_id, new_rev.parent_id) if p}
        parent_keys = (
            dict(
                db.session.query(Requirement.id, Requirement.req_key)
                .filter(Requirement.id.in_(parent_ids))
                .all()
            )
            if parent_ids
            else {}
        )
        diff = compute_revision_diff(
            old_rev,
            new_rev,
            category_names=cat_names,
            req_keys=parent_keys,
        )
        return render_template(
            "requirement_diff.html",
            requirement=req,
            revisions=list(reversed(revisions)),
            old_rev=old_rev,
            new_rev=new_rev,
            diff=diff,
        )

    # -- Traceability & Suspect Links ---------------------------------------

    @app.route("/requirement/<int:id>/links", methods=["POST"])
    @login_required
    def requirement_link_add(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        if req.is_deleted:
            flash("Cannot add links to a deleted requirement.", "danger")
            return redirect(url_for("requirement_view", id=req.id))

        target_id = request.form.get("target_id", type=int)
        link_type = request.form.get("link_type", "").strip()

        if link_type not in ALLOWED_LINK_TYPES:
            flash("Invalid link type.", "danger")
            return redirect(url_for("requirement_view", id=req.id))
        if not target_id:
            flash("Please select a target requirement.", "danger")
            return redirect(url_for("requirement_view", id=req.id))
        if target_id == req.id:
            flash("A requirement cannot link to itself.", "danger")
            return redirect(url_for("requirement_view", id=req.id))

        target = db.session.get(Requirement, target_id)
        if target is None or target.is_deleted:
            flash("Target requirement does not exist.", "danger")
            return redirect(url_for("requirement_view", id=req.id))

        existing = RequirementLink.query.filter_by(
            source_id=req.id, target_id=target.id, link_type=link_type
        ).first()
        if existing:
            flash("This trace link already exists.", "warning")
            return redirect(url_for("requirement_view", id=req.id))

        link = RequirementLink(
            source_id=req.id,
            target_id=target.id,
            link_type=link_type,
            created_by_id=current_user.id,
        )
        db.session.add(link)
        if not commit_or_flash("This trace link already exists."):
            return redirect(url_for("requirement_view", id=req.id))
        flash(
            f"Added {LINK_TYPE_LABELS[link_type]} link to {target.req_key}.",
            "success",
        )
        return redirect(url_for("requirement_view", id=req.id))

    @app.route("/link/<int:link_id>/delete", methods=["POST"])
    @login_required
    def requirement_link_delete(link_id):
        link = db.session.get(RequirementLink, link_id) or abort(404)
        source = db.session.get(Requirement, link.source_id)
        target = db.session.get(Requirement, link.target_id)
        is_owner = (
            (source and source.author_id == current_user.id)
            or (target and target.author_id == current_user.id)
        )
        if not current_user.is_admin and not is_owner:
            abort(403)
        next_url = safe_next_url(
            request.form.get("next"),
            url_for("requirement_view", id=link.source_id),
        )
        db.session.delete(link)
        db.session.commit()
        flash("Trace link removed.", "info")
        return redirect(next_url)

    @app.route("/link/<int:link_id>/clear-suspect", methods=["POST"])
    @login_required
    def requirement_link_clear_suspect(link_id):
        link = db.session.get(RequirementLink, link_id) or abort(404)
        source = db.session.get(Requirement, link.source_id)
        target = db.session.get(Requirement, link.target_id)
        is_owner = (
            (source and source.author_id == current_user.id)
            or (target and target.author_id == current_user.id)
        )
        if not current_user.is_admin and not is_owner:
            abort(403)

        link.is_suspect = False
        link.cleared_by_id = current_user.id
        link.cleared_at = datetime.now(timezone.utc)
        db.session.commit()
        flash("Suspect link marked as reviewed.", "success")
        next_url = safe_next_url(
            request.form.get("next"),
            url_for("requirement_view", id=link.source_id),
        )
        return redirect(next_url)

    @app.route("/links/suspect")
    @login_required
    def suspect_links():
        src_alias = sa.orm.aliased(Requirement)
        tgt_alias = sa.orm.aliased(Requirement)
        links = (
            RequirementLink.query.options(
                joinedload(RequirementLink.source),
                joinedload(RequirementLink.target),
            )
            .join(src_alias, RequirementLink.source_id == src_alias.id)
            .join(tgt_alias, RequirementLink.target_id == tgt_alias.id)
            .filter(
                RequirementLink.is_suspect.is_(True),
                src_alias.is_deleted.is_(False),
                tgt_alias.is_deleted.is_(False),
            )
            .order_by(RequirementLink.suspect_at.desc(), RequirementLink.id.desc())
            .all()
        )
        return render_template("suspect_links.html", links=links)

    # -- Export -------------------------------------------------------------

    @app.route("/export")
    @login_required
    def export_csv():
        query, _filters = requirement_filters_query()
        requirements = query.all()
        s_counts = suspect_link_counts([r.id for r in requirements])

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Req Key",
                "ID",
                "Title",
                "Description",
                "Project",
                "Category",
                "Priority",
                "Status",
                "Author",
                "Parent Req Key",
                "Revision",
                "Approved By",
                "Suspect Links",
                "Created",
                "Updated",
            ]
        )
        for req in requirements:
            row = [
                req.req_key,
                req.id,
                req.title,
                req.description or "",
                req.project_ref.name if req.project_ref else "",
                req.category_ref.name if req.category_ref else "",
                req.priority,
                req.status,
                req.author.username,
                req.parent.req_key if req.parent else "",
                req.revision_number,
                req.approved_by.username if req.approved_by else "",
                s_counts.get(req.id, 0),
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
            .filter(Requirement.is_deleted.is_(False))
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
            .filter(Requirement.is_deleted.is_(False))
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
            .filter(Requirement.is_deleted.is_(False))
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
            raw_key = request.form.get("key", "").strip()
            err = project_name_error(name)
            if not err and Project.query.filter_by(name=name).first():
                err = "Project name already exists."
            starter_template = request.form.get("starter_template", "").strip()
            if not err and starter_template:
                try:
                    transfer.load_template(starter_template)
                except transfer.TransferError:
                    err = "Selected starter template does not exist."

            if not err:
                if raw_key:
                    key = normalize_project_key(raw_key)
                    err = validate_project_key(key)
                    if not err and Project.query.filter_by(key=key).first():
                        err = "Project key already exists."
                else:
                    existing_keys = {
                        row[0] for row in db.session.query(Project.key).all() if row[0]
                    }
                    key = derive_project_key(name, existing_keys)

            if err:
                flash(err, "danger")
                return redirect(url_for("project_new"))
            proj = Project(
                name=name,
                key=key,
                next_req_seq=1,
                description=request.form.get("description", "").strip(),
            )
            db.session.add(proj)
            if not commit_or_flash("Project name already exists (or duplicate project key)."):
                return redirect(url_for("project_new"))
            flash(f"Project created ({proj.key}).", "success")
            if starter_template:
                flash("Review the starter template and choose which requirements to import.", "info")
                return redirect(
                    url_for("project_import_template", id=proj.id, template_id=starter_template)
                )
            return redirect(url_for("project_view", id=proj.id))
        return render_template(
            "project_form.html",
            project=None,
            key_locked=False,
            starter_templates=transfer.list_templates(),
        )

    @app.route("/project/<int:id>")
    @login_required
    def project_view(id):
        proj = db.session.get(Project, id) or abort(404)
        page = request.args.get("page", 1, type=int)
        pagination = (
            proj.requirements.options(*REQUIREMENT_LOADS)
            .filter(Requirement.is_deleted.is_(False))
            .order_by(Requirement.req_key.asc())
            .paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)
        )
        s_counts = suspect_link_counts([r.id for r in pagination.items])
        return render_template(
            "project.html",
            project=proj,
            requirements=pagination.items,
            pagination=pagination,
            suspect_counts=s_counts,
        )

    @app.route("/project/<int:id>/tree")
    @login_required
    def project_tree(id):
        proj = db.session.get(Project, id) or abort(404)
        reqs = (
            proj.requirements.options(*REQUIREMENT_LOADS)
            .filter(Requirement.is_deleted.is_(False))
            .all()
        )
        tree_nodes = build_requirement_tree(reqs)
        s_counts = suspect_link_counts([r.id for r in reqs])
        return render_template(
            "project_tree.html",
            project=proj,
            tree_nodes=tree_nodes,
            suspect_counts=s_counts,
        )

    @app.route("/project/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def project_edit(id):
        if not current_user.is_admin:
            abort(403)
        proj = db.session.get(Project, id) or abort(404)
        has_reqs = proj.requirements.count() > 0
        if request.method == "POST":
            new_name = request.form.get("name", "").strip()
            raw_key = request.form.get("key", "").strip()
            err = project_name_error(new_name)
            if not err:
                existing = Project.query.filter_by(name=new_name).first()
                if existing and existing.id != proj.id:
                    err = "Project name already exists."

            new_key = proj.key
            if not err and raw_key:
                normalized = normalize_project_key(raw_key)
                if normalized != proj.key:
                    if has_reqs:
                        err = "Project key cannot be changed once requirements exist."
                    else:
                        err = validate_project_key(normalized)
                        if not err:
                            dup_key = Project.query.filter_by(key=normalized).first()
                            if dup_key and dup_key.id != proj.id:
                                err = "Project key already exists."
                        if not err:
                            new_key = normalized

            if err:
                flash(err, "danger")
                return redirect(url_for("project_edit", id=proj.id))
            proj.name = new_name
            proj.key = new_key
            proj.description = request.form.get("description", "").strip()
            if not commit_or_flash("Project name already exists (or duplicate project key)."):
                return redirect(url_for("project_edit", id=proj.id))
            flash("Project updated.", "success")
            return redirect(url_for("project_view", id=proj.id))
        return render_template("project_form.html", project=proj, key_locked=has_reqs)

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

    # -- API tokens ---------------------------------------------------------

    def render_tokens_page(new_token=None, new_token_name=None):
        tokens = (
            ApiToken.query.filter_by(user_id=current_user.id)
            .order_by(ApiToken.created_at.desc(), ApiToken.id.desc())
            .all()
        )
        return render_template(
            "tokens.html",
            tokens=tokens,
            new_token=new_token,
            new_token_name=new_token_name,
        )

    @app.route("/tokens")
    @login_required
    def tokens_page():
        return render_tokens_page()

    @app.route("/tokens/create", methods=["POST"])
    @login_required
    def tokens_create():
        name = request.form.get("name", "").strip()
        scope = request.form.get("scope", "read").strip().lower()
        if not name:
            flash("Token name is required.", "danger")
            return redirect(url_for("tokens_page"))
        if len(name) > apitokens.MAX_NAME:
            flash(
                f"Token name must be {apitokens.MAX_NAME} characters or fewer.",
                "danger",
            )
            return redirect(url_for("tokens_page"))
        if scope not in apitokens.SCOPES:
            flash("Token scope must be read or full.", "danger")
            return redirect(url_for("tokens_page"))
        raw, _row = apitokens.create_token(db, ApiToken, current_user.id, name, scope)
        app.logger.info("API token created for user %s (scope %s)", current_user.id, scope)
        # Shown once; rendered directly (not via redirect) so the raw token
        # never enters a URL, the session, or a log.
        response = app.make_response(
            render_tokens_page(new_token=raw, new_token_name=name)
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/tokens/<int:token_id>/revoke", methods=["POST"])
    @login_required
    def tokens_revoke(token_id):
        row = ApiToken.query.filter_by(id=token_id, user_id=current_user.id).first()
        if row is None:
            abort(404)
        if row.revoked_at is None:
            row.revoked_at = apitokens.utc_now_naive()
            db.session.commit()
            app.logger.info("API token revoked for user %s", current_user.id)
            flash(f'Token "{row.name}" revoked.', "success")
        else:
            flash(f'Token "{row.name}" was already revoked.', "info")
        return redirect(url_for("tokens_page"))

    # -- Starter templates, CSV import/export, duplicate project (v1.4.0) ------

    def _transfer_error_flash(err):
        flash(err.message, "danger")
        for detail in err.details[:20]:
            flash(detail, "warning")

    def _read_csv_upload():
        """Return CSV text from the uploaded 'csv_file' or the hidden 'csv_text' field."""
        upload = request.files.get("csv_file")
        if upload is not None and upload.filename:
            raw = upload.read(transfer.MAX_CSV_BYTES + 1)
            return transfer.decode_csv_bytes(raw), upload.filename
        hidden = request.form.get("csv_text")
        if hidden:
            if len(hidden.encode("utf-8")) > transfer.MAX_CSV_BYTES:
                raise transfer.TransferError("The CSV data is too large (limit 2 MiB).", 413)
            return hidden, request.form.get("source_name") or "uploaded CSV"
        raise transfer.TransferError("Choose a CSV file to upload.")

    def _column_map_from_form(headers):
        if not any(k.startswith("map__") for k in request.form):
            return None
        column_map = {}
        for i, header in enumerate(headers):
            key = f"map__{i}"
            if key in request.form:
                column_map[header] = request.form.get(key, "")
        return column_map

    def _render_import_preview(proj, csv_text, source_kind, source_name, template_id=None, column_map=None, status=200):
        headers = transfer.parse_csv_text(csv_text)[0]
        if column_map is None and source_kind == "csv":
            column_map = _column_map_from_form(headers)
        preview = transfer.build_preview(csv_text, column_map)
        template_meta = None
        if template_id:
            template_meta = transfer.load_template(template_id)[0]
        return (
            render_template(
                "import_preview.html",
                project=proj,
                preview=preview,
                csv_text=csv_text,
                source_kind=source_kind,
                source_name=source_name,
                template_id=template_id,
                template_meta=template_meta,
                import_fields=transfer.IMPORT_FIELDS,
                headers=[h for h in headers if h],
            ),
            status,
        )

    @app.route("/project/<int:id>/import")
    @login_required
    def project_import(id):
        proj = db.session.get(Project, id) or abort(404)
        return render_template(
            "project_import.html", project=proj, templates=transfer.list_templates()
        )

    @app.route("/project/<int:id>/import/template/<template_id>")
    @login_required
    def project_import_template(id, template_id):
        proj = db.session.get(Project, id) or abort(404)
        try:
            meta, text = transfer.load_template(template_id)
            return _render_import_preview(proj, text, "template", meta["name"], template_id=meta["id"])
        except transfer.TransferError as err:
            if err.status == 404:
                abort(404)
            _transfer_error_flash(err)
            return redirect(url_for("project_import", id=proj.id))

    @app.route("/project/<int:id>/import/csv/preview", methods=["POST"])
    @login_required
    def project_import_csv_preview(id):
        proj = db.session.get(Project, id) or abort(404)
        try:
            text, name = _read_csv_upload()
            return _render_import_preview(proj, text, "csv", name)
        except transfer.TransferError as err:
            _transfer_error_flash(err)
            return redirect(url_for("project_import", id=proj.id))

    @app.route("/project/<int:id>/import/commit", methods=["POST"])
    @login_required
    def project_import_commit(id):
        proj = db.session.get(Project, id) or abort(404)
        source_kind = request.form.get("source_kind", "csv")
        template_id = request.form.get("template_id") or None
        text = None
        column_map = None
        try:
            if source_kind == "template":
                meta, text = transfer.load_template(template_id)
                source_name = f"starter template {meta['name']}"
                column_map = None
            else:
                text, name = _read_csv_upload()
                source_name = f"CSV file {name}"
                headers = transfer.parse_csv_text(text)[0]
                column_map = _column_map_from_form(headers)
            preview = transfer.build_preview(text, column_map)
            if request.form.get("action") == "remap":
                return _render_import_preview(
                    proj, text, source_kind, request.form.get("source_name") or source_name,
                    template_id=template_id, column_map=column_map,
                )
            if preview["errors"]:
                for e in preview["errors"]:
                    flash(e, "danger")
                return _render_import_preview(
                    proj, text, source_kind, request.form.get("source_name") or source_name,
                    template_id=template_id, column_map=column_map, status=422,
                )
            refs = None if request.form.get("selection") == "all" else request.form.getlist("refs")
            result = transfer.import_rows(proj, preview, refs, current_user.id, source_name)
            db.session.commit()
        except transfer.TransferError as err:
            db.session.rollback()
            if err.status == 404:
                abort(404)
            _transfer_error_flash(err)
            if err.status == 422 and source_kind in ("csv", "template"):
                try:
                    return _render_import_preview(
                        proj, text, source_kind, request.form.get("source_name") or source_name,
                        template_id=template_id,
                        column_map=column_map if source_kind == "csv" else None,
                        status=422,
                    )
                except (transfer.TransferError, UnboundLocalError):
                    pass
            return redirect(url_for("project_import", id=proj.id))
        except IntegrityError:
            db.session.rollback()
            flash("The import could not be saved because of a conflict. Nothing was imported.", "danger")
            return redirect(url_for("project_import", id=proj.id))
        flash(
            f"Imported {result['imported']} requirement(s) into {proj.key} as Draft.",
            "success",
        )
        if result["categories_created"]:
            flash("Created categories: " + ", ".join(result["categories_created"]) + ".", "info")
        for note in result["notes"][:10]:
            flash(note, "info")
        return redirect(url_for("project_view", id=proj.id))

    @app.route("/project/<int:id>/export/template.csv")
    @login_required
    def project_export_template(id):
        proj = db.session.get(Project, id) or abort(404)
        return Response(
            transfer.export_template_csv(proj),
            mimetype="text/csv",
            headers={
                "Content-Disposition": f"attachment; filename={transfer.template_export_filename(proj)}"
            },
        )

    @app.route("/project/<int:id>/duplicate", methods=["GET", "POST"])
    @login_required
    def project_duplicate(id):
        proj = db.session.get(Project, id) or abort(404)
        form = {
            "name": f"{proj.name} (Copy)"[:120],
            "key": "",
            "description": proj.description or "",
        }
        if request.method == "POST":
            form = {
                "name": request.form.get("name", ""),
                "key": request.form.get("key", ""),
                "description": request.form.get("description", ""),
            }
            try:
                new_project, summary = transfer.duplicate_project(
                    proj, form["name"], form["key"], form["description"], current_user.id
                )
                db.session.commit()
            except transfer.TransferError as err:
                db.session.rollback()
                _transfer_error_flash(err)
                return render_template("project_duplicate.html", project=proj, form=form), err.status
            except IntegrityError:
                db.session.rollback()
                flash("Project name already exists (or duplicate project key). Nothing was duplicated.", "danger")
                return render_template("project_duplicate.html", project=proj, form=form), 409
            except Exception:
                db.session.rollback()
                raise
            flash(
                f"Project {proj.key} duplicated as {new_project.key}: "
                f"{summary['requirements_cloned']} requirement(s) and {summary['links_cloned']} trace link(s) copied.",
                "success",
            )
            return redirect(url_for("project_view", id=new_project.id))
        return render_template("project_duplicate.html", project=proj, form=form)

    return {"validate_parent": validate_parent}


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
