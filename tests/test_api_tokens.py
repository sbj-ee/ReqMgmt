"""Tests for per-user API tokens and the /tokens management UI (v1.3.0)."""

import hashlib
import re

import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    CsrfClient,
    User,
    csrf_token_from,
    db,
    drop,
    login,
    make_app,
    seed_users,
)

from app import ApiToken
import apitokens


class Base:
    csrf = False

    def setup_method(self):
        self.app = make_app(csrf=self.csrf)
        self.ids = seed_users(self.app)
        self.client = self.app.test_client()

    def teardown_method(self):
        drop(self.app)

    def make_token(self, user="alice", scope="full", name="test"):
        with self.app.app_context():
            raw, row = apitokens.create_token(db, ApiToken, self.ids[user], name, scope)
            return raw, row.id

    def bearer(self, raw):
        return {"Authorization": f"Bearer {raw}"}


class TestTokenStorage(Base):
    def test_token_format_hash_and_prefix(self):
        raw, tid = self.make_token()
        assert raw.startswith("rm_")
        assert len(raw) > 40
        with self.app.app_context():
            row = db.session.get(ApiToken, tid)
            assert row.token_hash == hashlib.sha256(raw.encode()).hexdigest()
            assert row.token_prefix == raw[:11]
            assert row.token_prefix.startswith("rm_")
            assert raw not in (row.token_hash, row.token_prefix)
            assert row.user_id == self.ids["alice"]
            assert row.scope == "full"
            assert row.revoked_at is None
            assert row.last_used_at is None

    def test_tokens_are_unique(self):
        a, _ = self.make_token()
        b, _ = self.make_token()
        assert a != b


class TestBearerAuth(Base):
    def test_missing_credentials_401_json(self):
        resp = self.client.get("/api/v1/projects")
        assert resp.status_code == 401
        assert resp.is_json
        assert "error" in resp.get_json()
        assert resp.headers["WWW-Authenticate"].startswith("Bearer")

    @pytest.mark.parametrize(
        "header",
        ["Bearer rm_doesnotexist", "Bearer nope", "Basic abc", "Bearer", "Token rm_x"],
    )
    def test_invalid_header_401(self, header):
        resp = self.client.get("/api/v1/projects", headers={"Authorization": header})
        assert resp.status_code == 401
        assert "error" in resp.get_json()

    def test_invalid_bearer_does_not_fall_back_to_session(self):
        login(self.client, "admin", ADMIN_PASSWORD)
        resp = self.client.get("/api/v1/projects", headers={"Authorization": "Bearer rm_bad"})
        assert resp.status_code == 401

    def test_revoked_token_401(self):
        raw, tid = self.make_token()
        assert self.client.get("/api/v1/projects", headers=self.bearer(raw)).status_code == 200
        with self.app.app_context():
            db.session.get(ApiToken, tid).revoked_at = apitokens.utc_now_naive()
            db.session.commit()
        resp = self.client.get("/api/v1/projects", headers=self.bearer(raw))
        assert resp.status_code == 401

    def test_read_scope_allows_get_blocks_writes(self):
        raw, _ = self.make_token(scope="read")
        assert self.client.get("/api/v1/projects", headers=self.bearer(raw)).status_code == 200
        resp = self.client.post("/api/v1/projects", json={"name": "X"}, headers=self.bearer(raw))
        assert resp.status_code == 403
        assert "read-only" in resp.get_json()["error"]
        resp = self.client.delete("/api/v1/requirements/1", headers=self.bearer(raw))
        assert resp.status_code == 403

    def test_full_scope_can_write(self):
        raw, _ = self.make_token(scope="full")
        resp = self.client.post("/api/v1/projects", json={"name": "Writable"}, headers=self.bearer(raw))
        assert resp.status_code == 201

    def test_last_used_at_recorded(self):
        raw, tid = self.make_token()
        self.client.get("/api/v1/me", headers=self.bearer(raw))
        with self.app.app_context():
            assert db.session.get(ApiToken, tid).last_used_at is not None

    def test_token_acts_as_owner_permissions(self):
        raw, _ = self.make_token(user="alice")
        assert self.client.get("/api/v1/users", headers=self.bearer(raw)).status_code == 403
        raw_admin, _ = self.make_token(user="admin")
        assert self.client.get("/api/v1/users", headers=self.bearer(raw_admin)).status_code == 200

    def test_me_reports_token_context(self):
        raw, tid = self.make_token(scope="read", name="reader")
        data = self.client.get("/api/v1/me", headers=self.bearer(raw)).get_json()
        assert data["auth_method"] == "bearer"
        assert data["scope"] == "read"
        assert data["user"]["username"] == "alice"
        assert data["token"]["id"] == tid
        assert data["token"]["name"] == "reader"
        assert "token_hash" not in data["token"]
        assert self.client.get("/api/v1/token", headers=self.bearer(raw)).get_json() == data

    def test_health_is_public(self):
        resp = self.client.get("/api/v1/health")
        assert resp.status_code == 200
        with open("VERSION") as f:
            assert resp.get_json()["version"] == f.read().strip()


