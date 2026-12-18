import csv
import io
import os
import sqlite3
import subprocess
import sys

import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
    CsrfClient,
    DbInfo,
    Project,
    Requirement,
    RequirementLink,
    RequirementRevision,
    db,
    drop,
    login,
    make_app,
    seed_users,
)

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


class Base:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.db = DbInfo(self.app, self.ids)

    def teardown_method(self):
        drop(self.app)

    def as_user(self, username, password=USER_PASSWORD):
        client = self.app.test_client()
        assert login(client, username, password).status_code == 302
        return client

    def add_project(self, name, key=None):
        with self.app.app_context():
            proj = Project(name=name, key=key)
            db.session.add(proj)
            db.session.commit()
            return proj.id, proj.key


# ---------------------------------------------------------------------------
# 1. Alembic migration upgrade from populated 0001_baseline
# ---------------------------------------------------------------------------

class TestMigration0002Upgrade:
    def test_populated_0001_baseline_upgrades_cleanly_to_head(self, tmp_path):
        db_path = tmp_path / "populated_v110.db"
        res = run_flask_db(["upgrade", "0001_baseline"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr

        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO users (id, username, email, password_hash, role, created_at) "
                "VALUES (1, 'admin', 'admin@example.com', 'hash', 'admin', '2026-01-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO categories (id, name) VALUES (1, 'Security')"
            )
            # Two projects whose acronyms collide ("AB") to test deduplication
            conn.execute(
                "INSERT INTO projects (id, name, description, created_at) "
                "VALUES (1, 'Alpha Beta', 'First', '2026-01-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO projects (id, name, description, created_at) "
                "VALUES (2, 'Alpha Bravo', 'Second', '2026-01-01 00:00:00')"
            )
            # Populate requirements with all legacy v1.1.0 statuses + unassigned project
            legacy_reqs = [
                (1, "Req Active", "Desc 1", 1, 1, "High", "Active", 1),
                (2, "Req Deprecated", "Desc 2", 1, 1, "Low", "Deprecated", 1),
                (3, "Req Draft", "Desc 3", 1, 2, "Medium", "Draft", 1),
                (4, "Req In Review", "Desc 4", 1, 2, "Medium", "In Review", 1),
                (5, "Req Unassigned", "Desc 5", None, None, "Critical", "Approved", 1),
            ]
            for rid, title, desc, cid, pid, prio, status, aid in legacy_reqs:
                conn.execute(
                    "INSERT INTO requirements "
                    "(id, title, description, category_id, project_id, priority, status, author_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-01-02 00:00:00', '2026-01-02 00:00:00')",
                    (rid, title, desc, cid, pid, prio, status, aid),
                )
            conn.commit()
        finally:
            conn.close()

        # Upgrade to head (0002_rm_core_v120) and verify schema matches models
        res = run_flask_db(["upgrade"], db_path)
        assert res.returncode == 0, res.stdout + res.stderr
        res_check = run_flask_db(["check"], db_path)
        assert res_check.returncode == 0, res_check.stdout + res_check.stderr

        conn = sqlite3.connect(db_path)
        try:
            proj_rows = conn.execute(
                "SELECT id, key, next_req_seq FROM projects ORDER BY id"
            ).fetchall()
            assert proj_rows == [
                (1, "AB", 3),
                (2, "AB2", 3),
            ]

            req_rows = conn.execute(
                "SELECT id, req_key, status, revision_number, is_deleted FROM requirements ORDER BY id"
            ).fetchall()
            assert req_rows == [
                (1, "AB-REQ-0001", "Approved", 1, 0),
                (2, "AB-REQ-0002", "Obsolete", 1, 0),
                (3, "AB2-REQ-0001", "Draft", 1, 0),
                (4, "AB2-REQ-0002", "In Review", 1, 0),
                (5, "GEN-REQ-0001", "Approved", 1, 0),
            ]

            rev_rows = conn.execute(
                "SELECT requirement_id, revision_number, action, status FROM requirement_revisions ORDER BY requirement_id"
            ).fetchall()
            assert rev_rows == [
                (1, 1, "migrated", "Approved"),
                (2, 1, "migrated", "Obsolete"),
                (3, 1, "migrated", "Draft"),
                (4, 1, "migrated", "In Review"),
                (5, 1, "migrated", "Approved"),
            ]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 2. Stable Human-Readable IDs, Search, Sort, and CSV Export
# ---------------------------------------------------------------------------

class TestStableIdsSearchSort(Base):
    def test_project_key_validation_and_lock(self):
        admin = self.as_user("admin", ADMIN_PASSWORD)
        # Invalid key rejected
        resp = admin.post(
            "/project/new",
            data={"name": "Bad Key Proj", "key": "bad-key!"},
            follow_redirects=True,
        )
        assert "2-12 uppercase letters or digits" in resp.get_data(as_text=True)

        # Valid key normalized to uppercase
        resp = admin.post("/project/new", data={"name": "Core Platform", "key": "core"})
        assert resp.status_code == 302
        with self.app.app_context():
            proj = Project.query.filter_by(name="Core Platform").first()
            assert proj.key == "CORE"
            pid = proj.id

        # Key can be edited while project has 0 requirements
        resp = admin.post(
            f"/project/{pid}/edit",
            data={"name": "Core Platform", "key": "PLAT", "description": ""},
        )
        assert resp.status_code == 302
        with self.app.app_context():
            assert db.session.get(Project, pid).key == "PLAT"

        # Add a requirement -> key is now locked
        self.db.add_requirement("First", author="admin", project_id=pid)
        resp = admin.post(
            f"/project/{pid}/edit",
            data={"name": "Core Platform", "key": "NEWK", "description": ""},
            follow_redirects=True,
        )
        assert "cannot be changed once requirements exist" in resp.get_data(as_text=True)
        with self.app.app_context():
            assert db.session.get(Project, pid).key == "PLAT"

    def test_monotonic_req_keys_immutability_search_and_sort(self):
        pid, _ = self.add_project("Safety System", key="SAFE")
        pid2, _ = self.add_project("Other System", key="OTH")
        alice = self.as_user("alice")

        resp1 = alice.post(
            "/requirement/new",
            data={"title": "Bravo Req", "priority": "Low", "status": "Draft", "project_id": pid},
        )
        assert resp1.status_code == 302
        resp2 = alice.post(
            "/requirement/new",
            data={"title": "Alpha Req", "priority": "Critical", "status": "Draft", "project_id": pid},
        )
        assert resp2.status_code == 302

        with self.app.app_context():
            reqs = Requirement.query.order_by(Requirement.id.asc()).all()
            assert [r.req_key for r in reqs] == ["SAFE-REQ-0001", "SAFE-REQ-0002"]
            r1_id = reqs[0].id

        # Editing title preserves req_key; attempting to change project_id is rejected
        resp = alice.post(
            f"/requirement/{r1_id}/edit",
            data={"title": "Bravo Updated", "priority": "High", "project_id": pid2},
        )
        assert resp.status_code == 400
        resp = alice.post(
            f"/requirement/{r1_id}/edit",
            data={"title": "Bravo Updated", "priority": "High"},
        )
        assert resp.status_code == 302
        with self.app.app_context():
            assert db.session.get(Requirement, r1_id).req_key == "SAFE-REQ-0001"

        # Search by req_key
        html = alice.get("/", query_string={"q": "SAFE-REQ-0002"}).get_data(as_text=True)
        assert "SAFE-REQ-0002" in html
        assert "SAFE-REQ-0001" not in html

        # Sort by title asc vs desc
        html_asc = alice.get("/", query_string={"sort": "title", "dir": "asc"}).get_data(as_text=True)
        assert html_asc.index("Alpha Req") < html_asc.index("Bravo Updated")
        html_desc = alice.get("/", query_string={"sort": "title", "dir": "desc"}).get_data(as_text=True)
        assert html_desc.index("Bravo Updated") < html_desc.index("Alpha Req")

    def test_csv_export_includes_rm_columns(self):
        pid, _ = self.add_project("Export Proj", key="EXP")
        parent_id = self.db.add_requirement("Parent", author="admin", project_id=pid)
        child_id = self.db.add_requirement(
            "Child", author="admin", project_id=pid, parent_id=parent_id
        )
        admin = self.as_user("admin", ADMIN_PASSWORD)
        rows = list(csv.reader(io.StringIO(admin.get("/export").get_data(as_text=True))))
        assert rows[0] == [
            "Req Key",
            "ID",
            "Title",
            "Description",
            "Project",
            "Category",
            "Priority",
            "Status",
            "Author",
            "Parent Req Key",
            "Revision",
            "Approved By",
            "Suspect Links",
            "Created",
            "Updated",
        ]
        child_row = [r for r in rows[1:] if r[2] == "Child"][0]
        assert child_row[0] == "EXP-REQ-0002"
        assert child_row[9] == "EXP-REQ-0001"
        assert child_row[10] == "1"


# ---------------------------------------------------------------------------
# 3. Revision History, XSS-Safe Diff, and Soft Delete / Restore
# ---------------------------------------------------------------------------

class TestRevisionsDiffSoftDelete(Base):
    def test_revision_lifecycle_diff_and_xss_escaping(self):
        pid, _ = self.add_project("Audit Proj", key="AUD")
        alice = self.as_user("alice")

        alice.post(
            "/requirement/new",
            data={
                "title": "Initial Title",
                "description": "Line 1\nLine 2",
                "priority": "Medium",
                "status": "Draft",
                "project_id": pid,
                "change_rationale": "Initial draft",
            },
        )
        with self.app.app_context():
            req = Requirement.query.first()
            rid = req.id
            assert req.revision_number == 1

        # Edit with XSS payload in title/description/rationale
        xss_payload = "<script>alert('xss')</script>"
        alice.post(
            f"/requirement/{rid}/edit",
            data={
                "title": f"Updated {xss_payload}",
                "description": f"Line 1\n{xss_payload}\nLine 3",
                "priority": "High",
                "change_rationale": f"Reason {xss_payload}",
            },
        )
        with self.app.app_context():
            revs = (
                RequirementRevision.query.filter_by(requirement_id=rid)
                .order_by(RequirementRevision.revision_number.asc())
                .all()
            )
            assert [r.revision_number for r in revs] == [1, 2]
            assert [r.action for r in revs] == ["created", "updated"]

        # History & diff pages escape HTML cleanly
        hist_html = alice.get(f"/requirement/{rid}/history").get_data(as_text=True)
        assert xss_payload not in hist_html
        assert "&lt;script&gt;alert" in hist_html

        diff_html = alice.get(
            f"/requirement/{rid}/diff", query_string={"from_rev": 1, "to_rev": 2}
        ).get_data(as_text=True)
        assert xss_payload not in diff_html
        assert "&lt;script&gt;alert" in diff_html
        assert "Line 2" in diff_html
        assert "Line 3" in diff_html

    def test_soft_delete_and_restore_audit(self):
        pid, _ = self.add_project("Trash Proj", key="TRSH")
        alice = self.as_user("alice")
        bob = self.as_user("bob")

        alice.post(
            "/requirement/new",
            data={"title": "Keep History", "priority": "Low", "status": "Draft", "project_id": pid},
        )
        with self.app.app_context():
            rid = Requirement.query.first().id

        # Bob cannot delete Alice's requirement
        assert bob.post(f"/requirement/{rid}/delete").status_code == 403

        # Alice soft-deletes it
        assert (
            alice.post(
                f"/requirement/{rid}/delete",
                data={"change_rationale": "Superseded"},
            ).status_code
            == 302
        )
        # Hidden from normal list & export
        assert "Keep History" not in alice.get("/").get_data(as_text=True)
        assert "Keep History" not in alice.get("/export").get_data(as_text=True)
        # Visible in Trash for Alice, hidden in Trash for Bob
        assert "Keep History" in alice.get("/requirements/trash").get_data(as_text=True)
        assert "Keep History" not in bob.get("/requirements/trash").get_data(as_text=True)

        # Bob cannot restore it
        assert bob.post(f"/requirement/{rid}/restore").status_code == 403

        # Alice restores it
        assert alice.post(f"/requirement/{rid}/restore").status_code == 302
        assert "Keep History" in alice.get("/").get_data(as_text=True)
        with self.app.app_context():
            revs = (
                RequirementRevision.query.filter_by(requirement_id=rid)
                .order_by(RequirementRevision.revision_number.asc())
                .all()
            )
            assert [r.action for r in revs] == ["created", "deleted", "restored"]


# ---------------------------------------------------------------------------
# 4. Enforced Approval Workflow & Approved-Edit Auto-Reset
# ---------------------------------------------------------------------------

class TestApprovalWorkflow(Base):
    def test_creation_rejects_approved_rejected_obsolete(self):
        admin = self.as_user("admin", ADMIN_PASSWORD)
        for bad_status in ("Approved", "Rejected", "Obsolete"):
            resp = admin.post(
                "/requirement/new",
                data={"title": "Skip Flow", "priority": "High", "status": bad_status},
            )
            assert resp.status_code == 400, bad_status

    def test_state_machine_transitions_and_roles(self):
        alice = self.as_user("alice")
        bob = self.as_user("bob")
        admin = self.as_user("admin", ADMIN_PASSWORD)

        rid = self.db.add_requirement("Workflow Req", author="alice", status="Draft")

        # Invalid jump Draft -> Approved blocked (flash error, stays Draft)
        admin.post(f"/requirement/{rid}/transition", data={"target_status": "Approved"})
        with self.app.app_context():
            assert db.session.get(Requirement, rid).status == "Draft"

        # Unrelated user Bob cannot submit Alice's Draft
        assert (
            bob.post(
                f"/requirement/{rid}/transition", data={"target_status": "In Review"}
            ).status_code
            == 403
        )

        # Author submits Draft -> In Review
        assert (
            alice.post(
                f"/requirement/{rid}/transition",
                data={"target_status": "In Review", "change_rationale": "Ready"},
            ).status_code
            == 302
        )
        with self.app.app_context():
            assert db.session.get(Requirement, rid).status == "In Review"

        # Author CANNOT self-approve or reject (403)
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Approved"}
            ).status_code
            == 403
        )
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Rejected"}
            ).status_code
            == 403
        )

        # Admin rejects -> author reworks to Draft -> resubmits -> Admin approves
        assert (
            admin.post(
                f"/requirement/{rid}/transition", data={"target_status": "Rejected"}
            ).status_code
            == 302
        )
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Obsolete"}
            ).status_code
            == 403
        )
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Draft"}
            ).status_code
            == 302
        )
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "In Review"}
            ).status_code
            == 302
        )
        assert (
            admin.post(
                f"/requirement/{rid}/transition", data={"target_status": "Approved"}
            ).status_code
            == 302
        )
        with self.app.app_context():
            req = db.session.get(Requirement, rid)
            assert req.status == "Approved"
            assert req.approved_by_id == self.ids["admin"]
            assert req.approved_at is not None

        # Non-admin cannot obsolete Approved
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Obsolete"}
            ).status_code
            == 403
        )
        # Admin can obsolete and reopen
        assert (
            admin.post(
                f"/requirement/{rid}/transition", data={"target_status": "Obsolete"}
            ).status_code
            == 302
        )
        assert (
            alice.post(
                f"/requirement/{rid}/transition", data={"target_status": "Draft"}
            ).status_code
            == 403
        )
        assert (
            admin.post(
                f"/requirement/{rid}/transition", data={"target_status": "Draft"}
            ).status_code
            == 302
        )
        with self.app.app_context():
            req = db.session.get(Requirement, rid)
            assert req.status == "Draft"
            assert req.approved_by_id is None

    def test_editing_approved_requirement_resets_to_draft(self):
        alice = self.as_user("alice")
        admin = self.as_user("admin", ADMIN_PASSWORD)
        rid = self.db.add_requirement("Locked Req", author="alice", status="In Review")
        admin.post(f"/requirement/{rid}/transition", data={"target_status": "Approved"})

        resp = alice.post(
            f"/requirement/{rid}/edit",
            data={"title": "Modified Locked Req", "priority": "Medium"},
            follow_redirects=True,
        )
        assert "automatically moved back to Draft" in resp.get_data(as_text=True)
        with self.app.app_context():
            req = db.session.get(Requirement, rid)
            assert req.status == "Draft"
            assert req.approved_by_id is None
            assert req.approved_at is None
            latest = req.revisions.first()
            assert latest.action == "updated"
            assert latest.status == "Draft"


