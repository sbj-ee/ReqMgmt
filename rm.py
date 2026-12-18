"""Domain logic for Requirements Management (v1.2.0).

Pure helpers for stable human-readable IDs, workflow state transitions,
requirement hierarchy & cycle detection, traceability link types, and
HTML-safe revision diffs.
"""

import difflib
import re

# ---------------------------------------------------------------------------
# Stable Human-Readable IDs
# ---------------------------------------------------------------------------

PROJECT_KEY_RE = re.compile(r"^[A-Z0-9]{2,12}$")
UNASSIGNED_PROJECT_KEY = "GEN"


def normalize_project_key(raw):
    """Normalize user-provided project key to stripped uppercase."""
    if not raw:
        return ""
    return str(raw).strip().upper()


def validate_project_key(key):
    """Return an error message if key is invalid, otherwise None."""
    if not key:
        return "Project key is required."
    if not PROJECT_KEY_RE.match(key):
        return "Project key must be 2-12 uppercase letters or digits (A-Z, 0-9)."
    return None


def derive_project_key(name, existing_keys):
    """Derive a unique 2-12 character uppercase alphanumeric key from a project name.

    Used during migration backfill and as a fallback when a Project is created
    without an explicit key.
    """
    existing = {k.upper() for k in existing_keys if k}
    cleaned = re.sub(r"[^A-Za-z0-9\s]+", " ", (name or "")).strip()
    words = [w for w in cleaned.split() if w]

    if len(words) >= 2:
        acronym = "".join(w[0] for w in words).upper()
        if len(acronym) >= 2:
            base = acronym[:8]
        else:
            base = "".join(words).upper()[:8]
    elif len(words) == 1:
        base = words[0].upper()[:8]
    else:
        base = "PRJ"

    base = re.sub(r"[^A-Z0-9]", "", base)
    if len(base) < 2:
        base = (base + "PRJ")[:3]
    base = base[:12]

    if base not in existing and base != UNASSIGNED_PROJECT_KEY:
        return base

    suffix = 2
    while True:
        suffix_str = str(suffix)
        candidate = base[: max(1, 12 - len(suffix_str))] + suffix_str
        if len(candidate) < 2:
            candidate = ("P" + candidate)[:12]
        if candidate not in existing and candidate != UNASSIGNED_PROJECT_KEY:
            return candidate
        suffix += 1


def format_req_key(project_key, seq):
    """Format a stable requirement key such as PROJ-REQ-0001."""
    prefix = normalize_project_key(project_key) or UNASSIGNED_PROJECT_KEY
    return f"{prefix}-REQ-{int(seq):04d}"


# ---------------------------------------------------------------------------
# Approval Workflow State Machine
# ---------------------------------------------------------------------------

WORKFLOW_STATUSES = ["Draft", "In Review", "Approved", "Rejected", "Obsolete"]
ALLOWED_WORKFLOW_STATUSES = frozenset(WORKFLOW_STATUSES)
CREATION_STATUSES = ("Draft", "In Review")

# Legacy v1.1.0 status mapping for Alembic migration 0002.
# Active -> Approved (preserves in-force semantics), Deprecated -> Obsolete.
LEGACY_STATUS_MAP = {
    "Draft": "Draft",
    "In Review": "In Review",
    "Approved": "Approved",
    "Rejected": "Rejected",
    "Obsolete": "Obsolete",
    "Active": "Approved",
    "Deprecated": "Obsolete",
}


def map_legacy_status(status):
    """Map a legacy v1.1.0 status string to a v1.2.0 workflow status."""
    if not status:
        return "Draft"
    return LEGACY_STATUS_MAP.get(str(status).strip(), "Draft")


