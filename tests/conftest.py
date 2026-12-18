import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import Category, Project, Requirement, RequirementLink, RequirementRevision, User, create_app, db  # noqa: E402
from app import reset_login_rate_limiter  # noqa: E402

ADMIN_PASSWORD = "admin-password-123"
USER_PASSWORD = "user-password-123"


def make_app(csrf=False, **overrides):
    application = create_app("testing")
    application.config.update(overrides)
    if csrf:
        application.config["WTF_CSRF_ENABLED"] = True
    return application


def seed_users(application):
    with application.app_context():
        admin = User(username="admin", email="admin@example.com", role="admin")
        admin.set_password(ADMIN_PASSWORD)
        user = User(username="alice", email="alice@example.com", role="user")
        user.set_password(USER_PASSWORD)
        other = User(username="bob", email="bob@example.com", role="user")
        other.set_password(USER_PASSWORD)
        db.session.add_all([admin, user, other])
        db.session.commit()
        return {"admin": admin.id, "alice": user.id, "bob": other.id}


def login(client, username, password, **kwargs):
    return client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
        **kwargs,
    )


def csrf_token_from(client, path="/login"):
    html = client.get(path).get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, f"no CSRF token found on {path}"
    return match.group(1)


class CsrfClient:
    """Wraps a test client and adds a valid CSRF token to POST requests."""

    def __init__(self, client):
        self.client = client
        self.token = None

    def __getattr__(self, name):
        return getattr(self.client, name)

    def refresh_token(self, path="/login"):
        self.token = csrf_token_from(self.client, path)
        return self.token

    def post(self, path, data=None, csrf=True, **kwargs):
        data = dict(data or {})
        if csrf:
            if self.token is None:
                self.refresh_token()
            data.setdefault("csrf_token", self.token)
        return self.client.post(path, data=data, **kwargs)


class DbInfo:
    def __init__(self, application, ids):
        self.app = application
        self.ids = ids

    def count(self, model, **filters):
        with self.app.app_context():
            return model.query.filter_by(**filters).count()

    def get_user(self, username):
        with self.app.app_context():
            user = User.query.filter_by(username=username).first()
            if user is None:
                return None
            db.session.expunge(user)
            return user

    def add_requirement(self, title, author="alice", **kwargs):
        with self.app.app_context():
            req = Requirement(title=title, author_id=self.ids[author], **kwargs)
            db.session.add(req)
            db.session.commit()
            return req.id


def _drop(application):
    with application.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


# Exposed for use in test modules.
# The default app has no users, so each fixture decides whether to seed.


@pytest.fixture(autouse=True)
def _reset_limiter():
    reset_login_rate_limiter()
    yield
    reset_login_rate_limiter()


def pytest_configure(config):
    config.addinivalue_line("markers", "csrf: tests that exercise CSRF protection")


# Register a helper module so test files can simply "import helpers".
import types  # noqa: E402

_helpers = types.ModuleType("helpers")
for _name in (
    "make_app", "seed_users", "login", "csrf_token_from", "CsrfClient", "DbInfo",
    "ADMIN_PASSWORD", "USER_PASSWORD", "Category", "Project", "Requirement", "RequirementLink", "RequirementRevision",
    "User", "db",
):
    setattr(_helpers, _name, globals()[_name])
_helpers.drop = _drop
sys.modules["helpers"] = _helpers
