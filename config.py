import logging
import os
import secrets
import stat
import threading
from datetime import timedelta

from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv()

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY_FILE = os.path.join(BASE_DIR, ".secret_key")

_secret_key_lock = threading.Lock()


VERSION_FILE = os.path.join(BASE_DIR, "VERSION")
UNKNOWN_VERSION = "unknown"


def load_app_version(path=VERSION_FILE):
    """Return the application version from the VERSION file (single source of truth).

    Falls back to "unknown" if the file is missing, unreadable, or empty, so a
    packaging mistake never prevents the application from starting.
    """
    try:
        with open(path, encoding="utf-8") as f:
            version = f.read().strip()
    except (OSError, UnicodeDecodeError):
        return UNKNOWN_VERSION
    return version or UNKNOWN_VERSION


APP_VERSION = load_app_version()


def env_bool(name, default=False):
    """Parse a boolean environment variable (1/true/yes/on)."""
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _read_secret_key_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        return None
    if not key:
        return None
    # Tighten permissions on files created by older versions (which used the umask).
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o077:
            os.chmod(path, 0o600)
            logger.warning("Restricted permissions on %s to 0600.", path)
    except OSError:
        pass
    return key


def _get_secret_key():
    """Return SECRET_KEY from the environment, or a persisted random key file.

    The fallback file is created atomically with mode 0600, so several workers
    starting at the same time all end up using the same key.
    """
    key = os.environ.get("SECRET_KEY")
    if key:
        return key

    path = SECRET_KEY_FILE
    with _secret_key_lock:
        existing = _read_secret_key_file(path)
        if existing:
            return existing

        new_key = secrets.token_hex(32)
        # Write to a private temp file first, then hard-link it into place.
        # os.link() fails if the target already exists, so the key is never
        # observed half-written and only one creator wins.
        tmp_path = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new_key)
            try:
                os.link(tmp_path, path)
                created = True
            except FileExistsError:
                created = False
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if created:
            logger.warning(
                "SECRET_KEY is not set; generated a random key in %s (mode 0600). "
                "Set SECRET_KEY in the environment for production deployments.",
                path,
            )
            return new_key

        existing = _read_secret_key_file(path)
        if existing:
            return existing
        raise RuntimeError(
            f"{path} exists but is empty; remove it or set SECRET_KEY."
        )


def build_database_uri():
    """Build the SQLAlchemy URI from DATABASE_URL, or from DB_* variables.

    DATABASE_URL takes precedence. DB_* values are assembled with
    sqlalchemy.engine.URL.create so special characters in passwords are
    escaped correctly. Returns None when nothing is configured.
    """
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        return database_url

    user = os.environ.get("DB_USER")
    if not user:
        return None
    port = os.environ.get("DB_PORT", "").strip()
    return URL.create(
        drivername=os.environ.get("DB_DRIVER", "mysql+pymysql"),
        username=user,
        password=os.environ.get("DB_PASSWORD") or None,
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(port) if port else None,
        database=os.environ.get("DB_NAME", "requirements"),
    ).render_as_string(hide_password=False)


class Config:
    APP_VERSION = APP_VERSION
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False
    PERMANENT_SESSION_LIFETIME = timedelta(hours=12)
    USE_PROXY_FIX = False
    RATELIMIT_ENABLED = True
    LOGIN_RATE_LIMIT_ATTEMPTS = 10
    LOGIN_RATE_LIMIT_WINDOW = 300  # seconds
    AUTO_CREATE_DB = True
    WTF_CSRF_TIME_LIMIT = None  # tokens valid for the life of the session
    # Upload limit (CSV import and JSON bodies); larger requests get HTTP 413.
    MAX_CONTENT_LENGTH = 3 * 1024 * 1024
    MIN_PASSWORD_LENGTH = 8

    @staticmethod
    def init_app(app):
        pass


class DevelopmentConfig(Config):
    DEBUG = True
    SESSION_COOKIE_SECURE = False

    @staticmethod
    def init_app(app):
        app.config["SECRET_KEY"] = app.config.get("SECRET_KEY") or _get_secret_key()
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            app.config.get("SQLALCHEMY_DATABASE_URI") or build_database_uri()
        )


class TestingConfig(Config):
    TESTING = True
    DEBUG = False
    SECRET_KEY = "testing-secret-key"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    WTF_CSRF_ENABLED = False
    SESSION_COOKIE_SECURE = False
    RATELIMIT_ENABLED = False
    AUTO_CREATE_DB = False
    USE_PROXY_FIX = False


class ProductionConfig(Config):
    DEBUG = False

    @staticmethod
    def init_app(app):
        app.config["DEBUG"] = False
        app.config["SECRET_KEY"] = app.config.get("SECRET_KEY") or _get_secret_key()
        if not os.environ.get("SECRET_KEY"):
            app.logger.warning(
                "SECRET_KEY environment variable is not set; using the .secret_key "
                "fallback file. Setting SECRET_KEY explicitly is recommended."
            )
        uri = app.config.get("SQLALCHEMY_DATABASE_URI") or build_database_uri()
        if not uri:
            raise RuntimeError(
                "Database is not configured: set DATABASE_URL or DB_USER/DB_PASSWORD/"
                "DB_HOST/DB_PORT/DB_NAME."
            )
        app.config["SQLALCHEMY_DATABASE_URI"] = uri
        app.config["SESSION_COOKIE_SECURE"] = env_bool("SESSION_COOKIE_SECURE", True)
        app.config["USE_PROXY_FIX"] = env_bool("USE_PROXY_FIX", True)
        app.config["AUTO_CREATE_DB"] = env_bool("AUTO_CREATE_DB", True)


config = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
    # Production-safe default: DEBUG stays off unless FLASK_CONFIG=development.
    "default": ProductionConfig,
}

DEFAULT_CONFIG_NAME = "production"
