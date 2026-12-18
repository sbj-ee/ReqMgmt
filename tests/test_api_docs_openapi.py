"""Tests for the OpenAPI 3.1.0 document, /api/docs, and migration 0003 (v1.3.0)."""

import json
import os
import re
import sqlite3

from helpers import ADMIN_PASSWORD, db, drop, login, make_app, seed_users
from sqlalchemy import inspect

from test_migrations_queries import run_flask_db, sqlite_tables

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}


def file_version():
    with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def normalize(rule):
    return re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule)


class Base:
    def setup_method(self):
        self.app = make_app()
        seed_users(self.app)
        self.client = self.app.test_client()

    def teardown_method(self):
        drop(self.app)


class TestOpenApi(Base):
    def spec(self):
        resp = self.client.get("/api/openapi.json")
        assert resp.status_code == 200
        assert resp.mimetype == "application/json"
        return resp.get_json()

    def test_spec_file_is_valid_openapi_310(self):
        from openapi_spec_validator import OpenAPIV31SpecValidator

        with open(os.path.join(ROOT, "openapi.json"), encoding="utf-8") as f:
            spec = json.load(f)
        assert spec["openapi"] == "3.1.0"
        OpenAPIV31SpecValidator(spec).validate()

    def test_served_spec_is_valid_and_version_is_dynamic(self, monkeypatch):
        from openapi_spec_validator import OpenAPIV31SpecValidator

        spec = self.spec()
        assert spec["openapi"] == "3.1.0"
        OpenAPIV31SpecValidator(spec).validate()
        assert spec["info"]["version"] == file_version() == "1.3.0"
        scheme = spec["components"]["securitySchemes"]["bearerAuth"]
        assert scheme["type"] == "http" and scheme["scheme"] == "bearer"
        assert {"bearerAuth": []} in spec["security"]

        self.app.config["APP_VERSION"] = "9.9.9-test"
        assert self.spec()["info"]["version"] == "9.9.9-test"

    def test_version_not_hardcoded_in_spec_file(self):
        with open(os.path.join(ROOT, "openapi.json"), encoding="utf-8") as f:
            assert json.load(f)["info"]["version"] != file_version()

    def test_every_api_route_is_documented(self):
        spec = self.spec()
        documented = {
            (method, path)
            for path, item in spec["paths"].items()
            for method in item
            if method in HTTP_METHODS
        }
        actual = set()
        for rule in self.app.url_map.iter_rules():
            if rule.rule.startswith("/api/") or rule.rule == "/health":
                for method in rule.methods - {"HEAD", "OPTIONS"}:
                    actual.add((method.lower(), normalize(rule.rule)))
        missing = actual - documented - {("get", "/api/v1/")}  # alias of GET /api/v1
        assert not missing, sorted(missing)
        assert not documented - actual, sorted(documented - actual)

    def test_operations_declare_errors_and_ids_resolve(self):
        spec = self.spec()
        schemas = spec["components"]["schemas"]
        for path, item in spec["paths"].items():
            for method, operation in item.items():
                if method not in HTTP_METHODS:
                    continue
                assert operation.get("summary"), (method, path)
                assert operation.get("responses"), (method, path)
                if path.startswith("/api/v1") and path != "/api/v1/health":
                    assert "401" in operation["responses"], (method, path)

        def walk(node):
            if isinstance(node, dict):
                if "$ref" in node:
                    assert node["$ref"].startswith("#/components/schemas/")
                    assert node["$ref"].split("/")[-1] in schemas, node["$ref"]
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(spec)


