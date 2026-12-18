"""Tests for starter templates, CSV import/export, and Duplicate Project (v1.4.0)."""

import csv
import io
import json

import pytest
from helpers import (
    ADMIN_PASSWORD,
    USER_PASSWORD,
    Category,
    CsrfClient,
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

import transfer
from app import ApiToken
import apitokens

PACK_IDS = ["hardware-ul-iec", "embedded-firmware", "software-web-app", "network-infrastructure"]


class Base:
    csrf = False

    def setup_method(self):
        self.app = make_app(csrf=self.csrf)
        self.ids = seed_users(self.app)
        self.client = self.app.test_client()

    def teardown_method(self):
        drop(self.app)

    def login(self, username="alice"):
        pw = ADMIN_PASSWORD if username == "admin" else USER_PASSWORD
        resp = login(self.client, username, pw)
        assert resp.status_code in (302, 303)

    def project(self, name="Demo Project", key="DEMO", description="Source description"):
        with self.app.app_context():
            p = Project(name=name, key=key, description=description)
            db.session.add(p)
            db.session.commit()
            return p.id

    def add_req(self, project_id, title, author="alice", **kw):
        with self.app.app_context():
            r = Requirement(title=title, project_id=project_id, author_id=self.ids[author], **kw)
            db.session.add(r)
            db.session.flush()
            from app import record_revision

            record_revision(r, action="created", user_id=self.ids[author], increment=False)
            db.session.commit()
            return r.id

    def reqs(self, project_id, include_deleted=False):
        with self.app.app_context():
            q = Requirement.query.filter_by(project_id=project_id)
            if not include_deleted:
                q = q.filter(Requirement.is_deleted.is_(False))
            out = []
            for r in q.order_by(Requirement.id).all():
                out.append(
                    {
                        "id": r.id,
                        "key": r.req_key,
                        "title": r.title,
                        "description": r.description,
                        "parent_id": r.parent_id,
                        "status": r.status,
                        "priority": r.priority,
                        "approved_by_id": r.approved_by_id,
                        "approved_at": r.approved_at,
                        "category": r.category_ref.name if r.category_ref else None,
                        "is_deleted": r.is_deleted,
                        "sort_order": r.sort_order,
                    }
                )
            return out

    def by_title(self, project_id, include_deleted=False):
        return {r["title"]: r for r in self.reqs(project_id, include_deleted)}


def parse(text):
    return list(csv.DictReader(io.StringIO(text)))


def template_rows(tid):
    _meta, text = transfer.load_template(tid)
    return parse(text)


# ---------------------------------------------------------------------------
# Starter templates
# ---------------------------------------------------------------------------


class TestStarterTemplates(Base):
    def test_four_packs_listed_with_metadata(self):
        packs = transfer.list_templates()
        assert [p["id"] for p in packs] == PACK_IDS
        for p in packs:
            assert p["name"] and p["description"]
            assert p["row_count"] >= 25
            assert p["categories"]
            assert p["file"].endswith(p["id"] + ".csv")

    @pytest.mark.parametrize("tid", PACK_IDS)
    def test_pack_is_plain_csv_with_valid_hierarchy(self, tid):
        rows = template_rows(tid)
        assert list(rows[0].keys())[:4] == ["ref", "parent_ref", "title", "description"]
        refs = [r["ref"] for r in rows]
        assert len(refs) == len(set(refs))
        roots = [r for r in rows if not r["parent_ref"]]
        assert len(roots) >= 4
        for r in rows:
            assert r["title"].strip()
            assert r["description"].strip()
            assert r["verification_method"].strip()
            if r["parent_ref"]:
                assert r["parent_ref"] in refs
        with self.app.app_context():
            _m, text = transfer.load_template(tid)
            preview = transfer.build_preview(text)
        assert preview["errors"] == []
        assert preview["error_count"] == 0
        assert preview["row_count"] == len(rows)

    def test_hardware_pack_covers_requested_topics(self):
        text = " ".join(
            (r["title"] + " " + r["description"]).lower() for r in template_rows("hardware-ul-iec")
        )
        for topic in (
            "62368-1", "61010-1", "creepage", "clearance", "dielectric", "hi-pot",
            "abnormal", "flammability", "enclosure", "emc", "cispr", "61000", "esd",
            "environmental", "label", "compliance", "verification",
        ):
            assert topic in text, topic

    def test_unknown_pack(self):
        with pytest.raises(transfer.TransferError) as exc:
            transfer.load_template("nope")
        assert exc.value.status == 404
        with pytest.raises(transfer.TransferError):
            transfer.load_template("../../etc/passwd")

    @pytest.mark.parametrize("tid", PACK_IDS)
    def test_web_preview_and_full_import(self, tid):
        pid = self.project()
        self.login()
        page = self.client.get(f"/project/{pid}/import")
        assert page.status_code == 200
        assert b"Starter Templates / Import" in page.data
        resp = self.client.get(f"/project/{pid}/import/template/{tid}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        rows = template_rows(tid)
        assert html.count("import-row-check") == len(rows)
        assert "Select all" in html and "Select none" in html
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "template", "template_id": tid, "selection": "all"},
        )
        assert resp.status_code == 302
        reqs = self.reqs(pid)
        assert len(reqs) == len(rows)
        assert all(r["status"] == "Draft" for r in reqs)
        assert [r["key"] for r in reqs] == [f"DEMO-REQ-{i:04d}" for i in range(1, len(rows) + 1)]
        # hierarchy preserved: same number of roots and children
        assert sum(1 for r in reqs if r["parent_id"] is None) == sum(1 for r in rows if not r["parent_ref"])
        with self.app.app_context():
            for r in Requirement.query.filter_by(project_id=pid).all():
                revs = RequirementRevision.query.filter_by(requirement_id=r.id).all()
                assert len(revs) == 1 and revs[0].revision_number == 1 and r.revision_number == 1

    def test_web_unknown_template_404(self):
        pid = self.project()
        self.login()
        assert self.client.get(f"/project/{pid}/import/template/missing").status_code == 404

    def test_selective_import_reattaches_to_nearest_ancestor(self):
        pid = self.project()
        self.login()
        # Three-level chain built from a CSV: A > B > C, plus D.
        text = "ref,parent_ref,title\nA,,Alpha\nB,A,Beta\nC,B,Gamma\nD,,Delta\n"
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "selected", "refs": ["A", "C"]},
        )
        assert resp.status_code == 302
        t = self.by_title(pid)
        assert set(t) == {"Alpha", "Gamma"}
        assert t["Gamma"]["parent_id"] == t["Alpha"]["id"]

    def test_selective_import_without_any_ancestor_goes_to_top_level(self):
        pid = self.project()
        self.login()
        rows = template_rows("embedded-firmware")
        child = next(r for r in rows if r["parent_ref"])
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={
                "source_kind": "template",
                "template_id": "embedded-firmware",
                "selection": "selected",
                "refs": [child["ref"]],
            },
        )
        assert resp.status_code == 302
        reqs = self.reqs(pid)
        assert len(reqs) == 1 and reqs[0]["parent_id"] is None

    def test_selective_import_nothing_selected_rejected(self):
        pid = self.project()
        self.login()
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "template", "template_id": "software-web-app", "selection": "selected"},
        )
        assert resp.status_code == 422
        assert self.reqs(pid) == []

    def test_project_creation_with_starter_template(self):
        self.login()
        page = self.client.get("/project/new")
        assert b"starter_template" in page.data
        for tid in PACK_IDS:
            assert tid.encode() in page.data
        resp = self.client.post(
            "/project/new",
            data={"name": "Firmware Board", "key": "FWB", "starter_template": "embedded-firmware"},
        )
        assert resp.status_code == 302
        with self.app.app_context():
            proj = Project.query.filter_by(key="FWB").one()
            pid = proj.id
        assert resp.headers["Location"].endswith(f"/project/{pid}/import/template/embedded-firmware")
        assert self.reqs(pid) == []  # nothing imported before preview/selection
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "template", "template_id": "embedded-firmware", "selection": "all"},
        )
        assert resp.status_code == 302
        assert len(self.reqs(pid)) == len(template_rows("embedded-firmware"))

    def test_project_creation_with_unknown_template_rejected(self):
        self.login()
        resp = self.client.post(
            "/project/new", data={"name": "Bad", "key": "BAD", "starter_template": "nope"},
            follow_redirects=True,
        )
        assert b"does not exist" in resp.data
        with self.app.app_context():
            assert Project.query.filter_by(key="BAD").count() == 0

    def test_project_creation_without_template_unchanged(self):
        self.login()
        resp = self.client.post("/project/new", data={"name": "Plain", "key": "PLN"})
        assert resp.status_code == 302
        assert "/import" not in resp.headers["Location"]


