"""Tests for the /api/v1 JSON API (v1.3.0)."""

import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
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

from app import ApiToken
import apitokens


class ApiBase:
    def setup_method(self):
        self.app = make_app()
        self.ids = seed_users(self.app)
        self.client = self.app.test_client()
        self.admin = self.token("admin", "full")
        self.alice = self.token("alice", "full")
        self.bob = self.token("bob", "full")
        self.alice_read = self.token("alice", "read")

    def teardown_method(self):
        drop(self.app)

    def token(self, user, scope):
        with self.app.app_context():
            raw, _row = apitokens.create_token(db, ApiToken, self.ids[user], f"{user}-{scope}", scope)
        return {"Authorization": f"Bearer {raw}"}

    def project(self, name="Demo Project", key="DEMO", headers=None):
        resp = self.client.post(
            "/api/v1/projects", json={"name": name, "key": key}, headers=headers or self.admin
        )
        assert resp.status_code == 201, resp.get_json()
        return resp.get_json()

    def req(self, title="Requirement", headers=None, **fields):
        body = {"title": title, **fields}
        resp = self.client.post("/api/v1/requirements", json=body, headers=headers or self.alice)
        assert resp.status_code == 201, resp.get_json()
        return resp.get_json()

    def transition(self, ref, target, headers):
        return self.client.post(
            f"/api/v1/requirements/{ref}/transition",
            json={"target_status": target},
            headers=headers,
        )


class TestProjects(ApiBase):
    def test_create_get_list(self):
        p = self.project()
        assert p["key"] == "DEMO"
        assert p["key_locked"] is False
        got = self.client.get(f"/api/v1/projects/{p['id']}", headers=self.alice_read)
        assert got.status_code == 200 and got.get_json()["name"] == "Demo Project"
        by_key = self.client.get("/api/v1/projects/demo", headers=self.alice_read)
        assert by_key.get_json()["id"] == p["id"]
        listing = self.client.get("/api/v1/projects", headers=self.alice_read).get_json()
        assert listing["total"] == 1
        assert listing["items"][0]["requirement_count"] == 0

    def test_key_derived_from_name(self):
        resp = self.client.post("/api/v1/projects", json={"name": "Payment Gateway"}, headers=self.alice)
        assert resp.status_code == 201
        assert resp.get_json()["key"] == "PG"
        assert resp.headers["Location"].startswith("/api/v1/projects/")

    def test_create_validation_and_conflicts(self):
        self.project()
        assert self.client.post("/api/v1/projects", json={}, headers=self.admin).status_code == 422
        assert self.client.post("/api/v1/projects", json={"name": "Bad", "key": "!"}, headers=self.admin).status_code == 422
        assert self.client.post("/api/v1/projects", json={"name": "Demo Project"}, headers=self.admin).status_code == 409
        assert self.client.post("/api/v1/projects", json={"name": "Other", "key": "demo"}, headers=self.admin).status_code == 409
        bad = self.client.post("/api/v1/projects", data="not json", headers=self.admin)
        assert bad.status_code in (400, 415)
        unknown = self.client.post("/api/v1/projects", json={"name": "U", "bogus": 1}, headers=self.admin)
        assert unknown.status_code == 400

    def test_update_admin_only_and_key_lock(self):
        p = self.project()
        url = f"/api/v1/projects/{p['id']}"
        assert self.client.patch(url, json={"name": "Nope"}, headers=self.alice).status_code == 403
        ok = self.client.patch(url, json={"name": "Renamed", "key": "REN", "description": "d"}, headers=self.admin)
        assert ok.status_code == 200
        assert ok.get_json()["key"] == "REN"
        assert ok.get_json()["description"] == "d"
        self.req(project_id=p["id"])
        locked = self.client.patch(url, json={"key": "OTHER"}, headers=self.admin)
        assert locked.status_code == 422
        assert self.client.get(url, headers=self.admin).get_json()["key_locked"] is True

    def test_delete_rules(self):
        p = self.project()
        url = f"/api/v1/projects/{p['id']}"
        assert self.client.delete(url, headers=self.alice).status_code == 403
        r = self.req(project_id=p["id"])
        assert self.client.delete(url, headers=self.admin).status_code == 409
        # Soft-deleted requirements still belong to the project.
        assert self.client.delete(f"/api/v1/requirements/{r['id']}", headers=self.alice).status_code == 200
        assert self.client.delete(url, headers=self.admin).status_code == 409
        empty = self.project(name="Empty", key="EMPTY")
        assert self.client.delete(f"/api/v1/projects/{empty['id']}", headers=self.admin).status_code == 204
        assert self.client.get(f"/api/v1/projects/{empty['id']}", headers=self.admin).status_code == 404

    def test_tree(self):
        p = self.project()
        root = self.req("Root", project_id=p["id"])
        child = self.req("Child", project_id=p["id"], parent_id=root["id"])
        grand = self.req("Grandchild", project_id=p["id"], parent=child["req_key"])
        gone = self.req("Deleted", project_id=p["id"])
        self.client.delete(f"/api/v1/requirements/{gone['id']}", headers=self.alice)
        tree = self.client.get("/api/v1/projects/DEMO/tree", headers=self.alice_read).get_json()
        assert [(i["req_key"], i["depth"]) for i in tree["items"]] == [
            (root["req_key"], 0),
            (child["req_key"], 1),
            (grand["req_key"], 2),
        ]
        assert tree["project"]["key"] == "DEMO"


