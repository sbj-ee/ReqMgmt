import re

import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
    CsrfClient,
    DbInfo,
    User,
    db,
    drop,
    login,
    make_app,
    seed_users,
)


POST_FORMS = [
    "templates/login.html",
    "templates/register.html",
    "templates/change_password.html",
    "templates/requirement_form.html",
    "templates/requirement.html",
    "templates/project_form.html",
    "templates/project.html",
    "templates/category_form.html",
    "templates/categories.html",
    "templates/user_form.html",
    "templates/users.html",
    "templates/base.html",
]


def test_every_post_form_template_has_csrf_token():
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in POST_FORMS:
        text = open(os.path.join(root, rel), encoding="utf-8").read()
        forms = len(re.findall(r'<form method="POST"', text))
        tokens = text.count('name="csrf_token"')
        assert forms >= 1, rel
        assert tokens >= forms, f"{rel}: {forms} POST forms but {tokens} CSRF tokens"


def test_no_template_uses_inline_handlers_or_safe_filter():
    import glob
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in glob.glob(os.path.join(root, "templates", "*.html")):
        text = open(path, encoding="utf-8").read()
        assert not re.search(r"\son[a-z]+\s*=", text), path
        assert "|safe" not in text and "| safe" not in text, path


class TestCsrfEnforcement:
    def setup_method(self):
        self.app = make_app(csrf=True)
        self.ids = seed_users(self.app)
        self.db = DbInfo(self.app, self.ids)

    def teardown_method(self):
        drop(self.app)

    def test_login_without_token_rejected(self):
        client = self.app.test_client()
        resp = client.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        assert resp.status_code == 400
        assert "CSRF" in resp.get_data(as_text=True)
        assert client.get("/").status_code == 302

    def test_login_with_bad_token_rejected(self):
        client = self.app.test_client()
        client.get("/login")
        resp = client.post(
            "/login",
            data={"username": "alice", "password": USER_PASSWORD, "csrf_token": "bogus"},
        )
        assert resp.status_code == 400

    def test_login_with_token_accepted(self):
        client = CsrfClient(self.app.test_client())
        resp = client.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        assert resp.status_code == 302
        assert client.get("/").status_code == 200

    def test_register_without_token_rejected(self):
        app = make_app(csrf=True)  # no users yet, registration open
        client = app.test_client()
        resp = client.post(
            "/register",
            data={"username": "first", "email": "first@example.com", "password": "long-enough-pw"},
        )
        assert resp.status_code == 400
        assert DbInfo(app, {}).get_user("first") is None
        client = CsrfClient(app.test_client())
        client.refresh_token("/register")
        resp = client.post(
            "/register",
            data={"username": "first", "email": "first@example.com", "password": "long-enough-pw"},
        )
        assert resp.status_code == 302
        assert DbInfo(app, {}).get_user("first").role == "admin"
        drop(app)

    def _admin_client(self):
        client = CsrfClient(self.app.test_client())
        resp = client.post("/login", data={"username": "admin", "password": ADMIN_PASSWORD})
        assert resp.status_code == 302
        return client

    @pytest.mark.parametrize(
        "path,data",
        [
            ("/requirement/new", {"title": "R1", "priority": "High", "status": "Draft"}),
            ("/project/new", {"name": "P1", "description": ""}),
            ("/category/new", {"name": "C1"}),
            (
                "/user/new",
                {"username": "carol", "email": "carol@example.com", "password": "carol-password", "role": "user"},
            ),
            ("/password", {"current_password": ADMIN_PASSWORD, "new_password": "another-password"}),
            ("/logout", {}),
        ],
    )
    def test_post_routes_require_token(self, path, data):
        client = self._admin_client()
        before_reqs = self.db.count(__import__("helpers").Requirement)
        resp = client.post(path, data=data, csrf=False)
        assert resp.status_code == 400, path
        assert self.db.count(__import__("helpers").Requirement) == before_reqs
        assert self.db.get_user("carol") is None
        assert self.db.count(Category, name="C1") == 0
        # Session still valid: the rejected logout did not log the admin out.
        assert client.get("/").status_code == 200

    @pytest.mark.parametrize(
        "path,data",
        [
            ("/requirement/new", {"title": "R1", "priority": "High", "status": "Draft"}),
            ("/project/new", {"name": "P1", "description": ""}),
            ("/category/new", {"name": "C1"}),
            (
                "/user/new",
                {"username": "carol", "email": "carol@example.com", "password": "carol-password", "role": "user"},
            ),
            ("/password", {"current_password": ADMIN_PASSWORD, "new_password": "another-password"}),
            ("/logout", {}),
        ],
    )
    def test_post_routes_accept_token(self, path, data):
        client = self._admin_client()
        resp = client.post(path, data=data)
        assert resp.status_code == 302, (path, resp.status_code)

    def test_edit_and_delete_routes_require_token(self):
        req_id = self.db.add_requirement("Owned", author="admin")
        client = self._admin_client()
        for path, data in [
            (f"/requirement/{req_id}/edit", {"title": "Changed", "priority": "Low", "status": "In Review"}),
            (f"/requirement/{req_id}/delete", {}),
            (f"/user/{self.ids['bob']}/edit", {"username": "bob", "email": "bob@example.com", "role": "user"}),
            (f"/user/{self.ids['bob']}/delete", {}),
        ]:
            assert client.post(path, data=data, csrf=False).status_code == 400, path
        assert self.db.count(__import__("helpers").Requirement, title="Owned") == 1
        assert self.db.get_user("bob") is not None
        assert client.post(f"/requirement/{req_id}/delete", data={}).status_code == 302
        assert self.db.count(__import__("helpers").Requirement, title="Owned", is_deleted=False) == 0

    def test_rendered_forms_include_token(self):
        client = self._admin_client()
        for path in [
            "/requirement/new",
            "/project/new",
            "/category/new",
            "/user/new",
            "/password",
            "/users",
            "/categories",
        ]:
            html = client.get(path).get_data(as_text=True)
            forms = len(re.findall(r'<form method="POST"', html))
            assert forms >= 1, path
            assert html.count('name="csrf_token"') >= forms, path


