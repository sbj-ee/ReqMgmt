import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
    DbInfo,
    Project,
    Requirement,
    User,
    db,
    drop,
    login,
    make_app,
    seed_users,
)
from sqlalchemy.exc import IntegrityError


def admin_client(app):
    client = app.test_client()
    assert login(client, "admin", ADMIN_PASSWORD).status_code == 302
    return client


class Base:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.db = DbInfo(self.app, self.ids)
        self.client = admin_client(self.app)

    def teardown_method(self):
        drop(self.app)


class TestRequirementValidation(Base):
    @pytest.mark.parametrize("priority", ["Urgent", "", "medium", "<script>"])
    def test_invalid_priority_rejected_on_create(self, priority):
        resp = self.client.post(
            "/requirement/new",
            data={"title": "Bad priority", "priority": priority, "status": "Draft"},
        )
        assert resp.status_code == 400
        assert "Invalid priority" in resp.get_data(as_text=True)
        assert self.db.count(Requirement) == 0

    @pytest.mark.parametrize("status", ["Done", "", "draft"])
    def test_invalid_status_rejected_on_create(self, status):
        resp = self.client.post(
            "/requirement/new",
            data={"title": "Bad status", "priority": "Low", "status": status},
        )
        assert resp.status_code == 400
        assert self.db.count(Requirement) == 0

    def test_missing_priority_and_empty_title_rejected(self):
        assert self.client.post("/requirement/new", data={"title": "x"}).status_code == 400
        resp = self.client.post(
            "/requirement/new", data={"title": "   ", "priority": "Low", "status": "Draft"}
        )
        assert resp.status_code == 400
        assert self.db.count(Requirement) == 0

    def test_valid_requirement_created(self):
        resp = self.client.post(
            "/requirement/new",
            data={"title": "Good", "priority": "Critical", "status": "In Review"},
        )
        assert resp.status_code == 302
        assert self.db.count(Requirement, title="Good", priority="Critical", status="In Review") == 1

    def test_nonexistent_project_or_category_rejected(self):
        resp = self.client.post(
            "/requirement/new",
            data={"title": "X", "priority": "Low", "status": "Draft", "project_id": "999"},
        )
        assert resp.status_code == 400
        resp = self.client.post(
            "/requirement/new",
            data={"title": "X", "priority": "Low", "status": "Draft", "category_id": "999"},
        )
        assert resp.status_code == 400
        assert self.db.count(Requirement) == 0

    def test_invalid_values_rejected_on_edit(self):
        req_id = self.db.add_requirement("Original", author="admin", priority="Low", status="Draft")
        resp = self.client.post(
            f"/requirement/{req_id}/edit",
            data={"title": "Changed", "priority": "Bogus", "status": "Draft"},
        )
        assert resp.status_code == 400
        resp = self.client.post(
            f"/requirement/{req_id}/edit",
            data={"title": "Changed", "priority": "Low", "status": "Bogus"},
        )
        assert resp.status_code == 400
        assert self.db.count(Requirement, title="Original", priority="Low") == 1
        resp = self.client.post(
            f"/requirement/{req_id}/edit",
            data={"title": "Changed", "priority": "High", "status": "In Review"},
        )
        assert resp.status_code == 302
        assert self.db.count(Requirement, title="Changed", priority="High", status="In Review") == 1

    def test_invalid_submission_redisplays_input(self):
        resp = self.client.post(
            "/requirement/new",
            data={"title": "Keep my text", "description": "details", "priority": "Nope", "status": "Draft"},
        )
        assert b"Keep my text" in resp.data


class TestUserValidation(Base):
    @pytest.mark.parametrize("role", ["superadmin", "", "Admin", "root"])
    def test_invalid_role_rejected_on_create(self, role):
        resp = self.client.post(
            "/user/new",
            data={"username": "carol", "email": "carol@example.com", "password": "carol-password", "role": role},
            follow_redirects=True,
        )
        assert "Invalid role" in resp.get_data(as_text=True)
        assert self.db.get_user("carol") is None

    def test_invalid_role_rejected_on_edit(self):
        self.client.post(
            f"/user/{self.ids['alice']}/edit",
            data={"username": "alice", "email": "alice@example.com", "role": "owner"},
        )
        assert self.db.get_user("alice").role == "user"

    def test_short_password_rejected_on_create(self):
        resp = self.client.post(
            "/user/new",
            data={"username": "carol", "email": "carol@example.com", "password": "short", "role": "user"},
            follow_redirects=True,
        )
        assert "at least 8 characters" in resp.get_data(as_text=True)
        assert self.db.get_user("carol") is None

    def test_short_password_rejected_on_edit(self):
        self.client.post(
            f"/user/{self.ids['alice']}/edit",
            data={"username": "alice", "email": "alice@example.com", "role": "user", "password": "short"},
        )
        with self.app.app_context():
            assert not db.session.get(User, self.ids["alice"]).check_password("short")
            assert db.session.get(User, self.ids["alice"]).check_password(USER_PASSWORD)

    def test_valid_user_created(self):
        resp = self.client.post(
            "/user/new",
            data={"username": "carol", "email": "carol@example.com", "password": "carol-password", "role": "user"},
        )
        assert resp.status_code == 302
        assert self.db.get_user("carol").role == "user"

    def test_duplicate_username_and_email(self):
        resp = self.client.post(
            "/user/new",
            data={"username": "alice", "email": "new@example.com", "password": "carol-password", "role": "user"},
            follow_redirects=True,
        )
        assert "Username already taken" in resp.get_data(as_text=True)
        resp = self.client.post(
            "/user/new",
            data={"username": "new", "email": "alice@example.com", "password": "carol-password", "role": "user"},
            follow_redirects=True,
        )
        assert "Email already registered" in resp.get_data(as_text=True)

    def test_missing_fields_do_not_500(self):
        assert self.client.post("/user/new", data={}).status_code == 302
        assert self.client.post(f"/user/{self.ids['alice']}/edit", data={}).status_code == 302

    def test_password_change_policy(self):
        client = self.app.test_client()
        login(client, "alice", USER_PASSWORD)
        resp = client.post(
            "/password",
            data={"current_password": USER_PASSWORD, "new_password": "short"},
            follow_redirects=True,
        )
        assert "at least 8 characters" in resp.get_data(as_text=True)
        with self.app.app_context():
            assert db.session.get(User, self.ids["alice"]).check_password(USER_PASSWORD)
        resp = client.post(
            "/password",
            data={"current_password": USER_PASSWORD, "new_password": "brand-new-password"},
        )
        assert resp.status_code == 302
        with self.app.app_context():
            assert db.session.get(User, self.ids["alice"]).check_password("brand-new-password")