class TestApiDocs(Base):
    def test_docs_render_self_contained_with_strict_csp(self):
        resp = self.client.get("/api/docs")
        assert resp.status_code == 200
        assert resp.mimetype == "text/html"
        html = resp.get_data(as_text=True)
        csp = resp.headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "style-src 'self'" in csp
        assert "unsafe-inline" not in csp and "cdn" not in csp and "http" not in csp
        assert "cdn." not in html and "https://" not in html and "http://" not in html
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)
        assert "<style" not in html and "style=" not in html
        assert 'src="/static/js/api_docs.js"' in html
        assert 'href="/static/css/api_docs.css"' in html
        assert 'data-spec-url="/api/openapi.json"' in html
        assert 'id="token"' in html and "Try it" in html

    def test_docs_assets_served_locally(self):
        for path in ("/static/js/api_docs.js", "/static/css/api_docs.css", "/static/js/tokens.js"):
            resp = self.client.get(path)
            assert resp.status_code == 200, path
        js = self.client.get("/static/js/api_docs.js").get_data(as_text=True)
        assert "innerHTML" not in js
        assert "X-CSRFToken" in js and "Authorization" in js

    def test_docs_include_csrf_meta_only_when_signed_in(self):
        html = self.client.get("/api/docs").get_data(as_text=True)
        assert re.search(r'name="csrf-token" content=""', html)
        login(self.client, "admin", ADMIN_PASSWORD)
        html = self.client.get("/api/docs").get_data(as_text=True)
        assert re.search(r'name="csrf-token" content="[^"]+"', html)
        assert 'data-signed-in="yes"' in html

    def test_other_pages_keep_existing_csp(self):
        csp = self.client.get("/login").headers["Content-Security-Policy"]
        assert "cdn.jsdelivr.net" in csp


def conn_index_info(db_path, name):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"PRAGMA index_info('{name}')").fetchall()
    finally:
        conn.close()


class TestMigration0003:
    def columns(self, db_path, table):
        conn = sqlite3.connect(db_path)
        try:
            return {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
        finally:
            conn.close()

    def test_upgrade_from_0002_creates_api_tokens(self, tmp_path):
        db_path = tmp_path / "m.db"
        assert run_flask_db(["upgrade", "0002_rm_core_v120"], db_path).returncode == 0
        assert "api_tokens" not in sqlite_tables(db_path)
        res = run_flask_db(["upgrade"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr
        cols = self.columns(db_path, "api_tokens")
        assert set(cols) == {
            "id", "user_id", "name", "token_hash", "token_prefix", "scope",
            "created_at", "last_used_at", "revoked_at",
        }
        conn = sqlite3.connect(db_path)
        try:
            idx = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='api_tokens'"
            ).fetchall()
            fks = conn.execute("PRAGMA foreign_key_list(api_tokens)").fetchall()
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0003_api_tokens_v130"
        finally:
            conn.close()
        names = {n for n, _ in idx}
        assert "ix_api_tokens_user_id" in names
        unique_cols = [
            [c[2] for c in conn_index_info(db_path, n)] for n, _ in idx if n.startswith("sqlite_autoindex")
        ]
        assert ["token_hash"] in unique_cols
        assert any(fk[2] == "users" and fk[3] == "user_id" and fk[6] == "CASCADE" for fk in fks)
        res = run_flask_db(["check"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr

    def test_downgrade_to_0002_and_back(self, tmp_path):
        db_path = tmp_path / "d.db"
        assert run_flask_db(["upgrade"], db_path).returncode == 0
        res = run_flask_db(["downgrade", "0002_rm_core_v120"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr
        tables = sqlite_tables(db_path)
        assert "api_tokens" not in tables
        assert {"users", "projects", "requirements"} <= tables
        assert run_flask_db(["upgrade"], db_path).returncode == 0
        assert "api_tokens" in sqlite_tables(db_path)

    def test_upgrade_when_table_already_created_by_app(self, tmp_path):
        # App started after deploy (create_all made api_tokens) before migrating.
        db_path = tmp_path / "pre.db"
        assert run_flask_db(["upgrade", "0002_rm_core_v120"], db_path).returncode == 0
        import subprocess, sys

        env = dict(os.environ)
        env.update({
            "FLASK_CONFIG": "development",
            "DATABASE_URL": f"sqlite:///{db_path}",
            "SECRET_KEY": "migration-test-secret",
        })
        subprocess.run(
            [sys.executable, "-c", "from app import create_app; create_app()"],
            cwd=ROOT, env=env, check=True, capture_output=True, timeout=120,
        )
        assert "api_tokens" in sqlite_tables(db_path)
        res = run_flask_db(["upgrade"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr
        res = run_flask_db(["check"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr

    def test_models_create_api_tokens(self):
        app = make_app()
        with app.app_context():
            insp = inspect(db.engine)
            assert "api_tokens" in insp.get_table_names()
            uniques = insp.get_unique_constraints("api_tokens")
            assert any(u["column_names"] == ["token_hash"] for u in uniques)
        drop(app)