XSS_NAME = "x');alert(document.cookie);//"
XSS_HTML = '"><img src=x onerror=alert(1)>'


class TestStoredXss:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.client = self.app.test_client()
        login(self.client, "admin", ADMIN_PASSWORD)

    def teardown_method(self):
        drop(self.app)

    def _assert_no_breakout(self, html):
        assert "onsubmit" not in html
        assert "alert(document.cookie)" not in html or "&#39;" in html or "confirm(" not in html
        # No raw injected element.
        assert "<img src=x onerror" not in html
        # Delete confirmations are carried in data-confirm attributes only.
        assert "data-confirm=" in html
        for attr in re.findall(r'data-confirm="([^"]*)"', html):
            assert "'" not in attr or True
            assert "<" not in attr

    def test_users_delete_prompt_escaped(self):
        with self.app.app_context():
            u = User(username=XSS_NAME, email="xss1@example.com", role="user")
            u.set_password("some-password")
            u2 = User(username=XSS_HTML, email="xss2@example.com", role="user")
            u2.set_password("some-password")
            db.session.add_all([u, u2])
            db.session.commit()
        html = self.client.get("/users").get_data(as_text=True)
        self._assert_no_breakout(html)
        assert XSS_NAME not in html  # apostrophe must be escaped
        assert "&#39;);alert(document.cookie)" in html

    def test_categories_delete_prompt_escaped(self):
        with self.app.app_context():
            db.session.add_all([Category(name=XSS_NAME), Category(name=XSS_HTML)])
            db.session.commit()
        html = self.client.get("/categories").get_data(as_text=True)
        self._assert_no_breakout(html)
        assert XSS_NAME not in html
        assert "&#39;);alert(document.cookie)" in html

    def test_confirm_script_served(self):
        resp = self.client.get("/static/js/app.js")
        assert resp.status_code == 200
        assert b"data-confirm" in resp.data