# ---------------------------------------------------------------------------
# General CSV import
# ---------------------------------------------------------------------------


class TestCsvImport(Base):
    def preview(self, text, column_map=None):
        with self.app.app_context():
            return transfer.build_preview(text, column_map)

    def test_autodetect_aliases(self):
        p = self.preview("ID,Parent,Summary,Details,Category,Prio\n1,,Top,Body,Compliance,high\n2,1,Child,Body2,,\n")
        assert p["column_map"]["ID"] == "ref"
        assert p["column_map"]["Parent"] == "parent_ref"
        assert p["column_map"]["Summary"] == "title"
        assert p["column_map"]["Details"] == "description"
        assert p["column_map"]["Prio"] == "priority"
        assert p["error_count"] == 0
        assert p["rows"][0]["priority_value"] == "High"
        assert p["rows"][1]["priority_value"] == "Medium"
        assert p["rows"][1]["depth"] == 1

    def test_manual_column_mapping(self):
        text = "Ref Code,Heading,Notes\nA,Alpha,Hello\nB,Beta,World\n"
        p = self.preview(text)
        assert any("title" in e for e in p["errors"])
        assert not p["can_import"]
        p = self.preview(text, {"Ref Code": "ref", "Heading": "title", "Notes": "description"})
        assert p["errors"] == []
        assert [r["title"] for r in p["rows"]] == ["Alpha", "Beta"]
        assert p["rows"][0]["description"] == "Hello"
        p = self.preview(text, {"Heading": "title", "Notes": "ignore"})
        assert p["column_map"]["Notes"] is None
        p = self.preview(text, {"Heading": "not_a_field"})
        assert any("unknown field" in e for e in p["errors"])

    def test_missing_title_is_row_error(self):
        p = self.preview("ref,title\nA,Ok\nB,\n")
        assert p["rows"][1]["errors"] and "Title is missing." in p["rows"][1]["errors"]
        assert not p["rows"][1]["valid"]
        assert p["valid_count"] == 1

    def test_duplicate_ref(self):
        p = self.preview("ref,title\nA,One\nA,Two\n")
        assert all(any("Duplicate ref" in e for e in r["errors"]) for r in p["rows"])

    def test_unknown_parent_ref(self):
        p = self.preview("ref,parent_ref,title\nA,ZZ,One\n")
        assert any("Unknown parent_ref" in e for e in p["rows"][0]["errors"])

    def test_parent_cycle_detected(self):
        p = self.preview("ref,parent_ref,title\nA,C,One\nB,A,Two\nC,B,Three\nD,D,Self\n")
        cyc = [r for r in p["rows"] if any("cycle" in e or "own parent" in e for e in r["errors"])]
        assert {r["ref"] for r in cyc} == {"A", "B", "C", "D"}
        assert p["valid_count"] == 0

    def test_unknown_priority_warns_and_falls_back(self):
        p = self.preview("ref,title,priority\nA,One,Urgent\n")
        row = p["rows"][0]
        assert row["valid"]
        assert row["priority_value"] == "Medium"
        assert any("Unknown priority" in w for w in row["warnings"])

    def test_status_column_ignored_with_warning(self):
        p = self.preview("ref,title,status\nA,One,Approved\n")
        assert any("Draft" in w for w in p["rows"][0]["warnings"])

    def test_limits(self):
        with pytest.raises(transfer.TransferError) as exc:
            transfer.decode_csv_bytes(b"a" * (transfer.MAX_CSV_BYTES + 1))
        assert exc.value.status == 413
        big = "ref,title\n" + "".join(f"R{i},T{i}\n" for i in range(transfer.MAX_CSV_ROWS + 1))
        with self.app.app_context():
            with pytest.raises(transfer.TransferError) as exc:
                transfer.build_preview(big)
        assert exc.value.status == 413
        with pytest.raises(transfer.TransferError):
            transfer.decode_csv_bytes(b"\xff\xfe\x00bad")

    def test_web_upload_too_large_returns_413(self):
        pid = self.project()
        self.login()
        big = b"ref,title\n" + b"A," + b"x" * (4 * 1024 * 1024)
        resp = self.client.post(
            f"/project/{pid}/import/csv/preview",
            data={"csv_file": (io.BytesIO(big), "big.csv")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 413

    def test_web_preview_shows_validation(self):
        pid = self.project()
        self.login()
        text = b"ref,parent_ref,title,priority\nA,,Top,High\nB,A,,Low\nC,Q,Other,Weird\n"
        resp = self.client.post(
            f"/project/{pid}/import/csv/preview",
            data={"csv_file": (io.BytesIO(text), "reqs.csv")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Import Preview" in html
        assert "Title is missing." in html
        assert "Unknown parent_ref" in html
        assert "Unknown priority" in html
        assert "Rows: 3" in html
        assert self.reqs(pid) == []  # preview writes nothing

    def test_web_remap_columns(self):
        pid = self.project()
        self.login()
        text = "Code,Heading\nA,Alpha\n"
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={
                "source_kind": "csv", "csv_text": text, "action": "remap",
                "map__0": "ref", "map__1": "title",
            },
        )
        assert resp.status_code == 200
        assert b"Alpha" in resp.data
        assert b"No column maps" not in resp.data

    def test_commit_fresh_ids_draft_revision_hierarchy(self):
        pid = self.project()
        self.add_req(pid, "Existing")
        self.login()
        text = (
            "ref,parent_ref,title,description,category,priority,rationale,verification_method,acceptance_criteria,tags,type,status\n"
            "B,A,Child,Child body,Brand New Category,Low,Because,,Done when ok,t1;t2,Functional,Approved\n"
            "A,,Parent,Parent body,compliance,Critical,Top reason,Test,,,\n"
            "C,B,Grandchild,,,,,,,\n"
        )
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all"},
        )
        assert resp.status_code == 302
        t = self.by_title(pid)
        assert t["Parent"]["key"] == "DEMO-REQ-0002"
        assert t["Child"]["key"] == "DEMO-REQ-0003"
        assert t["Grandchild"]["key"] == "DEMO-REQ-0004"
        assert t["Child"]["parent_id"] == t["Parent"]["id"]
        assert t["Grandchild"]["parent_id"] == t["Child"]["id"]
        assert t["Parent"]["parent_id"] is None
        for title in ("Parent", "Child", "Grandchild"):
            assert t[title]["status"] == "Draft"
        assert t["Parent"]["priority"] == "Critical"
        assert t["Child"]["category"] == "Brand New Category"
        assert t["Parent"]["category"] == "Compliance"  # case-insensitive match to existing
        assert "Verification method: Test" in t["Parent"]["description"]
        assert "Acceptance criteria: Done when ok" in t["Child"]["description"]
        assert "Tags: t1;t2" in t["Child"]["description"]
        assert "Type: Functional" in t["Child"]["description"]
        with self.app.app_context():
            for title, rationale in (("Parent", "Top reason"), ("Child", "Because")):
                rid = t[title]["id"]
                revs = RequirementRevision.query.filter_by(requirement_id=rid).all()
                assert len(revs) == 1 and revs[0].revision_number == 1
                assert revs[0].change_rationale == rationale
                assert revs[0].status == "Draft"
            rev = RequirementRevision.query.filter_by(requirement_id=t["Grandchild"]["id"]).one()
            assert "Imported from CSV file" in rev.change_rationale

    def test_commit_skips_invalid_rows_when_importing_all_valid(self):
        pid = self.project()
        self.login()
        text = "ref,parent_ref,title\nA,,Good\nB,,\nC,B,Orphan child\n"
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all"},
        )
        assert resp.status_code == 302
        t = self.by_title(pid)
        assert set(t) == {"Good", "Orphan child"}
        assert t["Orphan child"]["parent_id"] is None

    def test_commit_selecting_invalid_row_rejected(self):
        pid = self.project()
        self.login()
        text = "ref,parent_ref,title\nA,,Good\nB,,\n"
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "selected", "refs": ["A", "B"]},
        )
        assert resp.status_code == 422
        assert self.reqs(pid) == []

    def test_commit_is_atomic_on_error(self, monkeypatch):
        pid = self.project()
        self.login()
        import app as app_module

        real = app_module.record_revision
        calls = {"n": 0}

        def boom(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("simulated failure")
            return real(*a, **kw)

        monkeypatch.setattr(app_module, "record_revision", boom)
        text = "ref,title,category\nA,One,Fresh Cat\nB,Two,Fresh Cat\n"
        with pytest.raises(RuntimeError):
            self.client.post(
                f"/project/{pid}/import/commit",
                data={"source_kind": "csv", "csv_text": text, "selection": "all"},
            )
        assert self.reqs(pid) == []
        with self.app.app_context():
            assert Category.query.filter_by(name="Fresh Cat").count() == 0


class TestCsvImportCsrf(Base):
    csrf = True

    def test_web_import_and_duplicate_require_csrf(self):
        pid = self.project()
        c = CsrfClient(self.client)
        c.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        token = c.refresh_token(f"/project/{pid}/import")
        text = "ref,title\nA,One\n"
        resp = self.client.post(
            f"/project/{pid}/import/csv/preview",
            data={"csv_file": (io.BytesIO(text.encode()), "a.csv")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all"},
        )
        assert resp.status_code == 400
        resp = self.client.post(f"/project/{pid}/duplicate", data={"name": "X", "key": "XX"})
        assert resp.status_code == 400
        assert self.reqs(pid) == []
        resp = self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all", "csrf_token": token},
        )
        assert resp.status_code == 302
        assert len(self.reqs(pid)) == 1
        resp = self.client.post(
            f"/project/{pid}/duplicate",
            data={"name": "X", "key": "XX", "csrf_token": token},
        )
        assert resp.status_code == 302

    def test_import_pages_require_login(self):
        pid = self.project()
        for path in (f"/project/{pid}/import", f"/project/{pid}/duplicate", f"/project/{pid}/export/template.csv"):
            resp = self.client.get(path)
            assert resp.status_code == 302 and "/login" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# Template CSV export
# ---------------------------------------------------------------------------


FORMULA_VALUES = ["=1+1", "+SUM(A1)", "-2+3", "@cmd", "\tTabbed", "\rReturn", "'=quoted", "''=double"]


class TestTemplateExport(Base):
    def build_source(self):
        pid = self.project()
        parent = self.add_req(pid, "Parent", priority="High")
        child = self.add_req(pid, "Child", parent_id=parent, description="Body\n\nVerification method: Test")
        trash = self.add_req(pid, "Trashed")
        with self.app.app_context():
            t = db.session.get(Requirement, trash)
            t.is_deleted = True
            p = db.session.get(Requirement, parent)
            p.status = "Approved"
            p.approved_by_id = self.ids["admin"]
            db.session.commit()
        return pid

    def test_export_portable_and_excludes_trash(self):
        pid = self.build_source()
        self.login()
        resp = self.client.get(f"/project/{pid}/export/template.csv")
        assert resp.status_code == 200
        assert resp.mimetype == "text/csv"
        assert "DEMO-template.csv" in resp.headers["Content-Disposition"]
        text = resp.get_data(as_text=True)
        rows = parse(text)
        assert list(rows[0].keys()) == transfer.TEMPLATE_COLUMNS
        assert [r["ref"] for r in rows] == ["R1", "R2"]
        assert rows[1]["parent_ref"] == "R1"
        assert "DEMO-REQ" not in text
        assert "Trashed" not in text
        assert "Approved" not in text and "admin" not in text
        assert rows[1]["verification_method"] == "Test"
        assert rows[1]["description"] == "Body"
        page = self.client.get(f"/project/{pid}")
        assert b"Export as Template CSV" in page.data

    def test_formula_guard_all_prefixes_and_round_trip(self):
        pid = self.project()
        for i, value in enumerate(FORMULA_VALUES):
            self.add_req(pid, value, description=value + " desc", sort_order=i)
        self.add_req(pid, "Normal", description="plain", sort_order=99)
        self.login()
        text = self.client.get(f"/project/{pid}/export/template.csv").get_data(as_text=True)
        rows = parse(text)
        exported = {r["title"] for r in rows}
        for value in FORMULA_VALUES:
            assert "'" + value in exported, repr(value)
        assert "Normal" in exported
        for r in rows:
            assert not r["title"].startswith(tuple("=+-@\t\r"))
        # Round-trip into a new project restores the original values exactly.
        pid2 = self.project(name="Target", key="TGT")
        resp = self.client.post(
            f"/project/{pid2}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all"},
        )
        assert resp.status_code == 302
        got = sorted((r["title"], r["description"]) for r in self.reqs(pid2))
        want = sorted((r["title"], r["description"]) for r in self.reqs(pid))
        assert got == want
        # Exporting again gives the same guarded file.
        text2 = self.client.get(f"/project/{pid2}/export/template.csv").get_data(as_text=True)
        assert sorted(r["title"] for r in parse(text2)) == sorted(r["title"] for r in rows)

    def test_guard_helpers(self):
        for value in FORMULA_VALUES + ["'", "  =lead", "-1"]:
            guarded = transfer.csv_guard(value)
            assert guarded.startswith("'")
            assert transfer.csv_unguard(guarded) == value
        for value in ["plain", "'quoted text", "", "a=b"]:
            assert transfer.csv_guard(value) == value
            assert transfer.csv_unguard(value) == value

    def test_existing_export_still_guards_formulas(self):
        pid = self.project()
        self.add_req(pid, "=HYPERLINK(1)")
        self.login()
        text = self.client.get("/export").get_data(as_text=True)
        assert "'=HYPERLINK(1)" in text

    def test_template_round_trip_preserves_hierarchy(self):
        pid = self.project()
        self.login()
        self.client.post(
            f"/project/{pid}/import/commit",
            data={"source_kind": "template", "template_id": "network-infrastructure", "selection": "all"},
        )
        text = self.client.get(f"/project/{pid}/export/template.csv").get_data(as_text=True)
        pid2 = self.project(name="Net Copy", key="NETC")
        self.client.post(
            f"/project/{pid2}/import/commit",
            data={"source_kind": "csv", "csv_text": text, "selection": "all"},
        )
        a = self.by_title(pid)
        b = self.by_title(pid2)
        assert set(a) == set(b)
        id_to_title_a = {r["id"]: r["title"] for r in a.values()}
        id_to_title_b = {r["id"]: r["title"] for r in b.values()}
        for title in a:
            pa = id_to_title_a.get(a[title]["parent_id"])
            pb = id_to_title_b.get(b[title]["parent_id"])
            assert pa == pb
            assert a[title]["description"] == b[title]["description"]