class TestRequirementsCreateAndRead(ApiBase):
    def test_create_assigns_stable_keys_and_initial_revision(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        b = self.req("B", project="DEMO")
        u = self.req("Unassigned")
        assert (a["req_key"], b["req_key"], u["req_key"]) == ("DEMO-REQ-0001", "DEMO-REQ-0002", "GEN-REQ-0001")
        assert a["status"] == "Draft" and a["priority"] == "Medium"
        assert a["author"]["username"] == "alice"
        assert a["revision_number"] == 1 and a["revision_count"] == 1
        with self.app.app_context():
            revs = RequirementRevision.query.filter_by(requirement_id=a["id"]).all()
            assert [r.action for r in revs] == ["created"]

    def test_create_validation(self):
        assert self.client.post("/api/v1/requirements", json={"title": ""}, headers=self.alice).status_code == 422
        assert self.client.post("/api/v1/requirements", json={"title": "x" * 201}, headers=self.alice).status_code == 422
        assert self.client.post("/api/v1/requirements", json={"title": "x", "priority": "Urgent"}, headers=self.alice).status_code == 422
        for status in ("Approved", "Rejected", "Obsolete"):
            resp = self.client.post("/api/v1/requirements", json={"title": "x", "status": status}, headers=self.alice)
            assert resp.status_code == 422
        assert self.client.post("/api/v1/requirements", json={"title": "x", "project_id": 999}, headers=self.alice).status_code == 422
        assert self.client.post("/api/v1/requirements", json={"title": "x", "category_id": 999}, headers=self.alice).status_code == 422
        assert self.client.post("/api/v1/requirements", json=[1], headers=self.alice).status_code == 400
        resp = self.client.post("/api/v1/requirements", json={"title": "x"}, headers=self.alice_read)
        assert resp.status_code == 403

    def test_parent_must_be_same_project(self):
        p1 = self.project()
        p2 = self.project(name="Second", key="SEC")
        parent = self.req("P", project_id=p1["id"])
        resp = self.client.post(
            "/api/v1/requirements",
            json={"title": "C", "project_id": p2["id"], "parent_id": parent["id"]},
            headers=self.alice,
        )
        assert resp.status_code == 422

    def test_get_by_id_and_key(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        for ref in (str(a["id"]), a["req_key"], a["req_key"].lower()):
            resp = self.client.get(f"/api/v1/requirements/{ref}", headers=self.bob)
            assert resp.status_code == 200
            data = resp.get_json()
            assert data["id"] == a["id"]
            assert data["can_manage"] is False
            assert [t["target"] for t in data["allowed_transitions"]] == []
        assert self.client.get("/api/v1/requirements/NOPE-REQ-0001", headers=self.bob).status_code == 404
        assert self.client.get("/api/v1/requirements/9999", headers=self.bob).status_code == 404

    def test_list_filters_sorting_pagination(self):
        p = self.project()
        a = self.req("Alpha safety", project_id=p["id"], priority="High")
        b = self.req("Beta", project_id=p["id"], parent_id=a["id"])
        c = self.req("Gamma", headers=self.bob)
        d = self.req("Delta deleted", project_id=p["id"], headers=self.bob)
        self.client.delete(f"/api/v1/requirements/{d['id']}", headers=self.bob)
        self.transition(a["id"], "In Review", self.alice)

        def keys(query, headers=None):
            resp = self.client.get("/api/v1/requirements" + query, headers=headers or self.alice_read)
            assert resp.status_code == 200, resp.get_json()
            return [i["req_key"] for i in resp.get_json()["items"]]

        assert set(keys("")) == {a["req_key"], b["req_key"], c["req_key"]}
        assert keys("?project=DEMO") == [a["req_key"], b["req_key"]] or set(keys("?project=DEMO")) == {a["req_key"], b["req_key"]}
        assert keys("?status=In Review") == [a["req_key"]]
        assert keys("?priority=High") == [a["req_key"]]
        assert keys("?q=safety") == [a["req_key"]]
        assert keys("?q=DEMO-REQ-0002") == [b["req_key"]]
        assert keys(f"?parent={a['req_key']}") == [b["req_key"]]
        assert c["req_key"] in keys("?parent=none")
        assert keys("?author=bob") == [c["req_key"]]
        assert keys("?sort=req_key&dir=asc") == sorted([a["req_key"], b["req_key"], c["req_key"]])
        page = self.client.get("/api/v1/requirements?per_page=2&page=2", headers=self.alice).get_json()
        assert page["total"] == 3 and page["pages"] == 2 and len(page["items"]) == 1
        # include_deleted: bob sees his own deleted requirement, alice does not.
        assert d["req_key"] in keys("?include_deleted=true", self.bob)
        assert d["req_key"] not in keys("?include_deleted=true", self.alice)
        assert d["req_key"] in keys("?include_deleted=true", self.admin)
        assert keys("?deleted=true", self.bob) == [d["req_key"]]
        for bad in ("?status=Nope", "?priority=Nope", "?sort=bogus", "?dir=sideways", "?page=0", "?per_page=999"):
            assert self.client.get("/api/v1/requirements" + bad, headers=self.alice).status_code == 400


class TestRequirementsUpdateMove(ApiBase):
    def test_update_records_revision_and_flags_suspect(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        b = self.req("B", project_id=p["id"])
        link = self.client.post(
            f"/api/v1/requirements/{b['id']}/links",
            json={"target_id": a["id"], "link_type": "derives_from"},
            headers=self.alice,
        )
        assert link.status_code == 201
        resp = self.client.patch(
            f"/api/v1/requirements/{a['req_key']}",
            json={"title": "A changed", "change_rationale": "clarify"},
            headers=self.alice,
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["title"] == "A changed"
        assert data["revision_number"] == 2
        assert data["suspect_link_count"] == 1
        revs = self.client.get(f"/api/v1/requirements/{a['id']}/revisions", headers=self.alice).get_json()
        assert revs["items"][0]["change_rationale"] == "clarify"
        assert revs["items"][0]["action"] == "updated"

    def test_update_permissions_and_rules(self):
        p = self.project()
        other = self.project(name="Other", key="OTH")
        a = self.req("A", project_id=p["id"])
        url = f"/api/v1/requirements/{a['id']}"
        assert self.client.patch(url, json={"title": "Bob"}, headers=self.bob).status_code == 403
        assert self.client.patch(url, json={"title": "Admin"}, headers=self.admin).status_code == 200
        assert self.client.patch(url, json={"project_id": other["id"]}, headers=self.alice).status_code == 422
        assert self.client.patch(url, json={"title": ""}, headers=self.alice).status_code == 422
        self.client.delete(url, headers=self.alice)
        assert self.client.patch(url, json={"title": "Deleted"}, headers=self.alice).status_code == 409

    def test_editing_approved_returns_to_draft(self):
        a = self.req("A")
        assert self.transition(a["id"], "In Review", self.alice).status_code == 200
        assert self.transition(a["id"], "Approved", self.admin).status_code == 200
        resp = self.client.patch(f"/api/v1/requirements/{a['id']}", json={"priority": "High"}, headers=self.alice)
        data = resp.get_json()
        assert data["status"] == "Draft"
        assert data["approved_by"] is None
        assert any("Draft" in w for w in data["warnings"])

    def test_move_reparent_reorder_and_cycles(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        b = self.req("B", project_id=p["id"])
        c = self.req("C", project_id=p["id"], parent_id=b["id"])
        moved = self.client.post(
            f"/api/v1/requirements/{b['id']}/move",
            json={"parent_id": a["id"], "sort_order": 5},
            headers=self.alice,
        )
        assert moved.status_code == 200
        assert moved.get_json()["parent_key"] == a["req_key"]
        assert moved.get_json()["sort_order"] == 5
        assert moved.get_json()["revision_number"] == 2
        cycle = self.client.post(
            f"/api/v1/requirements/{a['id']}/move", json={"parent": c["req_key"]}, headers=self.alice
        )
        assert cycle.status_code == 422
        self_parent = self.client.post(
            f"/api/v1/requirements/{a['id']}/move", json={"parent_id": a["id"]}, headers=self.alice
        )
        assert self_parent.status_code == 422
        root = self.client.post(
            f"/api/v1/requirements/{b['id']}/move", json={"parent_id": None}, headers=self.alice
        )
        assert root.status_code == 200 and root.get_json()["parent_id"] is None
        assert self.client.post(f"/api/v1/requirements/{b['id']}/move", json={}, headers=self.alice).status_code == 422
        assert self.client.post(
            f"/api/v1/requirements/{b['id']}/move", json={"sort_order": 1}, headers=self.bob
        ).status_code == 403

    def test_children_listed_in_detail(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        b = self.req("B", project_id=p["id"], parent_id=a["id"])
        detail = self.client.get(f"/api/v1/requirements/{a['id']}", headers=self.alice).get_json()
        assert [c["req_key"] for c in detail["children"]] == [b["req_key"]]


class TestWorkflow(ApiBase):
    def test_happy_path_approval(self):
        a = self.req("A")
        r = self.transition(a["id"], "In Review", self.alice)
        assert r.status_code == 200 and r.get_json()["status"] == "In Review"
        r = self.transition(a["id"], "Approved", self.admin)
        data = r.get_json()
        assert r.status_code == 200 and data["status"] == "Approved"
        assert data["approved_by"]["username"] == "admin"
        assert data["approved_at"] is not None
        revs = self.client.get(f"/api/v1/requirements/{a['id']}/revisions", headers=self.alice).get_json()
        assert revs["items"][0]["action"] == "status_changed"
        assert revs["items"][0]["change_rationale"] == "In Review -> Approved"

    def test_roles_and_invalid_transitions(self):
        a = self.req("A")  # authored by alice
        assert self.transition(a["id"], "In Review", self.bob).status_code == 403
        assert self.transition(a["id"], "Approved", self.admin).status_code == 400
        assert self.transition(a["id"], "Bogus", self.admin).status_code == 400
        assert self.transition(a["id"], "Draft", self.admin).status_code == 400
        self.transition(a["id"], "In Review", self.alice)
        assert self.transition(a["id"], "Approved", self.alice).status_code == 403
        assert self.transition(a["id"], "Rejected", self.bob).status_code == 403
        missing = self.client.post(f"/api/v1/requirements/{a['id']}/transition", json={}, headers=self.admin)
        assert missing.status_code == 422

    def test_allowed_transitions_endpoint(self):
        a = self.req("A")
        data = self.client.get(f"/api/v1/requirements/{a['id']}/transitions", headers=self.alice).get_json()
        assert {t["target"] for t in data["allowed_transitions"]} == {"In Review", "Obsolete"}
        bob = self.client.get(f"/api/v1/requirements/{a['id']}/transitions", headers=self.bob).get_json()
        assert bob["allowed_transitions"] == []

    def test_status_change_via_patch(self):
        a = self.req("A")
        ok = self.client.patch(f"/api/v1/requirements/{a['id']}", json={"status": "In Review"}, headers=self.alice)
        assert ok.status_code == 200 and ok.get_json()["status"] == "In Review"
        denied = self.client.patch(f"/api/v1/requirements/{a['id']}", json={"status": "Approved"}, headers=self.alice)
        assert denied.status_code == 403

    def test_deleted_requirement_cannot_transition(self):
        a = self.req("A")
        self.client.delete(f"/api/v1/requirements/{a['id']}", headers=self.alice)
        assert self.transition(a["id"], "In Review", self.alice).status_code == 409


class TestSoftDeleteRestore(ApiBase):
    def test_delete_restore_and_trash_visibility(self):
        a = self.req("Alice req")
        b = self.req("Bob req", headers=self.bob)
        url = f"/api/v1/requirements/{a['id']}"
        assert self.client.delete(url, headers=self.bob).status_code == 403
        resp = self.client.delete(url, headers=self.alice, json={"change_rationale": "obsolete idea"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["is_deleted"] is True
        assert data["deleted_by"]["username"] == "alice"
        assert data["revision_number"] == 2
        assert self.client.delete(url, headers=self.alice).status_code == 409

        self.client.delete(f"/api/v1/requirements/{b['id']}", headers=self.bob)
        trash_alice = self.client.get("/api/v1/requirements/trash", headers=self.alice).get_json()
        assert [i["id"] for i in trash_alice["items"]] == [a["id"]]
        trash_admin = self.client.get("/api/v1/requirements/trash", headers=self.admin).get_json()
        assert {i["id"] for i in trash_admin["items"]} == {a["id"], b["id"]}

        assert self.client.post(url + "/restore", headers=self.bob).status_code == 403
        restored = self.client.post(url + "/restore", headers=self.alice)
        assert restored.status_code == 200
        assert restored.get_json()["is_deleted"] is False
        assert restored.get_json()["revision_number"] == 3
        assert self.client.post(url + "/restore", headers=self.alice).status_code == 409
        revs = self.client.get(url + "/revisions", headers=self.alice).get_json()
        assert [r["action"] for r in revs["items"]] == ["restored", "deleted", "created"]
        assert revs["items"][1]["change_rationale"] == "obsolete idea"

    def test_keys_not_reused_after_delete(self):
        p = self.project()
        a = self.req("A", project_id=p["id"])
        self.client.delete(f"/api/v1/requirements/{a['id']}", headers=self.alice)
        b = self.req("B", project_id=p["id"])
        assert b["req_key"] == "DEMO-REQ-0002"


class TestRevisionsDiff(ApiBase):
    def test_revisions_and_diff(self):
        a = self.req("Original", description="line one\nline two")
        url = f"/api/v1/requirements/{a['id']}"
        early = self.client.get(url + "/diff", headers=self.alice)
        assert early.status_code == 409
        self.client.patch(url, json={"title": "Changed", "description": "line one\nline three"}, headers=self.alice)
        self.transition(a["id"], "In Review", self.alice)

        revs = self.client.get(url + "/revisions", headers=self.bob).get_json()
        assert [r["revision_number"] for r in revs["items"]] == [3, 2, 1]
        rev1 = self.client.get(url + "/revisions/1", headers=self.bob).get_json()
        assert rev1["title"] == "Original" and rev1["action"] == "created"
        assert self.client.get(url + "/revisions/99", headers=self.bob).status_code == 404

        diff = self.client.get(url + "/diff?from=1&to=2", headers=self.bob)
        assert diff.status_code == 200
        d = diff.get_json()
        assert d["from_revision"]["revision_number"] == 1
        assert d["to_revision"]["revision_number"] == 2
        fields = {f["field"]: f for f in d["diff"]["field_diffs"]}
        assert fields["Title"]["changed"] is True
        assert fields["Title"]["before"] == "Original" and fields["Title"]["after"] == "Changed"
        assert d["diff"]["description_changed"] is True
        kinds = [line["kind"] for line in d["diff"]["description_lines"]]
        assert "replace" in kinds or ("delete" in kinds and "insert" in kinds)

        default = self.client.get(url + "/diff", headers=self.bob).get_json()
        assert default["to_revision"]["revision_number"] == 3
        assert default["from_revision"]["revision_number"] == 2
        legacy = self.client.get(url + "/diff?from_rev=1&to_rev=3", headers=self.bob).get_json()
        assert legacy["from_revision"]["revision_number"] == 1
        assert self.client.get(url + "/diff?from=42", headers=self.bob).status_code == 404
        assert self.client.get(url + "/diff?from=abc", headers=self.bob).status_code == 400


class TestTraceLinks(ApiBase):
    def setup_links(self):
        p = self.project()
        self.a = self.req("A", project_id=p["id"])
        self.b = self.req("B", project_id=p["id"], headers=self.bob)
        self.c = self.req("C", project_id=p["id"], headers=self.bob)

    def test_create_list_delete(self):
        self.setup_links()
        created = self.client.post(
            f"/api/v1/requirements/{self.a['req_key']}/links",
            json={"target": self.b["req_key"], "link_type": "depends_on"},
            headers=self.alice,
        )
        assert created.status_code == 201
        link = created.get_json()
        assert link["source_key"] == self.a["req_key"] and link["target_key"] == self.b["req_key"]
        assert link["link_type_label"] == "Depends On"

        dup = self.client.post(
            "/api/v1/links",
            json={"source_id": self.a["id"], "target_id": self.b["id"], "link_type": "depends_on"},
            headers=self.alice,
        )
        assert dup.status_code == 409
        self_link = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.a["id"], "link_type": "refines"},
            headers=self.alice,
        )
        assert self_link.status_code == 422
        bad_type = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.b["id"], "link_type": "likes"},
            headers=self.alice,
        )
        assert bad_type.status_code == 422
        missing = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": 9999, "link_type": "refines"},
            headers=self.alice,
        )
        assert missing.status_code == 422
        # bob is not the author of A
        denied = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.c["id"], "link_type": "refines"},
            headers=self.bob,
        )
        assert denied.status_code == 403
        by_admin = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.c["id"], "link_type": "refines"},
            headers=self.admin,
        )
        assert by_admin.status_code == 201

        per_req = self.client.get(f"/api/v1/requirements/{self.b['id']}/links", headers=self.alice_read).get_json()
        assert [l["id"] for l in per_req["incoming"]] == [link["id"]]
        assert per_req["outgoing"] == []
        by_project = self.client.get("/api/v1/links?project=DEMO", headers=self.alice_read).get_json()
        assert by_project["total"] == 2
        typed = self.client.get("/api/v1/links?link_type=refines", headers=self.alice_read).get_json()
        assert typed["total"] == 1
        assert self.client.get("/api/v1/links?link_type=bad", headers=self.alice).status_code == 400
        got = self.client.get(f"/api/v1/links/{link['id']}", headers=self.alice)
        assert got.status_code == 200
        assert self.client.get("/api/v1/links/9999", headers=self.alice).status_code == 404

        # A third user who authored neither end cannot delete.
        with self.app.app_context():
            from helpers import User

            carol = User(username="carol", email="carol@example.com", role="user")
            carol.set_password(USER_PASSWORD)
            db.session.add(carol)
            db.session.commit()
            self.ids["carol"] = carol.id
        carol_h = self.token("carol", "full")
        assert self.client.delete(f"/api/v1/links/{link['id']}", headers=carol_h).status_code == 403
        # bob authored the target, so he may delete.
        assert self.client.delete(f"/api/v1/links/{link['id']}", headers=self.bob).status_code == 204
        assert self.client.get(f"/api/v1/links/{link['id']}", headers=self.bob).status_code == 404

    def test_deleted_target_rejected_and_links_hidden(self):
        self.setup_links()
        self.client.delete(f"/api/v1/requirements/{self.b['id']}", headers=self.bob)
        resp = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.b["id"], "link_type": "refines"},
            headers=self.alice,
        )
        assert resp.status_code == 422
        ok = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.c["id"], "link_type": "refines"},
            headers=self.alice,
        )
        assert ok.status_code == 201
        self.client.delete(f"/api/v1/requirements/{self.c['id']}", headers=self.bob)
        assert self.client.get("/api/v1/links", headers=self.alice).get_json()["total"] == 0
        assert self.client.get("/api/v1/links?include_deleted=true", headers=self.alice).get_json()["total"] == 1

    def test_suspect_queue_and_clear(self):
        self.setup_links()
        link = self.client.post(
            f"/api/v1/requirements/{self.a['id']}/links",
            json={"target_id": self.b["id"], "link_type": "derives_from"},
            headers=self.alice,
        ).get_json()
        assert self.client.get("/api/v1/links/suspect", headers=self.alice).get_json()["total"] == 0
        self.client.patch(f"/api/v1/requirements/{self.b['id']}", json={"description": "changed"}, headers=self.bob)
        suspect = self.client.get("/api/v1/links/suspect", headers=self.alice_read).get_json()
        assert [l["id"] for l in suspect["items"]] == [link["id"]]
        assert suspect["items"][0]["suspect_reason"].startswith("Updated")
        assert self.client.get("/api/v1/links?suspect=true", headers=self.alice).get_json()["total"] == 1
        filtered = self.client.get("/api/v1/requirements?suspect=true", headers=self.alice).get_json()
        assert {i["id"] for i in filtered["items"]} == {self.a["id"], self.b["id"]}

        with self.app.app_context():
            from helpers import User

            carol = User(username="carol", email="carol@example.com", role="user")
            carol.set_password(USER_PASSWORD)
            db.session.add(carol)
            db.session.commit()
            self.ids["carol"] = carol.id
        carol_h = self.token("carol", "full")
        assert self.client.post(f"/api/v1/links/{link['id']}/clear-suspect", headers=carol_h).status_code == 403
        cleared = self.client.post(f"/api/v1/links/{link['id']}/clear-suspect", headers=self.bob)
        assert cleared.status_code == 200
        assert cleared.get_json()["is_suspect"] is False
        assert cleared.get_json()["cleared_by"]["username"] == "bob"
        assert self.client.get("/api/v1/links/suspect", headers=self.alice).get_json()["total"] == 0
        assert self.client.post("/api/v1/links/9999/clear-suspect", headers=self.admin).status_code == 404