# ---------------------------------------------------------------------------
# 5. Hierarchy, Cycle Prevention, Traceability, and Suspect Links
# ---------------------------------------------------------------------------

class TestHierarchyAndTraceability(Base):
    def test_hierarchy_same_project_cycle_prevention_and_tree(self):
        p1, _ = self.add_project("Proj One", key="PONE")
        p2, _ = self.add_project("Proj Two", key="PTWO")
        admin = self.as_user("admin", ADMIN_PASSWORD)

        a = self.db.add_requirement("Node A", author="admin", project_id=p1)
        b = self.db.add_requirement("Node B", author="admin", project_id=p1, parent_id=a)
        c = self.db.add_requirement("Node C", author="admin", project_id=p1, parent_id=b)
        other = self.db.add_requirement("Other Proj", author="admin", project_id=p2)

        # Self-parent rejected
        assert (
            admin.post(
                f"/requirement/{a}/edit",
                data={"title": "Node A", "priority": "Medium", "parent_id": a},
            ).status_code
            == 400
        )
        # 3-node cycle A -> C (since C -> B -> A) rejected
        resp = admin.post(
            f"/requirement/{a}/edit",
            data={"title": "Node A", "priority": "Medium", "parent_id": c},
        )
        assert resp.status_code == 400
        assert "circular hierarchy" in resp.get_data(as_text=True)

        # Cross-project parent rejected
        resp = admin.post(
            f"/requirement/{a}/edit",
            data={"title": "Node A", "priority": "Medium", "parent_id": other},
        )
        assert resp.status_code == 400
        assert "same project" in resp.get_data(as_text=True)

        # Tree view renders A -> B -> C in order
        tree_html = admin.get(f"/project/{p1}/tree").get_data(as_text=True)
        assert tree_html.index("Node A") < tree_html.index("Node B") < tree_html.index("Node C")

    def test_typed_links_suspect_propagation_and_clearing(self):
        p1, _ = self.add_project("Trace Proj", key="TRC")
        alice = self.as_user("alice")
        bob = self.as_user("bob")

        src = self.db.add_requirement("System Req", author="alice", project_id=p1, description="v1")
        tgt = self.db.add_requirement("Subsys Req", author="alice", project_id=p1, description="v1")

        # Self-link rejected
        resp = alice.post(
            f"/requirement/{src}/links",
            data={"target_id": src, "link_type": "refines"},
            follow_redirects=True,
        )
        assert "cannot link to itself" in resp.get_data(as_text=True)

        # Invalid link type rejected
        resp = alice.post(
            f"/requirement/{src}/links",
            data={"target_id": tgt, "link_type": "bogus"},
            follow_redirects=True,
        )
        assert "Invalid link type" in resp.get_data(as_text=True)

        # Valid link succeeds
        assert (
            alice.post(
                f"/requirement/{src}/links",
                data={"target_id": tgt, "link_type": "derives_from"},
            ).status_code
            == 302
        )
        # Duplicate rejected
        resp = alice.post(
            f"/requirement/{src}/links",
            data={"target_id": tgt, "link_type": "derives_from"},
            follow_redirects=True,
        )
        assert "already exists" in resp.get_data(as_text=True)

        # Priority-only edit does NOT mark link suspect
        alice.post(
            f"/requirement/{src}/edit",
            data={"title": "System Req", "description": "v1", "priority": "Critical"},
        )
        with self.app.app_context():
            link = RequirementLink.query.first()
            assert link.is_suspect is False
            link_id = link.id

        # Content change on target flags connected link as suspect!
        alice.post(
            f"/requirement/{tgt}/edit",
            data={"title": "Subsys Req", "description": "v2 changed", "priority": "Medium"},
        )
        with self.app.app_context():
            link = db.session.get(RequirementLink, link_id)
            assert link.is_suspect is True
            assert "TRC-REQ-0002" in link.suspect_reason

        # Suspect Links review page and ?suspect=1 filter show it
        assert "TRC-REQ-0001" in alice.get("/links/suspect").get_data(as_text=True)
        assert "TRC-REQ-0001" in alice.get("/", query_string={"suspect": "1"}).get_data(as_text=True)

        # Unrelated user Bob cannot clear suspect or delete link
        assert bob.post(f"/link/{link_id}/clear-suspect").status_code == 403
        assert bob.post(f"/link/{link_id}/delete").status_code == 403

        # Alice clears suspect flag
        assert alice.post(f"/link/{link_id}/clear-suspect").status_code == 302
        with self.app.app_context():
            link = db.session.get(RequirementLink, link_id)
            assert link.is_suspect is False
            assert link.cleared_by_id == self.ids["alice"]
            assert link.cleared_at is not None

        # Alice deletes link
        assert alice.post(f"/link/{link_id}/delete").status_code == 302
        with self.app.app_context():
            assert RequirementLink.query.count() == 0