# ---------------------------------------------------------------------------
# Duplicate Project
# ---------------------------------------------------------------------------


class DupBase(Base):
    def build(self):
        src = self.project(name="Source", key="SRC", description="Source description")
        other = self.project(name="Other", key="OTH")
        a = self.add_req(src, "A", sort_order=1)
        b = self.add_req(src, "B", parent_id=a, sort_order=2)
        c = self.add_req(src, "C", parent_id=b, sort_order=3)
        d = self.add_req(src, "D", sort_order=4)
        gone = self.add_req(src, "Gone")
        ext = self.add_req(other, "External")
        with self.app.app_context():
            from datetime import datetime

            for rid, status in ((a, "Approved"), (b, "In Review")):
                r = db.session.get(Requirement, rid)
                r.status = status
            ra = db.session.get(Requirement, a)
            ra.approved_by_id = self.ids["admin"]
            ra.approved_at = datetime(2026, 1, 1)
            g = db.session.get(Requirement, gone)
            g.is_deleted = True
            links = [
                RequirementLink(source_id=b, target_id=a, link_type="derives_from", is_suspect=True, suspect_reason="changed"),
                RequirementLink(source_id=c, target_id=d, link_type="depends_on"),
                RequirementLink(source_id=d, target_id=ext, link_type="refines"),
                RequirementLink(source_id=gone, target_id=a, link_type="refines"),
            ]
            db.session.add_all(links)
            db.session.commit()
        return {"src": src, "other": other, "a": a, "b": b, "c": c, "d": d, "gone": gone, "ext": ext}


