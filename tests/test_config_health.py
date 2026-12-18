import os
import stat
from datetime import timedelta

import pytest
from helpers import drop, make_app

import config as config_module
from app import create_app

ENV_VARS = [
    "FLASK_CONFIG",
    "SECRET_KEY",
    "DATABASE_URL",
    "DB_USER",
    "DB_PASSWORD",
    "DB_HOST",
    "DB_PORT",
    "DB_NAME",
    "DB_DRIVER",
    "AUTO_CREATE_DB",
    "USE_PROXY_FIX",
    "SESSION_COOKIE_SECURE",
]


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Never touch the real .secret_key next to the source.
    monkeypatch.setattr(config_module, "SECRET_KEY_FILE", str(tmp_path / ".secret_key"))
    return monkeypatch


class TestProductionConfig:
    def test_boots_with_database_url(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        app = create_app("production")
        assert app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite://"
        assert app.config["DEBUG"] is False
        drop(app)

    def test_boots_with_db_parts_and_special_password(self, clean_env):
        # No MariaDB server is needed here: only check that the app boots and
        # builds the URI correctly from the DB_* variables.
        import app as app_module

        clean_env.setattr(app_module.db, "create_all", lambda *a, **k: None)
        clean_env.setattr(app_module, "seed_categories", lambda: None)
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DB_USER", "app_user")
        clean_env.setenv("DB_PASSWORD", "p@ss:w/rd?#%x")
        clean_env.setenv("DB_HOST", "db.example.com")
        clean_env.setenv("DB_PORT", "3307")
        clean_env.setenv("DB_NAME", "requirements")
        clean_env.setenv("AUTO_CREATE_DB", "false")
        app = create_app("production")
        from sqlalchemy.engine import make_url

        url = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
        assert url.drivername == "mysql+pymysql"
        assert url.username == "app_user"
        assert url.password == "p@ss:w/rd?#%x"
        assert url.host == "db.example.com"
        assert url.port == 3307
        assert url.database == "requirements"
        assert app.config["AUTO_CREATE_DB"] is False
        pass  # nothing was created; dropping would need a live MariaDB

    def test_database_url_takes_precedence(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        clean_env.setenv("DB_USER", "someone")
        app = create_app("production")
        assert app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite://"
        drop(app)

    def test_missing_database_config_raises(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        with pytest.raises(RuntimeError, match="Database is not configured"):
            create_app("production")

    def test_default_config_is_production_safe(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        app = create_app()  # FLASK_CONFIG unset
        assert app.config["DEBUG"] is False
        assert app.config["SESSION_COOKIE_SECURE"] is True
        drop(app)

    def test_unknown_config_name_raises(self, clean_env):
        with pytest.raises(RuntimeError, match="Unknown FLASK_CONFIG"):
            create_app("staging")

    def test_production_cookie_and_proxy_settings(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        app = create_app("production")
        assert app.config["SESSION_COOKIE_SECURE"] is True
        assert app.config["SESSION_COOKIE_HTTPONLY"] is True
        assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
        assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(hours=12)
        assert app.config["USE_PROXY_FIX"] is True
        from werkzeug.middleware.proxy_fix import ProxyFix

        assert isinstance(app.wsgi_app, ProxyFix)
        drop(app)

    def test_cookie_secure_and_proxyfix_overrides(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        clean_env.setenv("SESSION_COOKIE_SECURE", "false")
        clean_env.setenv("USE_PROXY_FIX", "false")
        app = create_app("production")
        assert app.config["SESSION_COOKIE_SECURE"] is False
        from werkzeug.middleware.proxy_fix import ProxyFix

        assert not isinstance(app.wsgi_app, ProxyFix)
        drop(app)

    def test_proxyfix_honors_forwarded_proto(self, clean_env):
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        clean_env.setenv("DATABASE_URL", "sqlite://")
        app = create_app("production")
        client = app.test_client()
        resp = client.get("/health", headers={"X-Forwarded-Proto": "https"})
        cookie = resp.headers.get("Set-Cookie", "")
        # Health does not set a session, so check via a login page request instead.
        resp = client.get("/login", headers={"X-Forwarded-Proto": "https"})
        assert resp.status_code == 200
        assert "Strict-Transport-Security" in resp.headers
        resp_http = client.get("/login")
        assert "Strict-Transport-Security" not in resp_http.headers
        drop(app)

    def test_development_cookie_not_secure(self, clean_env):
        clean_env.setenv("DATABASE_URL", "sqlite://")
        clean_env.setenv("SECRET_KEY", "unit-test-secret")
        app = create_app("development")
        assert app.config["DEBUG"] is True
        assert app.config["SESSION_COOKIE_SECURE"] is False
        drop(app)


class TestSecretKeyFile:
    def test_generated_secret_key_file_mode_0600(self, clean_env):
        path = config_module.SECRET_KEY_FILE
        old_umask = os.umask(0o022)
        try:
            key = config_module._get_secret_key()
        finally:
            os.umask(old_umask)
        assert key
        assert os.path.exists(path)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        # Stable across calls (no regeneration).
        assert config_module._get_secret_key() == key
        leftovers = [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")]
        assert leftovers == []

    def test_existing_open_file_is_tightened(self, clean_env):
        path = config_module.SECRET_KEY_FILE
        with open(path, "w") as f:
            f.write("existing-key")
        os.chmod(path, 0o644)
        assert config_module._get_secret_key() == "existing-key"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_concurrent_creators_share_one_key(self, clean_env):
        import threading

        results = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            results.append(config_module._get_secret_key())

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(set(results)) == 1
        with open(config_module.SECRET_KEY_FILE) as f:
            assert f.read().strip() == results[0]

    def test_env_secret_key_wins(self, clean_env):
        clean_env.setenv("SECRET_KEY", "from-env")
        assert config_module._get_secret_key() == "from-env"
        assert not os.path.exists(config_module.SECRET_KEY_FILE)

    def test_production_uses_fallback_file(self, clean_env):
        clean_env.setenv("DATABASE_URL", "sqlite://")
        app = create_app("production")
        assert app.config["SECRET_KEY"]
        assert stat.S_IMODE(os.stat(config_module.SECRET_KEY_FILE).st_mode) == 0o600
        drop(app)


class TestEnsureDatabase:
    def test_invalid_db_name_rejected(self, clean_env, monkeypatch):
        import app as app_module

        called = []
        monkeypatch.setattr(app_module.pymysql, "connect", lambda **kw: called.append(kw))
        app = make_app()
        app.config["AUTO_CREATE_DB"] = True
        app.config["SQLALCHEMY_DATABASE_URI"] = "mysql+pymysql://u:p@localhost/bad`; DROP--"
        with pytest.raises(RuntimeError, match="Invalid database name"):
            app_module.ensure_database_exists(app)
        assert called == []
        drop(app)

    def test_skipped_for_sqlite_and_when_disabled(self, monkeypatch):
        import app as app_module

        called = []
        monkeypatch.setattr(app_module.pymysql, "connect", lambda **kw: called.append(kw))
        app = make_app()
        app.config["AUTO_CREATE_DB"] = True
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:////tmp/example.db"
        app_module.ensure_database_exists(app)
        app.config["SQLALCHEMY_DATABASE_URI"] = "mysql+pymysql://u:p@localhost/requirements"
        app.config["AUTO_CREATE_DB"] = False
        app_module.ensure_database_exists(app)
        assert called == []
        drop(app)

    def test_creates_valid_database_from_url(self, monkeypatch):
        import app as app_module

        executed = []
        connect_kwargs = {}

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                executed.append(sql)

        class Conn:
            def cursor(self):
                return Cursor()

            def close(self):
                pass

        def fake_connect(**kw):
            connect_kwargs.update(kw)
            return Conn()

        monkeypatch.setattr(app_module.pymysql, "connect", fake_connect)
        app = make_app()
        app.config["AUTO_CREATE_DB"] = True
        app.config["SQLALCHEMY_DATABASE_URI"] = (
            "mysql+pymysql://u:p%40ss@db.example.com:3307/req_db"
        )
        app_module.ensure_database_exists(app)
        assert executed == ["CREATE DATABASE IF NOT EXISTS `req_db`"]
        assert connect_kwargs["host"] == "db.example.com"
        assert connect_kwargs["port"] == 3307
        assert connect_kwargs["password"] == "p@ss"
        drop(app)


class TestHealth:
    def test_health_ok_without_login(self):
        app = make_app()
        resp = app.test_client().get("/health")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["database"] == "ok"
        drop(app)

    def test_health_db_down_returns_503(self, monkeypatch):
        from helpers import db

        app = make_app()

        def boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(db.session, "execute", boom)
        resp = app.test_client().get("/health")
        assert resp.status_code == 503
        assert resp.get_json()["status"] == "error"
        drop(app)


class TestSecurityHeaders:
    @pytest.mark.parametrize("path", ["/login", "/health", "/static/css/app.css"])
    def test_headers_present(self, path):
        app = make_app()
        resp = app.test_client().get(path)
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert resp.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        csp = resp.headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self' https://cdn.jsdelivr.net" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp.split("style-src")[0]
        script_src = [p for p in csp.split(";") if p.strip().startswith("script-src")][0]
        assert "unsafe-inline" not in script_src
        drop(app)

    def test_headers_on_error_pages(self):
        app = make_app()
        resp = app.test_client().get("/no-such-page")
        assert resp.status_code == 404
        assert resp.headers["X-Frame-Options"] == "DENY"
        drop(app)

    def test_session_cookie_flags(self):
        from helpers import USER_PASSWORD, login, seed_users

        app = make_app()
        seed_users(app)
        resp = login(app.test_client(), "alice", USER_PASSWORD)
        cookies = resp.headers.getlist("Set-Cookie")
        session_cookie = [c for c in cookies if c.startswith("session=")][0]
        assert "HttpOnly" in session_cookie
        assert "SameSite=Lax" in session_cookie
        assert "Expires=" in session_cookie  # permanent session with lifetime
        drop(app)


class TestDevServerBinding:
    def test_no_hardcoded_lan_bind_or_debug(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        source = open(os.path.join(root, "app.py"), encoding="utf-8").read()
        main_block = source[source.index('if __name__ == "__main__":'):]
        assert "127.0.0.1" in main_block
        assert "debug=True" not in main_block
        assert ("192." + "168.") not in source