# ---------------------------------------------------------------------------
# 6. CSRF Enforcement on All New v1.2.0 POST Routes
# ---------------------------------------------------------------------------

class TestNewRoutesCsrf:
    def test_all_v120_post_routes_require_csrf(self):
        app = make_app(csrf=True)
        ids = seed_users(app)
        info = DbInfo(app, ids)
        r1 = info.add_requirement("R1", author="admin")
        r2 = info.add_requirement("R2", author="admin")
        with app.app_context():
            link = RequirementLink(
                source_id=r1, target_id=r2, link_type="depends_on", is_suspect=True
            )
            db.session.add(link)
            db.session.commit()
            link_id = link.id

        client = CsrfClient(app.test_client())
        client.refresh_token("/login")
        assert client.post("/login", data={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 302

        for path, data in [
            (f"/requirement/{r1}/transition", {"target_status": "In Review"}),
            (f"/requirement/{r1}/restore", {}),
            (f"/requirement/{r1}/links", {"target_id": r2, "link_type": "refines"}),
            (f"/link/{link_id}/clear-suspect", {}),
            (f"/link/{link_id}/delete", {}),
        ]:
            assert client.post(path, data=data, csrf=False).status_code == 400, path

        drop(app)


# ---------------------------------------------------------------------------
# 7. Pure rm.py unit tests
# ---------------------------------------------------------------------------

class TestRmHelpers:
    def test_derive_project_key_deduplicates_and_avoids_gen(self):
        from rm import derive_project_key

        used = set()
        k1 = derive_project_key("General", used)
        assert k1 != "GEN"
        used.add(k1)
        k2 = derive_project_key("Alpha Beta", used)
        assert k2 == "AB"
        used.add(k2)
        k3 = derive_project_key("Alpha Bravo", used)
        assert k3 == "AB2"

    def test_map_legacy_status(self):
        from rm import map_legacy_status

        assert map_legacy_status("Active") == "Approved"
        assert map_legacy_status("Deprecated") == "Obsolete"
        assert map_legacy_status("Draft") == "Draft"
        assert map_legacy_status("In Review") == "In Review"
        assert map_legacy_status("Approved") == "Approved"
        assert map_legacy_status("Unknown") == "Draft"
        assert map_legacy_status(None) == "Draft"

    def test_would_create_cycle_unit(self):
        from rm import would_create_cycle

        lookup = {1: None, 2: 1, 3: 2}
        assert would_create_cycle(1, 1, lookup) is True
        assert would_create_cycle(1, 3, lookup) is True
        assert would_create_cycle(3, 1, lookup) is False
        assert would_create_cycle(4, 3, lookup) is False