class TestCategoriesAndUsers(ApiBase):
    def test_categories_crud(self):
        listing = self.client.get("/api/v1/categories", headers=self.alice_read).get_json()
        assert listing["total"] == 5
        assert self.client.post("/api/v1/categories", json={"name": "Performance"}, headers=self.alice).status_code == 403
        created = self.client.post("/api/v1/categories", json={"name": "Performance"}, headers=self.admin)
        assert created.status_code == 201
        cid = created.get_json()["id"]
        assert self.client.post("/api/v1/categories", json={"name": "Performance"}, headers=self.admin).status_code == 409
        assert self.client.post("/api/v1/categories", json={"name": ""}, headers=self.admin).status_code == 422
        assert self.client.get(f"/api/v1/categories/{cid}", headers=self.alice).get_json()["name"] == "Performance"
        renamed = self.client.patch(f"/api/v1/categories/{cid}", json={"name": "Perf"}, headers=self.admin)
        assert renamed.status_code == 200 and renamed.get_json()["name"] == "Perf"
        assert self.client.patch(f"/api/v1/categories/{cid}", json={"name": "Security"}, headers=self.admin).status_code == 409
        assert self.client.patch(f"/api/v1/categories/{cid}", json={"name": "X"}, headers=self.alice).status_code == 403

        r = self.req("Uses category", category_id=cid)
        assert self.client.get(f"/api/v1/categories/{cid}", headers=self.alice).get_json()["requirement_count"] == 1
        assert r["category"] == "Perf"
        assert self.client.delete(f"/api/v1/categories/{cid}", headers=self.admin).status_code == 409
        spare = self.client.post("/api/v1/categories", json={"name": "Spare"}, headers=self.admin).get_json()
        assert self.client.delete(f"/api/v1/categories/{spare['id']}", headers=self.alice).status_code == 403
        assert self.client.delete(f"/api/v1/categories/{spare['id']}", headers=self.admin).status_code == 204
        assert self.client.get("/api/v1/categories/9999", headers=self.admin).status_code == 404

    def test_users_admin_only_no_hashes(self):
        assert self.client.get("/api/v1/users", headers=self.alice).status_code == 403
        data = self.client.get("/api/v1/users", headers=self.admin).get_json()
        assert [u["username"] for u in data["items"]] == ["admin", "alice", "bob"]
        assert all("password_hash" not in u for u in data["items"])
        one = self.client.get(f"/api/v1/users/{self.ids['alice']}", headers=self.admin).get_json()
        assert one["email"] == "alice@example.com" and one["is_admin"] is False
        assert self.client.get("/api/v1/users/9999", headers=self.admin).status_code == 404


class TestErrorsAndIndex(ApiBase):
    def test_unknown_endpoint_and_method_json(self):
        resp = self.client.get("/api/v1/does-not-exist", headers=self.alice)
        assert resp.status_code == 404 and resp.is_json and "error" in resp.get_json()
        resp = self.client.put("/api/v1/requirements", headers=self.alice)
        assert resp.status_code == 405 and resp.is_json

    def test_web_404_still_html(self):
        login(self.client, "alice", USER_PASSWORD)
        resp = self.client.get("/requirement/999")
        assert resp.status_code == 404 and not resp.is_json

    def test_index(self):
        data = self.client.get("/api/v1", headers=self.alice_read).get_json()
        assert data["version"] == "1.4.0"
        assert data["scope"] == "read"
        assert any(e.endswith("/api/v1/requirements") for e in data["endpoints"])
        assert self.client.get("/api/v1/", headers=self.alice).status_code == 200
