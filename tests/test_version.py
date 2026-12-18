"""Tests for the application version display (VERSION file, UI footer, /health)."""

import os
import re

import pytest
from helpers import ADMIN_PASSWORD, drop, login, make_app

import config

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_PATH = os.path.join(REPO_ROOT, "VERSION")
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)


def file_version():
    with open(VERSION_PATH, encoding="utf-8") as f:
        return f.read().strip()


def footer_badge(html):
    match = re.search(
        r'<footer[^>]*class="app-footer[^"]*"[^>]*>.*?'
        r'<span class="app-version"[^>]*>([^<]*)</span>.*?</footer>',
        html,
        re.S,
    )
    return match.group(1).strip() if match else None


class TestVersionSource:
    def test_version_file_exists_and_is_semver(self):
        assert os.path.isfile(VERSION_PATH)
        assert SEMVER_RE.match(file_version()), file_version()

    def test_config_matches_version_file(self):
        app = make_app()
        assert config.load_app_version() == file_version()
        assert app.config["APP_VERSION"] == file_version()
        drop(app)

    def test_missing_version_file_falls_back_to_unknown(self, tmp_path):
        assert config.load_app_version(str(tmp_path / "missing")) == "unknown"

    def test_empty_version_file_falls_back_to_unknown(self, tmp_path):
        path = tmp_path / "VERSION"
        path.write_text("   \n")
        assert config.load_app_version(str(path)) == "unknown"

    def test_version_file_is_stripped(self, tmp_path):
        path = tmp_path / "VERSION"
        path.write_text("  2.3.4\n")
        assert config.load_app_version(str(path)) == "2.3.4"


class TestVersionInUI:
    def test_login_page_shows_version_unauthenticated(self):
        app = make_app()
        client = app.test_client()
        resp = client.get("/login")
        assert resp.status_code == 200
        assert footer_badge(resp.get_data(as_text=True)) == "v" + file_version()
        drop(app)

    def test_register_page_shows_version(self):
        app = make_app()
        resp = app.test_client().get("/register")
        assert resp.status_code == 200
        assert footer_badge(resp.get_data(as_text=True)) == "v" + file_version()
        drop(app)

    @pytest.mark.parametrize("path", ["/", "/projects", "/password"])
    def test_authenticated_pages_show_version(self, path):
        app = make_app()
        from helpers import seed_users

        seed_users(app)
        client = app.test_client()
        login(client, "admin", ADMIN_PASSWORD)
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert footer_badge(resp.get_data(as_text=True)) == "v" + file_version()
        drop(app)

    def test_error_page_shows_version(self):
        app = make_app(csrf=True)
        resp = app.test_client().post("/login", data={"username": "x", "password": "y"})
        assert resp.status_code == 400
        assert footer_badge(resp.get_data(as_text=True)) == "v" + file_version()
        drop(app)

    def test_footer_reflects_configured_version(self):
        app = make_app(APP_VERSION="9.8.7")
        resp = app.test_client().get("/login")
        assert footer_badge(resp.get_data(as_text=True)) == "v9.8.7"
        drop(app)


class TestVersionInHealth:
    def test_health_ok_includes_version(self):
        app = make_app()
        resp = app.test_client().get("/health")
        assert resp.status_code == 200
        assert resp.get_json() == {
            "status": "ok",
            "database": "ok",
            "version": file_version(),
        }
        drop(app)

    def test_health_db_down_includes_version(self, monkeypatch):
        from helpers import db

        app = make_app()

        def boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(db.session, "execute", boom)
        resp = app.test_client().get("/health")
        assert resp.status_code == 503
        assert resp.get_json() == {
            "status": "error",
            "database": "unavailable",
            "version": file_version(),
        }
        drop(app)