class TestDuplicateProject(DupBase):
    def duplicate(self, pid, **data):
        return self.client.post(f"/project/{pid}/duplicate", data=data)

    def test_form_pages(self):
        ids = self.build()
        self.login()
        resp = self.client.get(f"/project/{ids['src']}/duplicate")
        assert resp.status_code == 200
        assert b"Source (Copy)" in resp.data
        assert b"Duplicate Project" in self.client.get(f"/project/{ids['src']}").data
        assert b"Duplicate" in self.client.get("/projects").data

    def test_duplicate_full(self):
        ids = self.build()
        self.login("bob")
        resp = self.duplicate(ids["src"], name="Source Clone", key="clone", description="")
        assert resp.status_code == 302
        with self.app.app_context():
            new = Project.query.filter_by(name="Source Clone").one()
            assert new.key == "CLONE"
            assert new.description == "Source description"
            nid = new.id
        reqs = self.reqs(nid, include_deleted=True)
        t = {r["title"]: r for r in reqs}
        assert set(t) == {"A", "B", "C", "D"}  # trash excluded
        assert [r["key"] for r in reqs] == [f"CLONE-REQ-{i:04d}" for i in range(1, 5)]
        assert t["B"]["parent_id"] == t["A"]["id"]
        assert t["C"]["parent_id"] == t["B"]["id"]
        assert t["A"]["parent_id"] is None and t["D"]["parent_id"] is None
        for r in reqs:
            assert r["status"] == "Draft"
            assert r["approved_by_id"] is None and r["approved_at"] is None
            assert r["sort_order"] == t[r["title"]]["sort_order"]
        with self.app.app_context():
            for r in reqs:
                revs = RequirementRevision.query.filter_by(requirement_id=r["id"]).all()
                assert len(revs) == 1 and revs[0].revision_number == 1
                assert revs[0].changed_by_id == self.ids["bob"]
                assert revs[0].status == "Draft"
                assert "Duplicated from SRC-REQ-" in revs[0].change_rationale
            new_ids = {r["id"] for r in reqs}
            links = RequirementLink.query.filter(RequirementLink.source_id.in_(new_ids)).all()
            pairs = {
                (l.source_id, l.target_id, l.link_type, l.is_suspect) for l in links
            }
            assert pairs == {
                (t["B"]["id"], t["A"]["id"], "derives_from", False),
                (t["C"]["id"], t["D"]["id"], "depends_on", False),
            }
            # source untouched
            assert db.session.get(Requirement, ids["a"]).status == "Approved"
            assert RequirementLink.query.filter_by(source_id=ids["b"]).one().is_suspect is True

    def test_duplicate_custom_description_and_derived_key(self):
        ids = self.build()
        self.login()
        resp = self.duplicate(ids["src"], name="Brand New Thing", key="", description="Custom")
        assert resp.status_code == 302
        with self.app.app_context():
            new = Project.query.filter_by(name="Brand New Thing").one()
            assert new.description == "Custom"
            assert new.key and new.key not in ("SRC", "OTH")

    @pytest.mark.parametrize(
        "data,status",
        [
            ({"name": "X1", "key": "SRC"}, 409),
            ({"name": "Source", "key": "NEW1"}, 409),
            ({"name": "X2", "key": "bad key!"}, 422),
            ({"name": "X3", "key": "G"}, 422),
            ({"name": "", "key": "NEW2"}, 422),
            ({"name": "n" * 121, "key": "NEW3"}, 422),
        ],
    )
    def test_duplicate_validation(self, data, status):
        ids = self.build()
        self.login()
        resp = self.duplicate(ids["src"], **data)
        assert resp.status_code == status
        with self.app.app_context():
            assert Project.query.count() == 2

    def test_duplicate_atomicity_on_error(self, monkeypatch):
        ids = self.build()
        self.login()
        import app as app_module

        real = app_module.record_revision
        calls = {"n": 0}

        def boom(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("simulated failure")
            return real(*a, **kw)

        monkeypatch.setattr(app_module, "record_revision", boom)
        with pytest.raises(RuntimeError):
            self.duplicate(ids["src"], name="Broken", key="BRK")
        with self.app.app_context():
            assert Project.query.filter_by(key="BRK").count() == 0
            assert Requirement.query.filter(Requirement.req_key.like("BRK-%")).count() == 0


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class TestApiTransfer(DupBase):
    def setup_method(self):
        super().setup_method()
        self.admin = self.token("admin", "full")
        self.alice = self.token("alice", "full")
        self.alice_read = self.token("alice", "read")

    def token(self, user, scope):
        with self.app.app_context():
            raw, _row = apitokens.create_token(db, ApiToken, self.ids[user], f"{user}-{scope}", scope)
        return {"Authorization": f"Bearer {raw}"}

    def test_list_templates(self):
        resp = self.client.get("/api/v1/templates", headers=self.alice_read)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["total"] == 4
        assert [i["id"] for i in data["items"]] == PACK_IDS
        assert self.client.get("/api/v1/templates").status_code == 401

    def test_get_template_preview(self):
        resp = self.client.get("/api/v1/templates/hardware-ul-iec", headers=self.alice_read)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["template"]["id"] == "hardware-ul-iec"
        assert data["row_count"] == len(template_rows("hardware-ul-iec"))
        assert data["error_count"] == 0
        assert "priority_value" not in data["rows"][0]
        assert self.client.get("/api/v1/templates/none", headers=self.alice).status_code == 404

    def test_import_template_scopes_and_selective(self):
        pid = self.project()
        url = f"/api/v1/projects/{pid}/import/template"
        resp = self.client.post(url, json={"template_id": "software-web-app"}, headers=self.alice_read)
        assert resp.status_code == 403
        resp = self.client.post(url, json={"template_id": "missing"}, headers=self.alice)
        assert resp.status_code == 404
        resp = self.client.post(url, json={}, headers=self.alice)
        assert resp.status_code == 422
        resp = self.client.post(
            url, json={"template_id": "software-web-app", "refs": ["SW-API-01", "SW-AUTH"]},
            headers=self.alice,
        )
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()
        assert data["imported"] == 2
        keys = {r["ref"]: r for r in data["requirements"]}
        assert keys["SW-API-01"]["req_key"].startswith("DEMO-REQ-")
        assert keys["SW-API-01"]["parent_id"] is None
        assert data["notes"]
        resp = self.client.post("/api/v1/projects/DEMO/import/template", json={"template_id": "software-web-app"}, headers=self.alice)
        assert resp.status_code == 201
        assert resp.get_json()["imported"] == len(template_rows("software-web-app"))
        assert all(r["status"] == "Draft" for r in self.reqs(pid))

    def test_csv_preview_allows_read_scope_and_writes_nothing(self):
        pid = self.project()
        url = f"/api/v1/projects/{pid}/import/csv/preview"
        text = "ref,parent_ref,title,priority\nA,,Top,High\nB,A,,Low\nC,B,Cyc,Odd\n"
        resp = self.client.post(url, data=text, content_type="text/csv", headers=self.alice_read)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data["row_count"] == 3
        assert data["rows"][1]["errors"] == ["Title is missing."]
        assert any("Unknown priority" in w for w in data["rows"][2]["warnings"])
        resp = self.client.post(url, json={"csv": text}, headers=self.alice)
        assert resp.status_code == 200
        resp = self.client.post(
            url,
            data={"file": (io.BytesIO(b"Code,Heading\nA,Alpha\n"), "x.csv"), "column_map": json.dumps({"Heading": "title", "Code": "ref"})},
            content_type="multipart/form-data",
            headers=self.alice_read,
        )
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["rows"][0]["title"] == "Alpha"
        assert self.reqs(pid) == []
        assert self.client.post(url, data=text, content_type="text/csv").status_code == 401

    def test_csv_preview_errors(self):
        pid = self.project()
        url = f"/api/v1/projects/{pid}/import/csv/preview"
        assert self.client.post(url, json={}, headers=self.alice).status_code == 422
        assert self.client.post(url, data="x", content_type="application/xml", headers=self.alice).status_code == 415
        resp = self.client.post(url, data="a,b\n1,2\n", content_type="text/csv", headers=self.alice)
        assert resp.status_code == 200 and resp.get_json()["errors"]
        big = "ref,title\n" + "".join(f"R{i},T{i}\n" for i in range(transfer.MAX_CSV_ROWS + 1))
        assert self.client.post(url, data=big, content_type="text/csv", headers=self.alice).status_code == 413
        assert self.client.post("/api/v1/projects/9999/import/csv/preview", json={"csv": "title\nA\n"}, headers=self.alice).status_code == 404

    def test_csv_import_commit(self):
        pid = self.project()
        url = f"/api/v1/projects/{pid}/import/csv"
        text = "ref,parent_ref,title\nA,,Top\nB,A,Child\n"
        assert self.client.post(url, data=text, content_type="text/csv", headers=self.alice_read).status_code == 403
        resp = self.client.post(url, json={"csv": text}, headers=self.alice)
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()
        assert data["imported"] == 2
        t = self.by_title(pid)
        assert t["Child"]["parent_id"] == t["Top"]["id"]
        assert t["Top"]["key"] == "DEMO-REQ-0001"
        bad = "ref,parent_ref,title\nA,A,Self\n"
        # self-parent rows are invalid: importing all valid rows fails with 422
        resp = self.client.post(url, json={"csv": bad}, headers=self.alice)
        assert resp.status_code == 422
        resp = self.client.post(url, json={"csv": "a,b\n1,2\n"}, headers=self.alice)
        assert resp.status_code == 422
        resp = self.client.post(url, json={"csv": text, "refs": ["B"] }, headers=self.alice)
        assert resp.status_code == 201 and resp.get_json()["imported"] == 1

    def test_export_template_csv(self):
        ids = self.build()
        resp = self.client.get(f"/api/v1/projects/SRC/export/template.csv", headers=self.alice_read)
        assert resp.status_code == 200
        assert resp.mimetype == "text/csv"
        text = resp.get_data(as_text=True)
        rows = parse(text)
        assert [r["title"] for r in rows] == ["A", "B", "C", "D"]
        assert "SRC-REQ" not in text and "Gone" not in text
        assert self.client.get("/api/v1/projects/NOPE/export/template.csv", headers=self.alice).status_code == 404

    def test_duplicate_api(self):
        ids = self.build()
        url = "/api/v1/projects/SRC/duplicate"
        assert self.client.post(url, json={"name": "N"}, headers=self.alice_read).status_code == 403
        resp = self.client.post(url, json={"name": "Api Clone", "key": "APIC"}, headers=self.alice)
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()
        assert data["project"]["key"] == "APIC"
        assert data["summary"]["requirements_cloned"] == 4
        assert data["summary"]["links_cloned"] == 2
        assert data["summary"]["links_skipped"] == 2
        assert data["summary"]["requirements_skipped_deleted"] == 1
        assert resp.headers["Location"].endswith(f"/api/v1/projects/{data['project']['id']}")
        assert self.client.post(url, json={"name": "Other2", "key": "APIC"}, headers=self.alice).status_code == 409
        assert self.client.post(url, json={"name": "Api Clone"}, headers=self.alice).status_code == 409
        assert self.client.post(url, json={"name": "Z", "key": "!"}, headers=self.alice).status_code == 422
        assert self.client.post(url, json={"name": "Z", "extra": 1}, headers=self.alice).status_code == 400
        assert self.client.post("/api/v1/projects/999/duplicate", json={"name": "Z"}, headers=self.alice).status_code == 404

    def test_session_auth_requires_csrf_for_writes(self):
        app = make_app(csrf=True)
        drop(self.app)
        self.app = app
        self.ids = seed_users(app)
        self.client = app.test_client()
        pid = self.project()
        c = CsrfClient(self.client)
        c.post("/login", data={"username": "alice", "password": USER_PASSWORD})
        resp = self.client.post(f"/api/v1/projects/{pid}/duplicate", json={"name": "S1", "key": "SS1"})
        assert resp.status_code == 400
        resp = self.client.post(
            f"/api/v1/projects/{pid}/import/csv/preview", json={"csv": "title\nA\n"}
        )
        assert resp.status_code == 400
        html = self.client.get("/api/docs").get_data(as_text=True)
        import re

        m = re.search(r'name="csrf-token" content="([^"]+)"', html)
        assert m
        hdr = {"X-CSRFToken": m.group(1)}
        resp = self.client.post(
            f"/api/v1/projects/{pid}/import/csv/preview", json={"csv": "title\nA\n"}, headers=hdr
        )
        assert resp.status_code == 200
        resp = self.client.post(
            f"/api/v1/projects/{pid}/import/template", json={"template_id": "network-infrastructure"}, headers=hdr
        )
        assert resp.status_code == 201
        resp = self.client.post(f"/api/v1/projects/{pid}/duplicate", json={"name": "S1", "key": "SS1"}, headers=hdr)
        assert resp.status_code == 201
