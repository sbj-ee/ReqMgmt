"""Starter templates, CSV import/export, and project duplication (v1.4.0).

Shared service layer used by both the web views and the /api/v1 endpoints.
Functions that write add rows to the session and flush, but never commit;
the caller commits (or rolls back) so each operation is one transaction.
"""

import csv
import io
import json
import re
from collections import Counter, OrderedDict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "starter_templates"
TEMPLATE_INDEX = TEMPLATE_DIR / "templates.json"

# Portable template CSV columns (no project-specific ids, approvals, or timestamps).
TEMPLATE_COLUMNS = [
    "ref",
    "parent_ref",
    "title",
    "description",
    "category",
    "priority",
    "sort_order",
    "rationale",
    "verification_method",
    "acceptance_criteria",
    "tags",
]

IMPORT_FIELDS = TEMPLATE_COLUMNS + ["req_type", "status"]

FIELD_ALIASES = {
    "ref": "ref", "id": "ref", "reference": "ref", "ref_id": "ref", "row_ref": "ref",
    "parent_ref": "parent_ref", "parent": "parent_ref", "parent_id": "parent_ref",
    "parent_reference": "parent_ref",
    "title": "title", "name": "title", "summary": "title", "requirement": "title",
    "description": "description", "text": "description", "details": "description",
    "requirement_text": "description", "body": "description",
    "category": "category", "categories": "category",
    "priority": "priority", "prio": "priority",
    "sort_order": "sort_order", "order": "sort_order", "position": "sort_order",
    "rationale": "rationale", "reason": "rationale", "change_rationale": "rationale",
    "verification_method": "verification_method", "verification": "verification_method",
    "verification_methods": "verification_method",
    "acceptance_criteria": "acceptance_criteria", "acceptance": "acceptance_criteria",
    "tags": "tags", "tag": "tags", "labels": "tags", "keywords": "tags",
    "req_type": "req_type", "type": "req_type", "requirement_type": "req_type",
    "status": "status",
}

# Fields with no dedicated column in the requirement model. They are appended to
# the description as labeled trailing paragraphs so no information is lost, and
# split back out again by the template CSV export.
SECTION_FIELDS = [
    ("verification_method", "Verification method"),
    ("acceptance_criteria", "Acceptance criteria"),
    ("tags", "Tags"),
    ("req_type", "Type"),
]
SECTION_LABELS = {label: field for field, label in SECTION_FIELDS}

MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 2000
MAX_TITLE = 200
MAX_CATEGORY = 80
MAX_TEXT = 60000
MAX_RATIONALE = 10000

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class TransferError(Exception):
    """A user-facing problem with an import, export, or duplication request.

    status is the HTTP status the API returns; web views flash the message.
    """

    def __init__(self, message, status=400, details=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details or []


def _m():
    import app as app_module

    return app_module


# ---------------------------------------------------------------------------
# Formula-injection guard (round-trip safe)
# ---------------------------------------------------------------------------

def _looks_guarded(rest):
    return bool(rest) and (
        rest[0] in CSV_FORMULA_PREFIXES
        or rest.lstrip()[:1] in CSV_FORMULA_PREFIXES
        or rest[0] == "'"
    )


def csv_guard(value):
    """Prefix an apostrophe to cells a spreadsheet could treat as a formula."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return text
    if (
        text[0] in CSV_FORMULA_PREFIXES
        or text.lstrip()[:1] in CSV_FORMULA_PREFIXES
        or (text[0] == "'" and _looks_guarded(text[1:]))
    ):
        return "'" + text
    return text


def csv_unguard(value):
    """Reverse csv_guard so an exported template re-imports unchanged."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith("'") and _looks_guarded(text[1:]):
        return text[1:]
    return text


# ---------------------------------------------------------------------------
# Starter template packs
# ---------------------------------------------------------------------------

def _read_index():
    try:
        index = json.loads(TEMPLATE_INDEX.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return index if isinstance(index, list) else []


def list_templates():
    """Return metadata for every built-in starter template pack."""
    packs = []
    for entry in _read_index():
        tid = str(entry.get("id", ""))
        if not TEMPLATE_ID_RE.match(tid):
            continue
        path = TEMPLATE_DIR / (tid + ".csv")
        if not path.is_file():
            continue
        _headers, rows, _lines = parse_csv_text(path.read_text(encoding="utf-8"))
        categories = []
        for row in rows:
            cat = (row.get("category") or "").strip()
            if cat and cat not in categories:
                categories.append(cat)
        packs.append(
            {
                "id": tid,
                "name": entry.get("name", tid),
                "description": entry.get("description", ""),
                "file": "starter_templates/" + tid + ".csv",
                "row_count": len(rows),
                "categories": categories,
            }
        )
    return packs


def load_template(template_id):
    """Return (metadata, csv_text) for a built-in pack, or raise TransferError(404)."""
    template_id = (template_id or "").strip()
    for meta in list_templates():
        if meta["id"] == template_id:
            return meta, (TEMPLATE_DIR / (template_id + ".csv")).read_text(encoding="utf-8")
    raise TransferError("Starter template " + repr(template_id) + " was not found.", 404)


# ---------------------------------------------------------------------------
# CSV parsing and column mapping
# ---------------------------------------------------------------------------

def decode_csv_bytes(raw):
    if raw is None:
        raise TransferError("No CSV data was provided.")
    if len(raw) > MAX_CSV_BYTES:
        raise TransferError("The CSV file is too large (limit 2 MiB).", 413)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TransferError("The CSV file must be UTF-8 encoded text.")


def _normalize_header(header):
    return re.sub(r"[^a-z0-9]+", "_", (header or "").strip().lower()).strip("_")


def parse_csv_text(text):
    """Parse CSV text. Returns (headers, rows keyed by header, physical line numbers)."""
    if text is None:
        raise TransferError("No CSV data was provided.")
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise TransferError("The CSV data is too large (limit 2 MiB).", 413)
    text = text.lstrip("\ufeff")
    if not text.strip():
        raise TransferError("The CSV file is empty.")
    if "\x00" in text:
        raise TransferError("The CSV file contains binary data.")
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        headers = next(reader)
    except StopIteration:
        raise TransferError("The CSV file is empty.")
    except csv.Error as exc:
        raise TransferError("The CSV file could not be parsed: " + str(exc) + ".")
    headers = [h.strip() for h in headers]
    if not any(headers):
        raise TransferError("The CSV file has no header row.")
    rows = []
    lines = []
    try:
        for record in reader:
            if not any(cell.strip() for cell in record):
                continue
            if len(rows) >= MAX_CSV_ROWS:
                raise TransferError(
                    "The CSV file has more than %d data rows. Split it into smaller files." % MAX_CSV_ROWS,
                    413,
                )
            row = {}
            for i, header in enumerate(headers):
                if not header or header in row:
                    continue
                row[header] = record[i] if i < len(record) else ""
            rows.append(row)
            lines.append(reader.line_num)
    except csv.Error as exc:
        raise TransferError("The CSV file could not be parsed: " + str(exc) + ".")
    if not rows:
        raise TransferError("The CSV file has a header row but no data rows.")
    return headers, rows, lines


def detect_column_map(headers, column_map=None):
    """Map CSV headers to import fields.

    column_map (optional) maps a CSV header to a field name, or to "" / null /
    "ignore" to skip that column. Returns (mapping header -> field|None, warnings, errors).
    """
    warnings, errors = [], []
    mapping = OrderedDict()
    used = {}
    overrides = {}
    if column_map is not None:
        if not isinstance(column_map, dict):
            raise TransferError("column_map must be an object mapping CSV column names to fields.")
        for src, dst in column_map.items():
            if dst is not None and not isinstance(dst, str):
                errors.append("column_map value for " + repr(src) + " must be a field name or null.")
                continue
            dst_norm = _normalize_header(dst or "")
            if dst_norm in ("", "ignore", "skip", "none", "null"):
                overrides[src] = None
            elif (dst or "").strip().lower() in IMPORT_FIELDS:
                overrides[src] = (dst or "").strip().lower()
            elif dst_norm in FIELD_ALIASES:
                overrides[src] = FIELD_ALIASES[dst_norm]
            else:
                errors.append(
                    "column_map: unknown field " + repr(dst) + " for column " + repr(src)
                    + ". Valid fields: " + ", ".join(IMPORT_FIELDS) + "."
                )
        for src in column_map:
            if src not in headers:
                warnings.append("column_map: column " + repr(src) + " is not in the CSV header.")

    for header in headers:
        if not header:
            continue
        if header in mapping:
            warnings.append("Duplicate column " + repr(header) + " is ignored.")
            continue
        if header in overrides:
            field = overrides[header]
        else:
            field = FIELD_ALIASES.get(_normalize_header(header))
        if field and field in used:
            warnings.append(
                "Column " + repr(header) + " also maps to " + field + "; column "
                + repr(used[field]) + " is used instead."
            )
            field = None
        if field:
            used[field] = header
        mapping[header] = field
    if "title" not in used and not errors:
        errors.append("No column maps to 'title'. Map a column to title to continue.")
    return mapping, warnings, errors


# ---------------------------------------------------------------------------
# Preview and validation
# ---------------------------------------------------------------------------

def _clean(value):
    return csv_unguard((value or "").strip())


def compose_description(values):
    """Description plus labeled sections for fields without their own column."""
    # Keep leading/trailing whitespace (for example a leading tab) so guarded
    # formula-like cells round-trip exactly.
    parts = [(values.get("description") or "")]
    for field, label in SECTION_FIELDS:
        val = (values.get(field) or "").strip()
        if val:
            parts.append(label + ": " + val)
    return "\n\n".join(p for p in parts if p)


def split_description(description):
    """Inverse of compose_description. Returns (base_description, {field: value})."""
    paragraphs = re.split(r"\n\s*\n", description or "")
    extras = {}
    while paragraphs:
        last = paragraphs[-1].strip()
        match = re.match(r"^([A-Za-z ]+):[ \t]*(.*)$", last, re.S)
        if match and match.group(1).strip() in SECTION_LABELS and match.group(2).strip():
            field = SECTION_LABELS[match.group(1).strip()]
            if field in extras:
                break
            extras[field] = match.group(2).strip()
            paragraphs.pop()
        else:
            break
    if not extras:
        return (description or ""), extras
    return "\n\n".join(paragraphs).rstrip(), extras


ROW_FIELDS = [
    "ref", "parent_ref", "title", "description", "category", "priority", "sort_order",
    "rationale", "verification_method", "acceptance_criteria", "tags", "req_type", "status",
]


def build_preview(text, column_map=None):
    """Parse and validate CSV text without writing anything."""
    m = _m()
    headers, rows, lines = parse_csv_text(text)
    mapping, warnings, errors = detect_column_map(headers, column_map)
    priorities = {p.lower(): p for p in m.Requirement.PRIORITIES}

    out_rows = []
    for idx, (raw, line) in enumerate(zip(rows, lines)):
        values = {}
        for header, field in mapping.items():
            if field:
                values[field] = _clean(raw.get(header, ""))
        row = {f: values.get(f, "") for f in ROW_FIELDS}
        row.update({"row": idx + 1, "line": line, "errors": [], "warnings": []})
        out_rows.append(row)

    generated = 0
    for row in out_rows:
        if not row["ref"]:
            generated += 1
            row["ref"] = "row-%d" % row["row"]
        if not REF_RE.match(row["ref"]):
            row["errors"].append(
                "ref must be 1-64 characters: letters, digits, '.', '_' or '-', starting with a letter or digit."
            )
    if generated:
        warnings.append("%d row(s) had no ref; refs row-N were assigned from the row number." % generated)

    ref_counts = Counter(r["ref"] for r in out_rows)
    for row in out_rows:
        if ref_counts[row["ref"]] > 1:
            row["errors"].append("Duplicate ref " + repr(row["ref"]) + ".")
        if not row["title"]:
            row["errors"].append("Title is missing.")
        elif len(row["title"]) > MAX_TITLE:
            row["errors"].append("Title is longer than %d characters." % MAX_TITLE)
        pr = row["priority"]
        if not pr:
            row["priority_value"] = "Medium"
        elif pr.lower() in priorities:
            row["priority_value"] = priorities[pr.lower()]
        else:
            row["priority_value"] = "Medium"
            row["warnings"].append(
                "Unknown priority " + repr(pr) + "; Medium will be used. Valid: "
                + ", ".join(m.Requirement.PRIORITIES) + "."
            )
        so = row["sort_order"]
        row["sort_order_value"] = None
        if so:
            try:
                row["sort_order_value"] = int(so)
            except ValueError:
                row["warnings"].append("Sort order " + repr(so) + " is not an integer; file order will be used.")
        if len(row["category"]) > MAX_CATEGORY:
            row["errors"].append("Category is longer than %d characters." % MAX_CATEGORY)
        if row["status"] and row["status"].lower() != "draft":
            row["warnings"].append(
                "Status " + repr(row["status"]) + " is ignored; imported requirements start in Draft."
            )
        row["description_value"] = compose_description(row)
        if len(row["description_value"]) > MAX_TEXT:
            row["errors"].append("Description is longer than %d characters." % MAX_TEXT)
        if len(row["rationale"]) > MAX_RATIONALE:
            row["errors"].append("Rationale is longer than %d characters." % MAX_RATIONALE)

    by_ref = {}
    for row in out_rows:
        by_ref.setdefault(row["ref"], row)
    for row in out_rows:
        parent = row["parent_ref"]
        if parent and parent not in by_ref:
            row["errors"].append("Unknown parent_ref " + repr(parent) + ".")
        elif parent and parent == row["ref"]:
            row["errors"].append("A row cannot be its own parent.")

    state = {}

    def visit(ref, stack):
        state[ref] = 1
        stack.append(ref)
        parent = by_ref[ref]["parent_ref"]
        if parent and parent in by_ref and parent != ref:
            if state.get(parent) == 1:
                cycle = stack[stack.index(parent):]
                msg = "parent_ref cycle: " + " -> ".join(cycle + [parent]) + "."
                for cref in cycle:
                    if msg not in by_ref[cref]["errors"]:
                        by_ref[cref]["errors"].append(msg)
            elif state.get(parent) is None:
                visit(parent, stack)
        stack.pop()
        state[ref] = 2

    for row in out_rows:
        if state.get(row["ref"]) is None and ref_counts[row["ref"]] == 1:
            visit(row["ref"], [])

    def depth(ref):
        d = 0
        seen = {ref}
        parent = by_ref[ref]["parent_ref"]
        while parent and parent in by_ref and parent not in seen:
            seen.add(parent)
            d += 1
            parent = by_ref[parent]["parent_ref"]
        return d

    existing_categories = {c.name.lower() for c in m.Category.query.all()}
    new_categories = []
    for row in out_rows:
        row["depth"] = 0 if ref_counts[row["ref"]] > 1 else depth(row["ref"])
        row["valid"] = not row["errors"]
        cat = row["category"]
        if cat and len(cat) <= MAX_CATEGORY and cat.lower() not in existing_categories and cat not in new_categories:
            new_categories.append(cat)
    if new_categories:
        warnings.append("New categories will be created: " + ", ".join(new_categories) + ".")

    error_rows = sum(1 for r in out_rows if r["errors"])
    warning_rows = sum(1 for r in out_rows if r["warnings"])
    return {
        "columns": [h for h in headers if h],
        "column_map": dict(mapping),
        "row_count": len(out_rows),
        "valid_count": len(out_rows) - error_rows,
        "error_count": error_rows,
        "warning_count": warning_rows,
        "errors": errors,
        "warnings": warnings,
        "new_categories": new_categories,
        "rows": out_rows,
        "can_import": not errors and error_rows < len(out_rows),
    }


def public_preview(preview):
    """Preview without internal *_value keys, safe to return as JSON."""
    data = {k: v for k, v in preview.items() if k != "rows"}
    data["rows"] = [
        {k: v for k, v in row.items() if not k.endswith("_value")} for row in preview["rows"]
    ]
    return data


# ---------------------------------------------------------------------------
# Selection and import
# ---------------------------------------------------------------------------

def resolve_selection(preview, refs):
    """Return (rows to import in parents-first order, parent_of, notes).

    refs None means every valid row. A selected row whose parent is not
    imported is attached to its nearest imported ancestor (or the top level).
    """
    rows = preview["rows"]
    by_ref = {}
    for row in rows:
        by_ref.setdefault(row["ref"], row)
    if refs is None:
        chosen = {r["ref"] for r in rows if r["valid"]}
    else:
        if not isinstance(refs, (list, tuple)) or not all(isinstance(x, str) for x in refs):
            raise TransferError("refs must be a list of ref strings.", 422)
        chosen = set()
        unknown = []
        for ref in refs:
            ref = ref.strip()
            if ref in by_ref:
                chosen.add(ref)
            elif ref:
                unknown.append(ref)
        if unknown:
            raise TransferError(
                "Unknown ref(s) in selection: " + ", ".join(sorted(set(unknown))) + ".", 422
            )
        if not chosen:
            raise TransferError("No rows were selected for import.", 422)
        bad = sorted(r for r in chosen if not by_ref[r]["valid"])
        if bad:
            raise TransferError(
                "Selected row(s) have errors and cannot be imported: " + ", ".join(bad) + ".", 422
            )
    if not chosen:
        raise TransferError("There are no valid rows to import.", 422, preview["errors"])

    notes = []
    parent_of = {}
    for ref in chosen:
        parent = by_ref[ref]["parent_ref"]
        if parent and parent not in chosen:
            ancestor = parent
            seen = set()
            while ancestor and ancestor not in chosen and ancestor in by_ref and ancestor not in seen:
                seen.add(ancestor)
                ancestor = by_ref[ancestor]["parent_ref"]
            if ancestor and ancestor in chosen:
                parent_of[ref] = ancestor
                notes.append(ref + ": parent " + parent + " was not imported; attached to " + ancestor + ".")
            else:
                parent_of[ref] = None
                notes.append(ref + ": parent " + parent + " was not imported; imported at the top level.")
        else:
            parent_of[ref] = parent or None

    ordered = []
    placed = set()
    remaining = [r for r in rows if r["ref"] in chosen]
    while remaining:
        progressed = False
        next_remaining = []
        for row in remaining:
            p = parent_of[row["ref"]]
            if p is None or p in placed:
                ordered.append(row)
                placed.add(row["ref"])
                progressed = True
            else:
                next_remaining.append(row)
        if not progressed:
            raise TransferError("The selected rows contain a parent_ref cycle.", 422)
        remaining = next_remaining
    return ordered, parent_of, notes


def _categories_lookup_or_create(names):
    m = _m()
    existing = {c.name.lower(): c for c in m.Category.query.all()}
    created = []
    for name in names:
        if name and name.lower() not in existing:
            cat = m.Category(name=name)
            m.db.session.add(cat)
            existing[name.lower()] = cat
            created.append(name)
    m.db.session.flush()
    return existing, created


def import_rows(project, preview, refs, user_id, source_label):
    """Import preview rows into project. Flushes but does not commit."""
    m = _m()
    if preview["errors"]:
        raise TransferError("The CSV cannot be imported.", 422, preview["errors"])
    ordered, parent_of, notes = resolve_selection(preview, refs)
    categories, created = _categories_lookup_or_create([r["category"] for r in ordered])
    id_by_ref = {}
    created_reqs = []
    for position, row in enumerate(ordered, start=1):
        cat = categories.get(row["category"].lower()) if row["category"] else None
        parent_ref = parent_of[row["ref"]]
        req = m.Requirement(
            title=row["title"],
            description=row["description_value"] or None,
            category_id=cat.id if cat is not None else None,
            project_id=project.id,
            parent_id=id_by_ref.get(parent_ref) if parent_ref else None,
            sort_order=row["sort_order_value"] if row["sort_order_value"] is not None else position,
            priority=row["priority_value"],
            status="Draft",
            author_id=user_id,
            revision_number=1,
        )
        m.db.session.add(req)
        m.db.session.flush()
        id_by_ref[row["ref"]] = req.id
        rationale = row["rationale"] or ("Imported from " + source_label + " (ref " + row["ref"] + ").")
        m.record_revision(req, action="created", user_id=user_id, rationale=rationale, increment=False)
        created_reqs.append((row["ref"], req))
    m.db.session.flush()
    return {
        "imported": len(created_reqs),
        "skipped": preview["row_count"] - len(created_reqs),
        "categories_created": created,
        "notes": notes,
        "requirements": [
            {"ref": ref, "id": req.id, "req_key": req.req_key, "parent_id": req.parent_id}
            for ref, req in created_reqs
        ],
    }


# ---------------------------------------------------------------------------
# Template CSV export
# ---------------------------------------------------------------------------



def _creation_rationales(req_ids):
    m = _m()
    if not req_ids:
        return {}
    rows = (
        m.db.session.query(
            m.RequirementRevision.requirement_id, m.RequirementRevision.change_rationale
        )
        .filter(
            m.RequirementRevision.requirement_id.in_(req_ids),
            m.RequirementRevision.revision_number == 1,
        )
        .all()
    )
    return {rid: (rat or "") for rid, rat in rows}


def active_requirements_in_tree_order(project):
    from rm import build_requirement_tree

    m = _m()
    reqs = project.requirements.filter(m.Requirement.is_deleted.is_(False)).all()
    return [r for r, _depth in build_requirement_tree(reqs)]


def template_csv_rows(project):
    """Portable template rows for a project's active requirements in tree order."""
    ordered = active_requirements_in_tree_order(project)
    ref_by_id = {r.id: "R%d" % i for i, r in enumerate(ordered, start=1)}
    rationales = _creation_rationales([r.id for r in ordered])
    out = []
    for req in ordered:
        base, extras = split_description(req.description or "")
        rationale = rationales.get(req.id, "")
        if rationale.startswith("Imported from ") and rationale.endswith(").") and " (ref " in rationale:
            rationale = ""
        if rationale.startswith("Duplicated from ") and " in project " in rationale:
            rationale = ""
        out.append(
            {
                "ref": ref_by_id[req.id],
                "parent_ref": ref_by_id.get(req.parent_id, "") if req.parent_id else "",
                "title": req.title or "",
                "description": base,
                "category": req.category_ref.name if req.category_ref else "",
                "priority": req.priority or "",
                "sort_order": str(req.sort_order if req.sort_order is not None else 0),
                "rationale": rationale,
                "verification_method": extras.get("verification_method", ""),
                "acceptance_criteria": extras.get("acceptance_criteria", ""),
                "tags": extras.get("tags", ""),
            }
        )
    return out


def export_template_csv(project):
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(TEMPLATE_COLUMNS)
    for row in template_csv_rows(project):
        writer.writerow([csv_guard(row.get(col, "")) for col in TEMPLATE_COLUMNS])
    return output.getvalue()


def template_export_filename(project):
    key = re.sub(r"[^A-Za-z0-9_-]", "", project.key or "") or "project"
    return key + "-template.csv"


# ---------------------------------------------------------------------------
# Duplicate project
# ---------------------------------------------------------------------------

def validate_new_project(name, raw_key):
    """Validate name/key for a new project. Returns (name, key or None)."""
    from rm import normalize_project_key, validate_project_key

    m = _m()
    errors = []
    if name is not None and not isinstance(name, str):
        errors.append("name must be a string.")
        name = ""
    name = (name or "").strip()
    if not name:
        errors.append("Project name is required.")
    elif len(name) > 120:
        errors.append("Project name must be 120 characters or fewer.")
    if raw_key is not None and not isinstance(raw_key, str):
        errors.append("key must be a string.")
        raw_key = ""
    if errors:
        raise TransferError("Validation failed.", 422, errors)
    if m.Project.query.filter_by(name=name).first():
        raise TransferError("Project name already exists.", 409)
    key = None
    if raw_key and raw_key.strip():
        key = normalize_project_key(raw_key)
        err = validate_project_key(key)
        if err:
            raise TransferError("Validation failed.", 422, [err])
        if m.Project.query.filter_by(key=key).first():
            raise TransferError("Project key already exists.", 409)
    return name, key


def duplicate_project(source, name, raw_key, description, user_id):
    """Clone source into a new project. Flushes but does not commit.

    Returns (new_project, summary).
    """
    from rm import derive_project_key

    m = _m()
    name, key = validate_new_project(name, raw_key)
    if description is not None and not isinstance(description, str):
        raise TransferError("Validation failed.", 422, ["description must be a string."])
    if description is None or not description.strip():
        description = source.description or ""
    else:
        description = description.strip()
    if key is None:
        existing = {row[0] for row in m.db.session.query(m.Project.key).all() if row[0]}
        key = derive_project_key(name, existing)
    new_project = m.Project(name=name, key=key, next_req_seq=1, description=description)
    m.db.session.add(new_project)
    m.db.session.flush()

    ordered = active_requirements_in_tree_order(source)
    id_map = {}
    for req in ordered:
        parent_id = id_map.get(req.parent_id) if req.parent_id else None
        clone = m.Requirement(
            title=req.title,
            description=req.description,
            category_id=req.category_id,
            project_id=new_project.id,
            parent_id=parent_id,
            sort_order=req.sort_order,
            priority=req.priority,
            status="Draft",
            author_id=user_id,
            revision_number=1,
            approved_by_id=None,
            approved_at=None,
            is_deleted=False,
        )
        m.db.session.add(clone)
        m.db.session.flush()
        id_map[req.id] = clone.id
        m.record_revision(
            clone,
            action="created",
            user_id=user_id,
            rationale="Duplicated from " + req.req_key + " in project " + source.key + ".",
            increment=False,
        )
    links_cloned = 0
    links_skipped = 0
    if id_map:
        ids = list(id_map)
        links = m.RequirementLink.query.filter(
            m.db.or_(m.RequirementLink.source_id.in_(ids), m.RequirementLink.target_id.in_(ids))
        ).all()
        for link in links:
            if link.source_id in id_map and link.target_id in id_map:
                m.db.session.add(
                    m.RequirementLink(
                        source_id=id_map[link.source_id],
                        target_id=id_map[link.target_id],
                        link_type=link.link_type,
                        is_suspect=False,
                        created_by_id=user_id,
                    )
                )
                links_cloned += 1
            else:
                links_skipped += 1
    m.db.session.flush()
    deleted_count = source.requirements.filter(m.Requirement.is_deleted.is_(True)).count()
    return new_project, {
        "requirements_cloned": len(id_map),
        "links_cloned": links_cloned,
        "links_skipped": links_skipped,
        "requirements_skipped_deleted": deleted_count,
    }
