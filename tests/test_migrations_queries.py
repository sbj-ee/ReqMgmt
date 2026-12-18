import os
import subprocess
import sys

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
from sqlalchemy import event, inspect

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_flask_db(args, db_path):
    env = dict(os.environ)
    env.update(
        {
            "FLASK_CONFIG": "development",
            "DATABASE_URL": f"sqlite:///{db_path}",
            "SECRET_KEY": "migration-test-secret",
            "AUTO_CREATE_DB": "false",
        }
    )
    return subprocess.run(
        [sys.executable, "-m", "flask", "--app", "app", "db", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def sqlite_tables(db_path):
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


class TestMigrations:
    def test_upgrade_on_fresh_sqlite(self, tmp_path):
        db_path = tmp_path / "fresh.db"
        result = run_flask_db(["upgrade"], db_path)
        assert result.returncode == 0, result.stdout + result.stderr
        tables = sqlite_tables(db_path)
        assert {"users", "projects", "categories", "requirements", "requirement_revisions", "requirement_links", "alembic_version"} <= tables
        result = run_flask_db(["current"], db_path)
        assert "0003_api_tokens_v130" in (result.stdout + result.stderr)
        result = run_flask_db(["check"], db_path)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_upgrade_downgrade_roundtrip(self, tmp_path):
        db_path = tmp_path / "roundtrip.db"
        assert run_flask_db(["upgrade"], db_path).returncode == 0
        result = run_flask_db(["downgrade", "base"], db_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "requirements" not in sqlite_tables(db_path)

    def test_stamp_existing_create_all_schema(self, tmp_path):
        # Simulate an existing deployment whose tables were made by create_all().
        import sqlite3

        db_path = tmp_path / "existing.db"
        env = dict(os.environ)
        env.update(
            {
                "FLASK_CONFIG": "development",
                "DATABASE_URL": f"sqlite:///{db_path}",
                "SECRET_KEY": "migration-test-secret",
            }
        )
        subprocess.run(
            [sys.executable, "-c", "from app import create_app; create_app()"],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
            timeout=120,
        )
        assert "users" in sqlite_tables(db_path)
        result = run_flask_db(["stamp", "head"], db_path)
        assert result.returncode == 0, result.stdout + result.stderr
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
                ("0003_api_tokens_v130",)
            ]
            # stamp must not touch data (default categories seeded at startup)
            assert conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 5
        finally:
            conn.close()
        result = run_flask_db(["check"], db_path)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_baseline_matches_models(self):
        app = make_app()
        with app.app_context():
            tables = set(inspect(db.engine).get_table_names())
        assert {"users", "projects", "categories", "requirements"} <= tables
        drop(app)


class QueryCounter:
    def __init__(self, engine):
        self.engine = engine
        self.count = 0

    def _hook(self, conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            self.count += 1

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hook)
        return self

    def __exit__(self, *a):
        event.remove(self.engine, "before_cursor_execute", self._hook)


class TestEagerLoading:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.info = DbInfo(self.app, self.ids)
        with self.app.app_context():
            projects = [Project(name=f"Project {i}") for i in range(6)]
            db.session.add_all(projects)
            db.session.commit()
            pids = [p.id for p in projects]
            cat_ids = [c.id for c in Category.query.all()]
        for i in range(18):
            self.info.add_requirement(
                f"Req {i}",
                author=["alice", "bob", "admin"][i % 3],
                project_id=pids[i % 6],
                category_id=cat_ids[i % len(cat_ids)],
                priority="Low",
                status="Draft",
            )
        self.pids = pids
        self.client = self.app.test_client()
        login(self.client, "admin", ADMIN_PASSWORD)

    def teardown_method(self):
        drop(self.app)

    def count_selects(self, path):
        with self.app.app_context():
            engine = db.engine
        with QueryCounter(engine) as counter:
            resp = self.client.get(path)
        assert resp.status_code == 200
        return counter.count

    def test_requirements_list_no_n_plus_one(self):
        # Session user lookup + requirements (joined) + categories + projects.
        assert self.count_selects("/") <= 7

    def test_project_view_no_n_plus_one(self):
        assert self.count_selects(f"/project/{self.pids[0]}") <= 6

    def test_projects_list_grouped_counts(self):
        assert self.count_selects("/projects") <= 4
        html = self.client.get("/projects").get_data(as_text=True)
        assert "<td>3</td>" in html

    def test_users_and_categories_grouped_counts(self):
        assert self.count_selects("/users") <= 4
        assert self.count_selects("/categories") <= 4

    def test_export_no_n_plus_one(self):
        assert self.count_selects("/export") <= 3
