import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
    DbInfo,
    Project,
    Requirement,
    db,
    drop,
    login,
    make_app,
    seed_users,
)

PROTECTED_GET = [
    "/",
    "/requirement/new",
    "/projects",
    "/project/new",
    "/export",
    "/password",
    "/users",
    "/user/new",
    "/categories",
    "/category/new",
]

ADMIN_GET = ["/users", "/user/new", "/categories", "/category/new"]


class Base:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.db = DbInfo(self.app, self.ids)

    def teardown_method(self):
        drop(self.app)

    def as_user(self, name, password=USER_PASSWORD):
        client = self.app.test_client()
        assert login(client, name, password).status_code == 302
        return client


class TestUnauthenticated(Base):
    @pytest.mark.parametrize("path", PROTECTED_GET)
    def test_get_redirects_to_login(self, path):
        resp = self.app.test_client().get(path)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_post_redirects_to_login(self):
        req_id = self.db.add_requirement("Mine")
        client = self.app.test_client()
        for path in [
            "/requirement/new",
            f"/requirement/{req_id}/edit",
            f"/requirement/{req_id}/delete",
            "/logout",
            "/project/new",
            "/user/new",
            "/category/new",
        ]:
            resp = client.post(path, data={})
            assert resp.status_code == 302, path
            assert "/login" in resp.headers["Location"], path
        assert self.db.count(Requirement) == 1

    def test_public_endpoints(self):
        client = self.app.test_client()
        assert client.get("/login").status_code == 200
        assert client.get("/health").status_code == 200


class TestNonAdmin(Base):
    @pytest.mark.parametrize("path", ADMIN_GET)
    def test_admin_pages_forbidden(self, path):
        assert self.as_user("alice").get(path).status_code == 403

    def test_admin_actions_forbidden(self):
        client = self.as_user("alice")
        with self.app.app_context():
            p = Project(name="P")
            c = Category(name="Custom")
            db.session.add_all([p, c])
            db.session.commit()
            pid, cid = p.id, c.id
        for path, data in [
            (f"/project/{pid}/edit", {"name": "Q", "description": ""}),
            (f"/project/{pid}/delete", {}),
            (f"/category/{cid}/edit", {"name": "Q"}),
            (f"/category/{cid}/delete", {}),
            (f"/category/new", {"name": "New"}),
            ("/user/new", {"username": "zz", "email": "zz@example.com", "password": "zzzzzzzzzz", "role": "admin"}),
            (f"/user/{self.ids['bob']}/edit", {"username": "bob", "email": "bob@example.com", "role": "admin"}),
            (f"/user/{self.ids['bob']}/delete", {}),
        ]:
            assert client.post(path, data=data).status_code == 403, path
        assert client.get(f"/project/{pid}/edit").status_code == 403
        assert self.db.count(Project, name="P") == 1
        assert self.db.count(Category, name="Custom") == 1
        assert self.db.get_user("zz") is None
        assert self.db.get_user("bob").role == "user"

    def test_non_admin_can_use_general_pages(self):
        client = self.as_user("alice")
        for path in ["/", "/requirement/new", "/projects", "/project/new", "/export", "/password"]:
            assert client.get(path).status_code == 200, path
        resp = client.post("/project/new", data={"name": "Alice project", "description": ""})
        assert resp.status_code == 302


class TestRequirementOwnership(Base):
    def test_author_can_edit_and_delete_own(self):
        req_id = self.db.add_requirement("Alice req", author="alice", priority="Low", status="Draft")
        client = self.as_user("alice")
        assert client.get(f"/requirement/{req_id}/edit").status_code == 200
        resp = client.post(
            f"/requirement/{req_id}/edit",
            data={"title": "Alice edited", "priority": "High", "status": "In Review"},
        )
        assert resp.status_code == 302
        assert self.db.count(Requirement, title="Alice edited") == 1
        assert client.post(f"/requirement/{req_id}/delete").status_code == 302
        assert self.db.count(Requirement, is_deleted=False) == 0
        assert self.db.count(Requirement, is_deleted=True) == 1

    def test_other_user_cannot_edit_or_delete(self):
        req_id = self.db.add_requirement("Alice req", author="alice", priority="Low", status="Draft")
        client = self.as_user("bob")
        assert client.get(f"/requirement/{req_id}").status_code == 200  # viewing is allowed
        assert client.get(f"/requirement/{req_id}/edit").status_code == 403
        assert (
            client.post(
                f"/requirement/{req_id}/edit",
                data={"title": "Bob edit", "priority": "High", "status": "In Review"},
            ).status_code
            == 403
        )
        assert client.post(f"/requirement/{req_id}/delete").status_code == 403
        assert self.db.count(Requirement, title="Alice req") == 1

    def test_admin_can_edit_and_delete_any(self):
        req_id = self.db.add_requirement("Alice req", author="alice", priority="Low", status="Draft")
        client = self.as_user("admin", ADMIN_PASSWORD)
        assert client.get(f"/requirement/{req_id}/edit").status_code == 200
        resp = client.post(
            f"/requirement/{req_id}/edit",
            data={"title": "Admin edited", "priority": "High", "status": "In Review"},
        )
        assert resp.status_code == 302
        assert client.post(f"/requirement/{req_id}/delete").status_code == 302
        assert self.db.count(Requirement, is_deleted=False) == 0
        assert self.db.count(Requirement, is_deleted=True) == 1

    def test_missing_requirement_404(self):
        client = self.as_user("alice")
        assert client.get("/requirement/999").status_code == 404
        assert client.get("/project/999").status_code == 404