class TestSessionAuth(Base):
    def test_session_can_read_and_reports_context(self):
        login(self.client, "alice", USER_PASSWORD)
        resp = self.client.get("/api/v1/me")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["auth_method"] == "session"
        assert data["token"] is None
        assert data["user"]["username"] == "alice"


class TestSessionCsrf(Base):
    csrf = True

    def test_session_write_requires_csrf_header(self):
        c = CsrfClient(self.client)
        c.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        resp = self.client.post("/api/v1/projects", json={"name": "No CSRF"})
        assert resp.status_code == 400
        assert "CSRF" in resp.get_json()["error"]
        token = csrf_token_from(self.client, "/tokens")
        resp = self.client.post(
            "/api/v1/projects", json={"name": "With CSRF"}, headers={"X-CSRFToken": token}
        )
        assert resp.status_code == 201

    def test_bearer_write_exempt_from_csrf(self):
        raw, _ = self.make_token()
        resp = self.client.post("/api/v1/projects", json={"name": "Bearer"}, headers=self.bearer(raw))
        assert resp.status_code == 201

    def test_web_forms_still_require_csrf(self):
        c = CsrfClient(self.client)
        c.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        resp = self.client.post("/tokens/create", data={"name": "x", "scope": "read"})
        assert resp.status_code == 400


class TestTokensUI(Base):
    def test_requires_login(self):
        assert self.client.get("/tokens").status_code == 302

    def test_nav_links_to_tokens_and_docs(self):
        login(self.client, "alice", USER_PASSWORD)
        html = self.client.get("/").get_data(as_text=True)
        assert 'href="/tokens"' in html
        assert 'href="/api/docs"' in html

    def test_create_shows_token_once_and_stores_hash(self):
        login(self.client, "alice", USER_PASSWORD)
        resp = self.client.post("/tokens/create", data={"name": "ci script", "scope": "read"})
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        match = re.search(r'id="new-token-value"[^>]*value="(rm_[^"]+)"', html)
        assert match, html
        raw = match.group(1)
        assert "Copy" in html
        assert resp.headers.get("Cache-Control") == "no-store"
        with self.app.app_context():
            row = ApiToken.query.filter_by(name="ci script").one()
            assert row.token_hash == hashlib.sha256(raw.encode()).hexdigest()
            assert row.scope == "read"
            assert row.user_id == self.ids["alice"]
        listing = self.client.get("/tokens").get_data(as_text=True)
        assert raw not in listing
        assert raw[:11] in listing
        assert "ci script" in listing
        # The raw token works against the API.
        assert self.client.get("/api/v1/me", headers=self.bearer(raw)).status_code == 200

    @pytest.mark.parametrize(
        "data", [{"name": "", "scope": "read"}, {"name": "x" * 101, "scope": "read"}, {"name": "ok", "scope": "admin"}]
    )
    def test_create_validation(self, data):
        login(self.client, "alice", USER_PASSWORD)
        resp = self.client.post("/tokens/create", data=data, follow_redirects=True)
        assert resp.status_code == 200
        with self.app.app_context():
            assert ApiToken.query.count() == 0

    def test_list_only_own_tokens(self):
        self.make_token(user="bob", name="bob-secret-name")
        login(self.client, "alice", USER_PASSWORD)
        html = self.client.get("/tokens").get_data(as_text=True)
        assert "bob-secret-name" not in html

    def test_revoke_own_token(self):
        raw, tid = self.make_token(user="alice")
        login(self.client, "alice", USER_PASSWORD)
        resp = self.client.post(f"/tokens/{tid}/revoke")
        assert resp.status_code == 302
        assert self.client.get("/api/v1/me", headers=self.bearer(raw)).status_code == 401
        html = self.client.get("/tokens").get_data(as_text=True)
        assert "Revoked" in html

    def test_cannot_revoke_other_users_token(self):
        raw, tid = self.make_token(user="bob")
        login(self.client, "alice", USER_PASSWORD)
        assert self.client.post(f"/tokens/{tid}/revoke").status_code == 404
        login(self.client, "admin", ADMIN_PASSWORD)
        assert self.client.post(f"/tokens/{tid}/revoke").status_code == 404
        assert self.client.get("/api/v1/me", headers=self.bearer(raw)).status_code == 200

    def test_tokens_removed_with_user(self):
        raw, tid = self.make_token(user="bob")
        with self.app.app_context():
            db.session.delete(db.session.get(User, self.ids["bob"]))
            db.session.commit()
            assert db.session.get(ApiToken, tid) is None