# (from_status, to_status) -> {"role": "author_or_admin" | "admin", "label": str, "style": str}
WORKFLOW_TRANSITIONS = {
    ("Draft", "In Review"): {
        "role": "author_or_admin",
        "label": "Submit for Review",
        "style": "primary",
    },
    ("Draft", "Obsolete"): {
        "role": "author_or_admin",
        "label": "Mark Obsolete",
        "style": "outline-secondary",
    },
    ("In Review", "Approved"): {
        "role": "admin",
        "label": "Approve",
        "style": "success",
    },
    ("In Review", "Rejected"): {
        "role": "admin",
        "label": "Reject",
        "style": "danger",
    },
    ("In Review", "Draft"): {
        "role": "author_or_admin",
        "label": "Withdraw to Draft",
        "style": "outline-secondary",
    },
    ("Rejected", "Draft"): {
        "role": "author_or_admin",
        "label": "Rework as Draft",
        "style": "secondary",
    },
    ("Rejected", "In Review"): {
        "role": "author_or_admin",
        "label": "Resubmit for Review",
        "style": "primary",
    },
    ("Rejected", "Obsolete"): {
        "role": "admin",
        "label": "Mark Obsolete",
        "style": "outline-secondary",
    },
    ("Approved", "Obsolete"): {
        "role": "admin",
        "label": "Mark Obsolete",
        "style": "outline-danger",
    },
    ("Obsolete", "Draft"): {
        "role": "admin",
        "label": "Reopen as Draft",
        "style": "outline-primary",
    },
}


def can_transition(current_status, target_status, is_author, is_admin):
    """Evaluate whether a workflow transition is valid and permitted.

    Returns (allowed: bool, reason: str | None, http_status: int).
    http_status is 200 when allowed, 400 for invalid state transitions,
    and 403 when the transition exists but the caller lacks permission.
    """
    if target_status not in ALLOWED_WORKFLOW_STATUSES:
        return False, "Invalid target status.", 400
    if current_status == target_status:
        return False, f"Requirement is already in {current_status} status.", 400

    rule = WORKFLOW_TRANSITIONS.get((current_status, target_status))
    if rule is None:
        return (
            False,
            f"Transition from {current_status} to {target_status} is not allowed.",
            400,
        )

    required_role = rule["role"]
    if required_role == "admin":
        if not is_admin:
            return (
                False,
                f"Only an administrator can transition a requirement from "
                f"{current_status} to {target_status}.",
                403,
            )
    elif required_role == "author_or_admin":
        if not (is_author or is_admin):
            return (
                False,
                "Only the requirement author or an administrator can perform this transition.",
                403,
            )

    return True, None, 200


def allowed_transitions(current_status, is_author, is_admin):
    """Return list of allowed transition dicts for UI rendering."""
    result = []
    for (src, dst), meta in WORKFLOW_TRANSITIONS.items():
        if src != current_status:
            continue
        ok, _reason, _code = can_transition(src, dst, is_author, is_admin)
        if ok:
            result.append(
                {
                    "target": dst,
                    "label": meta["label"],
                    "style": meta["style"],
                }
            )
    return result


# ---------------------------------------------------------------------------
# Traceability Link Types
# ---------------------------------------------------------------------------

LINK_TYPES = [
    ("derives_from", "Derives From"),
    ("refines", "Refines"),
    ("depends_on", "Depends On"),
    ("conflicts_with", "Conflicts With"),
]
ALLOWED_LINK_TYPES = frozenset(k for k, _ in LINK_TYPES)
LINK_TYPE_LABELS = dict(LINK_TYPES)


# ---------------------------------------------------------------------------
# Hierarchy & Tree Helpers
# ---------------------------------------------------------------------------

def would_create_cycle(req_id, candidate_parent_id, parent_lookup):
    """Return True if setting parent_id=candidate_parent_id on req_id creates a cycle.

    parent_lookup maps requirement_id -> current parent_id (or None).
    """
    if candidate_parent_id is None:
        return False
    if req_id is not None and candidate_parent_id == req_id:
        return True

    visited = set()
    if req_id is not None:
        visited.add(req_id)

    curr = candidate_parent_id
    while curr is not None:
        if curr in visited:
            return True
        visited.add(curr)
        curr = parent_lookup.get(curr)
    return False


