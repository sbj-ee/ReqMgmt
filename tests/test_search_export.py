import csv
import io

import pytest
from helpers import (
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


def parse_csv(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


class Base:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.db = DbInfo(self.app, self.ids)
        self.client = self.app.test_client()
        login(self.client, "alice", USER_PASSWORD)

    def teardown_method(self):
        drop(self.app)

    def titles(self, resp):
        html = resp.get_data(as_text=True)
        return html


class TestLikeEscaping(Base):
    def seed(self):
        self.db.add_requirement("Disk usage 100% full")
        self.db.add_requirement("Disk usage 100 percent")
        self.db.add_requirement("snake_case name")
        self.db.add_requirement("snakeXcase name")
        self.db.add_requirement("back\\slash", description="plain")
        self.db.add_requirement("Other", description="described 50% here")

    def listed(self, q):
        html = self.client.get("/", query_string={"q": q}).get_data(as_text=True)
        candidates = [
            "Disk usage 100% full",
            "Disk usage 100 percent",
            "snake_case name",
            "snakeXcase name",
            "back\\slash",
            "Other",
        ]
        return sorted(t for t in candidates if f">{t}</a>" in html)

    def test_percent_is_literal(self):
        self.seed()
        assert self.listed("100%") == ["Disk usage 100% full"]
        assert self.listed("%") == ["Disk usage 100% full", "Other"]

    def test_underscore_is_literal(self):
        self.seed()
        assert self.listed("snake_case") == ["snake_case name"]
        assert self.listed("_") == ["snake_case name"]

    def test_backslash_is_literal(self):
        self.seed()
        assert self.listed("back\\slash") == ["back\\slash"]

    def test_plain_search_still_works(self):
        self.seed()
        assert self.listed("disk") == ["Disk usage 100 percent", "Disk usage 100% full"]

    def test_export_respects_literal_wildcards(self):
        self.seed()
        rows = parse_csv(self.client.get("/export", query_string={"q": "snake_case"}))
        assert [r[2] for r in rows[1:]] == ["snake_case name"]

    def test_escape_like_unit(self):
        from app import escape_like

        assert escape_like("a%b_c") == "a\\%b\\_c"
        assert escape_like("a\\b") == "a\\\\b"


class TestCsvExport(Base):
    def test_formula_injection_neutralized(self):
        self.db.add_requirement('=HYPERLINK("http://evil.example","x")')
        self.db.add_requirement("+cmd|'/c calc'!A0")
        self.db.add_requirement("-1+2")
        self.db.add_requirement("@SUM(A1:A2)")
        self.db.add_requirement("\tTabbed")
        self.db.add_requirement("\rCarriage")
        self.db.add_requirement("  =spaced")
        self.db.add_requirement("Safe title", description="-starts with dash")
        rows = parse_csv(self.client.get("/export"))
        titles = {r[2] for r in rows[1:]}
        assert "'=HYPERLINK(\"http://evil.example\",\"x\")" in titles
        assert "'+cmd|'/c calc'!A0" in titles
        assert "'-1+2" in titles
        assert "'@SUM(A1:A2)" in titles
        assert "'\tTabbed" in titles
        assert "'\rCarriage" in titles
        assert "'  =spaced" in titles
        assert "Safe title" in titles
        safe_row = [r for r in rows[1:] if r[2] == "Safe title"][0]
        assert safe_row[3] == "'-starts with dash"

    def test_csv_safe_unit(self):
        from app import csv_safe

        for bad in ("=1", "+1", "-1", "@x", "\tx", "\rx", " =1", "\n=1"):
            assert csv_safe(bad) == "'" + bad, bad
        for ok in ("abc", "1-2", "", "a=b"):
            assert csv_safe(ok) == ok
        assert csv_safe(None) == ""
        assert csv_safe(5) == "5"

    def test_export_filtering(self):
        with self.app.app_context():
            p1 = Project(name="Proj One")
            p2 = Project(name="Proj Two")
            db.session.add_all([p1, p2])
            db.session.commit()
            p1_id, p2_id = p1.id, p2.id
            sec = Category.query.filter_by(name="Security").first().id
        self.db.add_requirement("Alpha high", project_id=p1_id, priority="High", status="Approved", category_id=sec)
        self.db.add_requirement("Beta low", project_id=p2_id, priority="Low", status="Draft")
        self.db.add_requirement("Gamma high", project_id=p1_id, priority="High", status="Draft")

        def exported(**params):
            rows = parse_csv(self.client.get("/export", query_string=params))
            assert rows[0][0] == "Req Key"
            return sorted(r[2] for r in rows[1:])

        assert exported() == ["Alpha high", "Beta low", "Gamma high"]
        assert exported(priority="High") == ["Alpha high", "Gamma high"]
        assert exported(status="Draft") == ["Beta low", "Gamma high"]
        assert exported(project=p1_id, status="Approved") == ["Alpha high"]
        assert exported(category=sec) == ["Alpha high"]
        assert exported(q="beta") == ["Beta low"]
        assert exported(project=p2_id, priority="High") == []

    def test_export_includes_related_names(self):
        with self.app.app_context():
            p = Project(name="Names Project")
            db.session.add(p)
            db.session.commit()
            pid = p.id
        self.db.add_requirement("With project", project_id=pid, author="bob")
        rows = parse_csv(self.client.get("/export"))
        row = [r for r in rows[1:] if r[2] == "With project"][0]
        assert row[4] == "Names Project"
        assert row[8] == "bob"

    def test_export_requires_login(self):
        assert self.app.test_client().get("/export").status_code == 302

    def test_export_headers(self):
        resp = self.client.get("/export")
        assert resp.mimetype == "text/csv"
        assert "attachment" in resp.headers["Content-Disposition"]