class TestAdminProtection(Base):
    def test_admin_cannot_demote_self(self):
        resp = self.client.post(
            f"/user/{self.ids['admin']}/edit",
            data={"username": "admin", "email": "admin@example.com", "role": "user"},
            follow_redirects=True,
        )
        assert "cannot remove your own administrator role" in resp.get_data(as_text=True)
        assert self.db.get_user("admin").role == "admin"

    def test_admin_can_edit_self_keeping_role(self):
        resp = self.client.post(
            f"/user/{self.ids['admin']}/edit",
            data={"username": "admin", "email": "admin2@example.com", "role": "admin"},
        )
        assert resp.status_code == 302
        assert self.db.get_user("admin").email == "admin2@example.com"

    def test_admin_cannot_delete_self(self):
        resp = self.client.post(f"/user/{self.ids['admin']}/delete", follow_redirects=True)
        assert "Cannot delete your own account" in resp.get_data(as_text=True)
        assert self.db.get_user("admin") is not None

    def test_other_admin_can_be_demoted_and_deleted_when_not_last(self):
        with self.app.app_context():
            second = User(username="admin2", email="second-admin@example.com", role="admin")
            second.set_password("second-admin-pw")
            db.session.add(second)
            db.session.commit()
            second_id = second.id
        self.client.post(
            f"/user/{second_id}/edit",
            data={"username": "admin2", "email": "second-admin@example.com", "role": "user"},
        )
        assert self.db.get_user("admin2").role == "user"
        self.client.post(
            f"/user/{second_id}/edit",
            data={"username": "admin2", "email": "second-admin@example.com", "role": "admin"},
        )
        resp = self.client.post(f"/user/{second_id}/delete")
        assert resp.status_code == 302
        assert self.db.get_user("admin2") is None

    def test_last_admin_guard_logic(self):
        # Directly exercise the guard: make the acting admin's role check pass
        # while the target is the only admin is impossible through the UI, so
        # verify the invariant instead: after any admin action at least one
        # admin remains.
        self.client.post(f"/user/{self.ids['admin']}/delete")
        self.client.post(
            f"/user/{self.ids['admin']}/edit",
            data={"username": "admin", "email": "admin@example.com", "role": "user"},
        )
        assert self.db.count(User, role="admin") >= 1


class TestIntegrityErrors(Base):
    def _race(self, monkeypatch, model):
        """Simulate a concurrent insert slipping past the duplicate pre-check."""
        original_commit = db.session.commit
        state = {"raised": False}

        def flaky_commit():
            if not state["raised"]:
                state["raised"] = True
                raise IntegrityError("INSERT", {}, Exception("Duplicate entry"))
            return original_commit()

        monkeypatch.setattr(db.session, "commit", flaky_commit)

    def test_user_create_race(self, monkeypatch):
        self._race(monkeypatch, User)
        resp = self.client.post(
            "/user/new",
            data={"username": "carol", "email": "carol@example.com", "password": "carol-password", "role": "user"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "already registered" in resp.get_data(as_text=True)
        assert self.db.get_user("carol") is None
        # Session usable afterwards
        assert self.client.get("/users").status_code == 200

    def test_project_create_race(self, monkeypatch):
        self._race(monkeypatch, Project)
        resp = self.client.post(
            "/project/new", data={"name": "Race", "description": ""}, follow_redirects=True
        )
        assert resp.status_code == 200
        assert "Project name already exists" in resp.get_data(as_text=True)
        assert self.db.count(Project, name="Race") == 0

    def test_category_create_race(self, monkeypatch):
        self._race(monkeypatch, Category)
        resp = self.client.post("/category/new", data={"name": "RaceCat"}, follow_redirects=True)
        assert resp.status_code == 200
        assert "Category already exists" in resp.get_data(as_text=True)
        assert self.db.count(Category, name="RaceCat") == 0

    def test_duplicate_project_and_category_names(self):
        self.client.post("/project/new", data={"name": "Alpha", "description": ""})
        resp = self.client.post(
            "/project/new", data={"name": "Alpha", "description": ""}, follow_redirects=True
        )
        assert "already exists" in resp.get_data(as_text=True)
        assert self.db.count(Project, name="Alpha") == 1
        resp = self.client.post("/category/new", data={"name": "Security"}, follow_redirects=True)
        assert "already exists" in resp.get_data(as_text=True)
        assert self.client.post("/project/new", data={"name": ""}).status_code == 302
        assert self.db.count(Project, name="") == 0