def build_requirement_tree(requirements):
    """Build a flat list of (requirement, depth) tuples ordered as an indented tree.

    Children are ordered by (sort_order, req_key, id). Orphans whose parent is
    not present in the given sequence (e.g., deleted parent) are promoted to
    root level cleanly without loops.
    """
    by_id = {r.id: r for r in requirements}
    children_map = {r.id: [] for r in requirements}
    roots = []

    def sort_key(r):
        return (r.sort_order or 0, r.req_key or "", r.id)

    for req in sorted(requirements, key=sort_key):
        if req.parent_id and req.parent_id in by_id and req.parent_id != req.id:
            children_map[req.parent_id].append(req)
        else:
            roots.append(req)

    ordered = []
    visited = set()

    def walk(node, depth):
        if node.id in visited:
            return
        visited.add(node.id)
        ordered.append((node, depth))
        for child in children_map.get(node.id, []):
            walk(child, depth + 1)

    for root in roots:
        walk(root, 0)

    # Guard against any pre-existing disconnected cycle in legacy data
    for req in sorted(requirements, key=sort_key):
        if req.id not in visited:
            walk(req, 0)

    return ordered


# ---------------------------------------------------------------------------
# Revision Diffing (plain structured data, escaped by Jinja)
# ---------------------------------------------------------------------------

def compute_revision_diff(old_rev, new_rev, category_names=None, req_keys=None):
    """Compare two RequirementRevision objects and return structured diff data.

    All returned values are plain text strings so templates can render them
    through Jinja autoescaping with zero |safe usage.
    """
    category_names = category_names or {}
    req_keys = req_keys or {}

    def cat_label(cid):
        if not cid:
            return "—"
        return category_names.get(cid, f"#{cid}")

    def parent_label(pid):
        if not pid:
            return "—"
        return req_keys.get(pid, f"#{pid}")

    tracked_fields = [
        ("Title", old_rev.title or "", new_rev.title or ""),
        ("Status", old_rev.status or "", new_rev.status or ""),
        ("Priority", old_rev.priority or "", new_rev.priority or ""),
        ("Category", cat_label(old_rev.category_id), cat_label(new_rev.category_id)),
        ("Parent", parent_label(old_rev.parent_id), parent_label(new_rev.parent_id)),
    ]

    field_diffs = []
    for label, before, after in tracked_fields:
        field_diffs.append(
            {
                "field": label,
                "before": before,
                "after": after,
                "changed": before != after,
            }
        )

    old_desc = (old_rev.description or "").splitlines()
    new_desc = (new_rev.description or "").splitlines()
    desc_changed = (old_rev.description or "") != (new_rev.description or "")

    desc_lines = []
    if desc_changed:
        matcher = difflib.SequenceMatcher(None, old_desc, new_desc)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for k in range(i2 - i1):
                    desc_lines.append(
                        {
                            "kind": "equal",
                            "old_no": i1 + k + 1,
                            "new_no": j1 + k + 1,
                            "old_text": old_desc[i1 + k],
                            "new_text": new_desc[j1 + k],
                        }
                    )
            elif tag == "replace":
                max_len = max(i2 - i1, j2 - j1)
                for k in range(max_len):
                    has_old = (i1 + k) < i2
                    has_new = (j1 + k) < j2
                    desc_lines.append(
                        {
                            "kind": "replace",
                            "old_no": (i1 + k + 1) if has_old else None,
                            "new_no": (j1 + k + 1) if has_new else None,
                            "old_text": old_desc[i1 + k] if has_old else "",
                            "new_text": new_desc[j1 + k] if has_new else "",
                        }
                    )
            elif tag == "delete":
                for k in range(i1, i2):
                    desc_lines.append(
                        {
                            "kind": "delete",
                            "old_no": k + 1,
                            "new_no": None,
                            "old_text": old_desc[k],
                            "new_text": "",
                        }
                    )
            elif tag == "insert":
                for k in range(j1, j2):
                    desc_lines.append(
                        {
                            "kind": "insert",
                            "old_no": None,
                            "new_no": k + 1,
                            "old_text": "",
                            "new_text": new_desc[k],
                        }
                    )

    return {
        "field_diffs": field_diffs,
        "description_changed": desc_changed,
        "description_lines": desc_lines,
        "any_changes": desc_changed or any(f["changed"] for f in field_diffs),
    }
