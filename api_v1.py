"""JSON REST API under /api/v1, the OpenAPI document, and the API docs page.

Authentication for /api/v1:
- ``Authorization: Bearer rm_...``: a per-user API token. ``read`` tokens may
  only use safe methods (GET, HEAD, OPTIONS); ``full`` tokens may also write.
  Bearer requests carry no cookies, so they are not subject to CSRF checks.
- Otherwise the signed-in browser session (session cookie). State-changing
  session requests must send the CSRF token in the ``X-CSRFToken`` header.

A token acts as its owner, so the same role and authorship rules as the web UI
apply (administrators vs. authors). Business rules are reused from the web
views through the helpers returned by :func:`register_api`.
"""

import json
from datetime import datetime
from pathlib import Path

from flask import Blueprint, Response, current_app, g, jsonify, render_template, request
from flask_login import current_user
from flask_wtf.csrf import validate_csrf
from sqlalchemy.exc import IntegrityError
from wtforms.validators import ValidationError

import sqlalchemy as sa

import apitokens
from rm import (
    ALLOWED_LINK_TYPES,
    ALLOWED_WORKFLOW_STATUSES,
    CREATION_STATUSES,
    LINK_TYPE_LABELS,
    LINK_TYPES,
    WORKFLOW_STATUSES,
    allowed_transitions,
    build_requirement_tree,
    can_transition,
    compute_revision_diff,
    derive_project_key,
    normalize_project_key,
    validate_project_key,
)


SPEC_PATH = Path(__file__).resolve().parent / "openapi.json"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_PER_PAGE = 200
DEFAULT_PER_PAGE = 50
MAX_BODY_BYTES = 1_000_000
MAX_DESCRIPTION = 65535
MAX_RATIONALE = 10000

DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


class ApiError(Exception):
    def __init__(self, status, message, details=None, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details
        self.headers = headers or {}


def error_response(status, message, details=None, headers=None):
    body = {"error": message}
    if details:
        body["details"] = list(details)
    resp = jsonify(body)
    resp.status_code = status
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Bearer realm="ReqMgmt API"'
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _m():
    import app as app_module

    return app_module


def _iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat() + ("" if v.tzinfo else "Z")
    return str(v)


def _user_ref(user):
    if user is None:
        return None
    return {"id": user.id, "username": user.username}


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

READONLY_POST_SUFFIXES = ("/import/csv/preview",)


def _is_readonly_post(req):
    """POST endpoints that never write (CSV preview) are allowed for read tokens."""
    if req.method != "POST":
        return False
    path = req.path.rstrip("/")
    return path.startswith("/api/v1/projects/") and path.endswith(READONLY_POST_SUFFIXES)


def _authenticate():
    """Authenticate the current /api/v1 request and enforce scope and CSRF."""
    m = _m()
    present, raw = apitokens.bearer_from_request(request)
    g.api_auth_method = None
    g.api_token = None
    g.api_user = None

    if present:
        if raw is None:
            raise ApiError(401, "Invalid Authorization header. Use 'Authorization: Bearer rm_...'.")
        row = apitokens.lookup_token(m.ApiToken, raw)
        if row is None:
            raise ApiError(401, "Invalid or revoked API token.")
        user = m.db.session.get(m.User, row.user_id)
        if user is None:
            raise ApiError(401, "Invalid or revoked API token.")
        if (
            request.method not in SAFE_METHODS
            and row.scope != "full"
            and not _is_readonly_post(request)
        ):
            raise ApiError(403, "This API token is read-only; a full-scope token is required to make changes.")
        apitokens.touch_last_used(m.db, row)
        g.api_auth_method = "bearer"
        g.api_token = row
        g.api_user = user
        g.api_scope = row.scope
        return

    if current_user.is_authenticated:
        if request.method not in SAFE_METHODS and current_app.config.get("WTF_CSRF_ENABLED", True):
            token = request.headers.get("X-CSRFToken") or request.headers.get("X-CSRF-Token")
            try:
                validate_csrf(token)
            except ValidationError:
                raise ApiError(
                    400,
                    "The CSRF token is missing or invalid. Session-authenticated write "
                    "requests must send the X-CSRFToken header.",
                )
        g.api_auth_method = "session"
        g.api_user = current_user._get_current_object()
        g.api_scope = "full"
        return

    raise ApiError(
        401,
        "Authentication required. Send an API token as 'Authorization: Bearer rm_...' "
        "or sign in to the web application.",
    )


def _user():
    return g.api_user


def _require_admin():
    if not _user().is_admin:
        raise ApiError(403, "Administrator privileges are required.")


def _can_manage(req):
    user = _user()
    return user.is_admin or req.author_id == user.id


def _require_manage(req, what="modify"):
    if not _can_manage(req):
        raise ApiError(403, f"Only the requirement author or an administrator can {what} this requirement.")


# ---------------------------------------------------------------------------
# Request parsing helpers
# ---------------------------------------------------------------------------

def json_body(required=True):
    if request.content_length and request.content_length > MAX_BODY_BYTES:
        raise ApiError(413, "Request body is too large.")
    raw = request.get_data(cache=True)
    if not raw:
        if required:
            raise ApiError(400, "A JSON object body is required.")
        return {}
    if not request.is_json:
        raise ApiError(415, "Request body must be JSON (Content-Type: application/json).")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "Request body is not valid JSON.")
    if not isinstance(data, dict):
        raise ApiError(400, "Request body must be a JSON object.")
    return data


def _check_unknown(data, allowed):
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ApiError(400, "Unknown field(s): " + ", ".join(unknown) + ".")


def _str_field(data, name, errors, *, required=False, max_len=None, strip=True, allow_null=False):
    """Read an optional/required string. Returns (present, value)."""
    if name not in data:
        if required:
            errors.append(f"{name} is required.")
        return False, None
    value = data[name]
    if value is None and allow_null:
        return True, None
    if not isinstance(value, str):
        errors.append(f"{name} must be a string.")
        return True, None
    if strip:
        value = value.strip()
    if max_len is not None and len(value) > max_len:
        errors.append(f"{name} must be {max_len} characters or fewer.")
    return True, value


def _int_field(data, name, errors, *, allow_null=True, minimum=None):
    if name not in data:
        return False, None
    value = data[name]
    if value is None and allow_null:
        return True, None
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{name} must be an integer" + (" or null." if allow_null else "."))
        return True, None
    if minimum is not None and value < minimum:
        errors.append(f"{name} must be {minimum} or greater.")
    return True, value


def _raise_validation(errors):
    if errors:
        raise ApiError(422, "Validation failed.", errors)


def _int_arg(name, default=None, minimum=None, maximum=None):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, f"Query parameter {name} must be an integer.")
    if minimum is not None and value < minimum:
        raise ApiError(400, f"Query parameter {name} must be {minimum} or greater.")
    if maximum is not None and value > maximum:
        raise ApiError(400, f"Query parameter {name} must be {maximum} or less.")
    return value


def _bool_arg(name, default=False):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    if raw.lower() in ("1", "true", "yes"):
        return True
    if raw.lower() in ("0", "false", "no"):
        return False
    raise ApiError(400, f"Query parameter {name} must be true or false.")


def _paginate(query):
    page = _int_arg("page", 1, minimum=1)
    per_page = _int_arg("per_page", DEFAULT_PER_PAGE, minimum=1, maximum=MAX_PER_PAGE)
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    meta = {
        "page": page,
        "per_page": per_page,
        "total": pagination.total,
        "pages": pagination.pages,
    }
    return pagination.items, meta


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

def project_json(p, counts=None):
    m = _m()
    data = {
        "id": p.id,
        "name": p.name,
        "key": p.key,
        "description": p.description,
        "next_req_seq": p.next_req_seq,
        "created_at": _iso(p.created_at),
    }
    if counts is not None:
        data["requirement_count"] = counts.get(p.id, 0)
    data["requirement_total"] = p.requirements.count()
    data["key_locked"] = data["requirement_total"] > 0
    return data


def category_json(c, counts=None):
    data = {"id": c.id, "name": c.name}
    if counts is not None:
        data["requirement_count"] = counts.get(c.id, 0)
    return data


def user_json(u):
    return {
        "id": u.id,
        "username": u.username,
        "email": u.email,
        "role": u.role,
        "is_admin": u.is_admin,
        "created_at": _iso(u.created_at),
    }


def requirement_json(r, suspect_counts=None, detail=False):
    m = _m()
    data = {
        "id": r.id,
        "req_key": r.req_key,
        "title": r.title,
        "description": r.description,
        "project_id": r.project_id,
        "project_key": r.project_ref.key if r.project_ref else None,
        "project_name": r.project_ref.name if r.project_ref else None,
        "category_id": r.category_id,
        "category": r.category_ref.name if r.category_ref else None,
        "priority": r.priority,
        "status": r.status,
        "author": _user_ref(r.author),
        "parent_id": r.parent_id,
        "parent_key": r.parent.req_key if r.parent else None,
        "sort_order": r.sort_order,
        "revision_number": r.revision_number,
        "is_deleted": bool(r.is_deleted),
        "deleted_at": _iso(r.deleted_at),
        "approved_by": _user_ref(r.approved_by),
        "approved_at": _iso(r.approved_at),
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
    }
    if suspect_counts is not None:
        data["suspect_link_count"] = suspect_counts.get(r.id, 0)
    if detail:
        user = _user()
        data["deleted_by"] = _user_ref(r.deleted_by) if r.is_deleted else None
        data["can_manage"] = user.is_admin or r.author_id == user.id
        data["allowed_transitions"] = (
            []
            if r.is_deleted
            else allowed_transitions(
                r.status,
                is_author=(r.author_id == user.id),
                is_admin=user.is_admin,
            )
        )
        data["revision_count"] = r.revisions.count()
    return data


def revision_json(rev):
    return {
        "id": rev.id,
        "requirement_id": rev.requirement_id,
        "revision_number": rev.revision_number,
        "action": rev.action,
        "title": rev.title,
        "description": rev.description,
        "category_id": rev.category_id,
        "category": rev.category_ref.name if rev.category_ref else None,
        "priority": rev.priority,
        "status": rev.status,
        "parent_id": rev.parent_id,
        "parent_key": rev.parent_ref.req_key if rev.parent_ref else None,
        "change_rationale": rev.change_rationale,
        "changed_by": _user_ref(rev.changed_by),
        "created_at": _iso(rev.created_at),
    }


def link_json(link):
    return {
        "id": link.id,
        "source_id": link.source_id,
        "source_key": link.source.req_key if link.source else None,
        "target_id": link.target_id,
        "target_key": link.target.req_key if link.target else None,
        "link_type": link.link_type,
        "link_type_label": LINK_TYPE_LABELS.get(link.link_type, link.link_type),
        "is_suspect": bool(link.is_suspect),
        "suspect_reason": link.suspect_reason,
        "suspect_at": _iso(link.suspect_at),
        "created_by": _user_ref(link.created_by),
        "created_at": _iso(link.created_at),
        "cleared_by": _user_ref(link.cleared_by),
        "cleared_at": _iso(link.cleared_at),
    }


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------

def find_requirement(ref):
    """Find a requirement by numeric id or stable key (case-insensitive)."""
    m = _m()
    ref = str(ref).strip()
    if ref.isdigit():
        return m.db.session.get(m.Requirement, int(ref))
    return m.Requirement.query.filter(m.Requirement.req_key == ref.upper()).first()


def get_requirement(ref):
    req = find_requirement(ref)
    if req is None:
        raise ApiError(404, "Requirement not found.")
    return req


def find_project(ref):
    m = _m()
    ref = str(ref).strip()
    if ref.isdigit():
        return m.db.session.get(m.Project, int(ref))
    return m.Project.query.filter_by(key=ref.upper()).first()


def get_project(ref):
    proj = find_project(ref)
    if proj is None:
        raise ApiError(404, "Project not found.")
    return proj


def resolve_requirement_ref(value, field, errors):
    """Resolve an id (int) or key (str) to a requirement id."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        errors.append(f"{field} must be a requirement id or key.")
        return None
    req = find_requirement(value)
    if req is None:
        errors.append(f"{field}: requirement {value!r} does not exist.")
        return None
    return req.id


def commit_or_conflict(message):
    m = _m()
    try:
        m.db.session.commit()
    except IntegrityError:
        m.db.session.rollback()
        raise ApiError(409, message)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_api(app, helpers):
    """Register the API blueprint. helpers exposes web-view business logic."""
    # A fresh Blueprint per app instance, so create_app() can be called repeatedly (tests).
    bp = Blueprint("api", __name__)
    m = _m()
    db = m.db
    Requirement = m.Requirement
    Project = m.Project
    Category = m.Category
    User = m.User
    Revision = m.RequirementRevision
    Link = m.RequirementLink
    record_revision = m.record_revision
    flag_suspect_links = m.flag_suspect_links
    suspect_link_counts = m.suspect_link_counts
    escape_like = m.escape_like
    validate_parent = helpers["validate_parent"]


    @bp.before_request
    def _api_before_request():
        if request.path == "/api/v1/health":
            return None
        if request.method == "OPTIONS" and request.path.startswith("/api/v1"):
            return None
        if request.path == "/api/v1" or request.path.startswith("/api/v1/"):
            _authenticate()
        return None

    @bp.after_request
    def _api_after_request(response):
        if request.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # -- OpenAPI and docs ---------------------------------------------------

    @bp.route("/api/openapi.json")
    def openapi_spec():
        spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
        spec["info"]["version"] = app.config.get("APP_VERSION", "unknown")
        resp = jsonify(spec)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @bp.route("/api/docs")
    def api_docs():
        from flask_wtf.csrf import generate_csrf

        resp = Response(render_template("api_docs.html"))
        resp.headers["Content-Security-Policy"] = DOCS_CSP
        if current_user.is_authenticated:
            # Make sure a CSRF token exists in the session for "Try it" writes.
            generate_csrf()
        return resp

    # -- Health and identity ------------------------------------------------

    @bp.route("/api/v1/health")
    def api_health():
        version = app.config.get("APP_VERSION", "unknown")
        try:
            db.session.execute(db.text("SELECT 1"))
            return jsonify(status="ok", database="ok", version=version), 200
        except Exception:
            db.session.rollback()
            return jsonify(status="error", database="unavailable", version=version), 503

    def _auth_context():
        token = g.api_token
        return {
            "auth_method": g.api_auth_method,
            "scope": g.api_scope,
            "user": user_json(_user()),
            "token": token.to_dict() if token is not None else None,
        }

    @bp.route("/api/v1")
    @bp.route("/api/v1/")
    def api_index():
        endpoints = sorted(
            {
                f"{','.join(sorted(r.methods - {'HEAD', 'OPTIONS'}))} {r.rule}"
                for r in app.url_map.iter_rules()
                if r.rule.startswith("/api/v1")
            }
        )
        data = _auth_context()
        data.update(
            {
                "name": "ReqMgmt API",
                "version": app.config.get("APP_VERSION", "unknown"),
                "openapi": "/api/openapi.json",
                "docs": "/api/docs",
                "endpoints": endpoints,
            }
        )
        return jsonify(data)

    @bp.route("/api/v1/me")
    def api_me():
        return jsonify(_auth_context())

    @bp.route("/api/v1/token")
    def api_token_info():
        return jsonify(_auth_context())

    # -- Projects -----------------------------------------------------------

    def _active_project_counts():
        return dict(
            db.session.query(Requirement.project_id, db.func.count(Requirement.id))
            .filter(Requirement.is_deleted.is_(False))
            .group_by(Requirement.project_id)
            .all()
        )

    @bp.route("/api/v1/projects")
    def projects_list():
        counts = _active_project_counts()
        items = Project.query.order_by(Project.name.asc(), Project.id.asc()).all()
        return jsonify(items=[project_json(p, counts) for p in items], total=len(items))

    def _project_name_error(name):
        if not name:
            return "Project name is required."
        if len(name) > 120:
            return "Project name must be 120 characters or fewer."
        return None

    @bp.route("/api/v1/projects", methods=["POST"])
    def projects_create():
        data = json_body()
        _check_unknown(data, {"name", "key", "description"})
        errors = []
        _p, name = _str_field(data, "name", errors, required=True)
        _p, raw_key = _str_field(data, "key", errors, allow_null=True)
        _p, description = _str_field(data, "description", errors, allow_null=True)
        err = _project_name_error(name or "")
        if err:
            errors.append(err)
        elif Project.query.filter_by(name=name).first():
            _raise_validation(errors)
            raise ApiError(409, "Project name already exists.")
        key = None
        if not errors:
            if raw_key:
                key = normalize_project_key(raw_key)
                err = validate_project_key(key)
                if err:
                    errors.append(err)
                elif Project.query.filter_by(key=key).first():
                    _raise_validation(errors)
                    raise ApiError(409, "Project key already exists.")
            else:
                existing_keys = {row[0] for row in db.session.query(Project.key).all() if row[0]}
                key = derive_project_key(name, existing_keys)
        _raise_validation(errors)
        proj = Project(name=name, key=key, next_req_seq=1, description=description or "")
        db.session.add(proj)
        commit_or_conflict("Project name already exists (or duplicate project key).")
        resp = jsonify(project_json(proj, {}))
        resp.headers["Location"] = f"/api/v1/projects/{proj.id}"
        return resp, 201

    @bp.route("/api/v1/projects/<ref>")
    def projects_get(ref):
        proj = get_project(ref)
        return jsonify(project_json(proj, _active_project_counts()))

    @bp.route("/api/v1/projects/<ref>", methods=["PATCH", "PUT"])
    def projects_update(ref):
        _require_admin()
        proj = get_project(ref)
        data = json_body()
        _check_unknown(data, {"name", "key", "description"})
        errors = []
        has_name, new_name = _str_field(data, "name", errors)
        has_key, raw_key = _str_field(data, "key", errors, allow_null=True)
        has_desc, description = _str_field(data, "description", errors, allow_null=True)
        if has_name:
            err = _project_name_error(new_name or "")
            if err:
                errors.append(err)
            elif Project.query.filter(Project.name == new_name, Project.id != proj.id).first():
                _raise_validation(errors)
                raise ApiError(409, "Project name already exists.")
        else:
            new_name = proj.name
        new_key = proj.key
        conflict = None
        if not errors and has_key and raw_key:
            normalized = normalize_project_key(raw_key)
            if normalized != proj.key:
                if proj.requirements.count() > 0:
                    errors.append("Project key cannot be changed once requirements exist.")
                else:
                    err = validate_project_key(normalized)
                    if err:
                        errors.append(err)
                    elif Project.query.filter(Project.key == normalized, Project.id != proj.id).first():
                        conflict = "Project key already exists."
                    else:
                        new_key = normalized
        _raise_validation(errors)
        if conflict:
            raise ApiError(409, conflict)
        proj.name = new_name
        proj.key = new_key
        if has_desc:
            proj.description = description or ""
        commit_or_conflict("Project name already exists (or duplicate project key).")
        return jsonify(project_json(proj, _active_project_counts()))

    @bp.route("/api/v1/projects/<ref>", methods=["DELETE"])
    def projects_delete(ref):
        _require_admin()
        proj = get_project(ref)
        if proj.requirements.count() > 0:
            raise ApiError(409, "Cannot delete a project that has requirements.")
        db.session.delete(proj)
        db.session.commit()
        return "", 204

    @bp.route("/api/v1/projects/<ref>/tree")
    def projects_tree(ref):
        proj = get_project(ref)
        reqs = (
            proj.requirements.options(*m.REQUIREMENT_LOADS)
            .filter(Requirement.is_deleted.is_(False))
            .all()
        )
        tree_nodes = build_requirement_tree(reqs)
        counts = suspect_link_counts([r.id for r in reqs])
        return jsonify(
            project=project_json(proj, _active_project_counts()),
            items=[
                dict(requirement_json(r, counts), depth=depth) for r, depth in tree_nodes
            ],
            total=len(tree_nodes),
        )

    # -- Categories ---------------------------------------------------------

    def _category_counts():
        return dict(
            db.session.query(Requirement.category_id, db.func.count(Requirement.id))
            .filter(Requirement.is_deleted.is_(False))
            .group_by(Requirement.category_id)
            .all()
        )

    def _category_name_error(name):
        if not name:
            return "Category name is required."
        if len(name) > 80:
            return "Category name must be 80 characters or fewer."
        return None

    def _get_category(category_id):
        cat = db.session.get(Category, category_id)
        if cat is None:
            raise ApiError(404, "Category not found.")
        return cat

    @bp.route("/api/v1/categories")
    def categories_list():
        counts = _category_counts()
        items = Category.query.order_by(Category.name.asc()).all()
        return jsonify(items=[category_json(c, counts) for c in items], total=len(items))

    @bp.route("/api/v1/categories/<int:category_id>")
    def categories_get(category_id):
        return jsonify(category_json(_get_category(category_id), _category_counts()))

    @bp.route("/api/v1/categories", methods=["POST"])
    def categories_create():
        _require_admin()
        data = json_body()
        _check_unknown(data, {"name"})
        errors = []
        _p, name = _str_field(data, "name", errors, required=True)
        err = _category_name_error(name or "")
        if err:
            errors.append(err)
        _raise_validation(errors)
        if Category.query.filter_by(name=name).first():
            raise ApiError(409, "Category already exists.")
        cat = Category(name=name)
        db.session.add(cat)
        commit_or_conflict("Category already exists.")
        resp = jsonify(category_json(cat, {}))
        resp.headers["Location"] = f"/api/v1/categories/{cat.id}"
        return resp, 201

    @bp.route("/api/v1/categories/<int:category_id>", methods=["PATCH", "PUT"])
    def categories_update(category_id):
        _require_admin()
        cat = _get_category(category_id)
        data = json_body()
        _check_unknown(data, {"name"})
        errors = []
        has_name, name = _str_field(data, "name", errors)
        if has_name:
            err = _category_name_error(name or "")
            if err:
                errors.append(err)
            _raise_validation(errors)
            existing = Category.query.filter_by(name=name).first()
            if existing and existing.id != cat.id:
                raise ApiError(409, "Category already exists.")
            cat.name = name
        commit_or_conflict("Category already exists.")
        return jsonify(category_json(cat, _category_counts()))

    @bp.route("/api/v1/categories/<int:category_id>", methods=["DELETE"])
    def categories_delete(category_id):
        _require_admin()
        cat = _get_category(category_id)
        if cat.requirements.count() > 0:
            raise ApiError(409, "Cannot delete a category that has requirements.")
        db.session.delete(cat)
        db.session.commit()
        return "", 204

    # -- Users (read-only, admin) -------------------------------------------

    @bp.route("/api/v1/users")
    def users_list():
        _require_admin()
        items = User.query.order_by(User.username.asc()).all()
        return jsonify(items=[user_json(u) for u in items], total=len(items))

    @bp.route("/api/v1/users/<int:user_id>")
    def users_get(user_id):
        _require_admin()
        user = db.session.get(User, user_id)
        if user is None:
            raise ApiError(404, "User not found.")
        return jsonify(user_json(user))

    # -- Requirements -------------------------------------------------------

    SORT_COLUMNS = {
        "req_key": Requirement.req_key,
        "title": Requirement.title,
        "priority": Requirement.priority,
        "status": Requirement.status,
        "updated_at": Requirement.updated_at,
        "created_at": Requirement.created_at,
        "id": Requirement.id,
    }

    def _resolve_project_filter(raw):
        proj = find_project(raw)
        if proj is None:
            raise ApiError(404, f"Project {raw!r} not found.")
        return proj.id

    def _requirements_query():
        include_deleted = _bool_arg("include_deleted", False)
        only_deleted = _bool_arg("deleted", False)
        query = Requirement.query.options(*m.REQUIREMENT_LOADS)
        if only_deleted:
            query = query.filter(Requirement.is_deleted.is_(True))
        elif not include_deleted:
            query = query.filter(Requirement.is_deleted.is_(False))
        if (only_deleted or include_deleted) and not _user().is_admin:
            # Trash view rule: non-administrators only see their own deleted requirements.
            query = query.filter(
                db.or_(
                    Requirement.is_deleted.is_(False),
                    Requirement.author_id == _user().id,
                )
            )

        search = request.args.get("q", "").strip()
        if search:
            pattern = f"%{escape_like(search)}%"
            query = query.filter(
                db.or_(
                    Requirement.req_key.ilike(pattern, escape="\\"),
                    Requirement.title.ilike(pattern, escape="\\"),
                    Requirement.description.ilike(pattern, escape="\\"),
                )
            )

        status = request.args.get("status", "").strip()
        if status:
            if status not in ALLOWED_WORKFLOW_STATUSES:
                raise ApiError(400, "Query parameter status is not a valid workflow status.")
            query = query.filter(Requirement.status == status)

        priority = request.args.get("priority", "").strip()
        if priority:
            if priority not in m.ALLOWED_PRIORITIES:
                raise ApiError(400, "Query parameter priority is not valid.")
            query = query.filter(Requirement.priority == priority)

        category = _int_arg("category_id", None, minimum=1)
        if category:
            query = query.filter(Requirement.category_id == category)

        project = request.args.get("project", "").strip()
        if project:
            query = query.filter(Requirement.project_id == _resolve_project_filter(project))

        parent = request.args.get("parent", "").strip()
        if parent:
            if parent.lower() in ("none", "root", "null"):
                query = query.filter(Requirement.parent_id.is_(None))
            else:
                parent_req = find_requirement(parent)
                if parent_req is None:
                    raise ApiError(404, f"Parent requirement {parent!r} not found.")
                query = query.filter(Requirement.parent_id == parent_req.id)

        author = request.args.get("author", "").strip()
        if author:
            if author.isdigit():
                query = query.filter(Requirement.author_id == int(author))
            else:
                query = query.join(User, Requirement.author_id == User.id).filter(
                    User.username == author
                )

        if _bool_arg("suspect", False):
            suspect_src = db.session.query(Link.source_id).filter(Link.is_suspect.is_(True))
            suspect_tgt = db.session.query(Link.target_id).filter(Link.is_suspect.is_(True))
            query = query.filter(
                db.or_(Requirement.id.in_(suspect_src), Requirement.id.in_(suspect_tgt))
            )

        sort = request.args.get("sort", "updated_at")
        if sort not in SORT_COLUMNS:
            raise ApiError(
                400,
                "Query parameter sort must be one of: " + ", ".join(sorted(SORT_COLUMNS)) + ".",
            )
        default_dir = "desc" if sort == "updated_at" else "asc"
        sort_dir = request.args.get("dir", default_dir)
        if sort_dir not in ("asc", "desc"):
            raise ApiError(400, "Query parameter dir must be asc or desc.")
        col = SORT_COLUMNS[sort]
        order_expr = col.asc() if sort_dir == "asc" else col.desc()
        return query.order_by(order_expr, Requirement.id.asc())

    def _reload(req_id):
        return (
            Requirement.query.options(*m.REQUIREMENT_LOADS, sa.orm.joinedload(Requirement.deleted_by))
            .filter(Requirement.id == req_id)
            .populate_existing()
            .first()
        )

    def _detail_response(req_id, status=200, warnings=None, extra=None):
        req = _reload(req_id)
        data = requirement_json(req, suspect_link_counts([req.id]), detail=True)
        if warnings:
            data["warnings"] = list(warnings)
        if extra:
            data.update(extra)
        return jsonify(data), status

    @bp.route("/api/v1/requirements")
    def requirements_list():
        items, meta = _paginate(_requirements_query())
        counts = suspect_link_counts([r.id for r in items])
        return jsonify(items=[requirement_json(r, counts) for r in items], **meta)

    @bp.route("/api/v1/requirements/trash")
    def requirements_trash():
        query = Requirement.query.options(*m.REQUIREMENT_LOADS).filter(
            Requirement.is_deleted.is_(True)
        )
        if not _user().is_admin:
            query = query.filter(Requirement.author_id == _user().id)
        query = query.order_by(Requirement.deleted_at.desc(), Requirement.id.desc())
        items, meta = _paginate(query)
        counts = suspect_link_counts([r.id for r in items])
        return jsonify(items=[requirement_json(r, counts) for r in items], **meta)

    @bp.route("/api/v1/requirements/<ref>")
    def requirements_get(ref):
        req = get_requirement(ref)
        children = (
            Requirement.query.filter(
                Requirement.parent_id == req.id, Requirement.is_deleted.is_(False)
            )
            .order_by(Requirement.sort_order.asc(), Requirement.req_key.asc())
            .all()
        )
        return _detail_response(
            req.id,
            extra={
                "children": [
                    {"id": c.id, "req_key": c.req_key, "title": c.title, "status": c.status}
                    for c in children
                ]
            },
        )

    CREATE_FIELDS = {
        "title", "description", "category_id", "project_id", "project", "parent_id",
        "parent", "sort_order", "priority", "status", "change_rationale",
    }
    UPDATE_FIELDS = {
        "title", "description", "category_id", "parent_id", "parent", "sort_order",
        "priority", "status", "project_id", "change_rationale",
    }

    def _project_from_body(data, errors):
        """Resolve project_id / project (id or key) for creation."""
        if "project_id" in data and "project" in data:
            errors.append("Provide either project_id or project, not both.")
            return None
        value = data.get("project_id", data.get("project"))
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            errors.append("project_id must be an integer or project key.")
            return None
        proj = find_project(value)
        if proj is None:
            errors.append("Selected project does not exist.")
            return None
        return proj.id

    def _parent_from_body(data, errors):
        if "parent_id" in data and "parent" in data:
            errors.append("Provide either parent_id or parent, not both.")
            return False, None
        if "parent_id" in data:
            present, value = _int_field(data, "parent_id", errors, allow_null=True, minimum=1)
            return present, value
        if "parent" in data:
            return True, resolve_requirement_ref(data["parent"], "parent", errors)
        return False, None

    def _common_requirement_fields(data, errors, existing=None):
        values = {}
        has_title, title = _str_field(
            data, "title", errors, required=existing is None, max_len=200
        )
        if has_title:
            if not title:
                errors.append("Title is required.")
            values["title"] = title
        has_desc, description = _str_field(
            data, "description", errors, allow_null=True, max_len=MAX_DESCRIPTION
        )
        if has_desc:
            values["description"] = description or ""
        has_cat, category_id = _int_field(data, "category_id", errors, allow_null=True, minimum=1)
        if has_cat:
            values["category_id"] = category_id
        has_parent, parent_id = _parent_from_body(data, errors)
        if has_parent:
            values["parent_id"] = parent_id
        has_sort, sort_order = _int_field(data, "sort_order", errors, allow_null=False)
        if has_sort:
            values["sort_order"] = sort_order
        if "priority" in data:
            priority = data["priority"]
            if priority not in m.ALLOWED_PRIORITIES:
                errors.append("Invalid priority.")
            values["priority"] = priority
        _p, rationale = _str_field(
            data, "change_rationale", errors, allow_null=True, max_len=MAX_RATIONALE
        )
        values["change_rationale"] = rationale or ""
        if "category_id" in values and values["category_id"] and db.session.get(
            Category, values["category_id"]
        ) is None:
            errors.append("Selected category does not exist.")
        return values

    @bp.route("/api/v1/requirements", methods=["POST"])
    def requirements_create():
        data = json_body()
        _check_unknown(data, CREATE_FIELDS)
        errors = []
        values = _common_requirement_fields(data, errors)
        project_id = _project_from_body(data, errors)
        status = data.get("status", "Draft")
        if status not in ALLOWED_WORKFLOW_STATUSES:
            errors.append("Invalid status.")
        elif status not in CREATION_STATUSES:
            errors.append("New requirements must start in Draft or In Review status.")
        priority = values.get("priority", "Medium")
        parent_id = values.get("parent_id")
        if not errors or parent_id is not None:
            parent_err = validate_parent(parent_id, project_id)
            if parent_err and parent_err not in errors:
                errors.append(parent_err)
        _raise_validation(errors)

        req = Requirement(
            title=values["title"],
            description=values.get("description", ""),
            category_id=values.get("category_id"),
            project_id=project_id,
            parent_id=parent_id,
            sort_order=values.get("sort_order") or 0,
            priority=priority,
            status=status,
            author_id=_user().id,
            revision_number=1,
        )
        db.session.add(req)
        db.session.flush()
        record_revision(
            req,
            action="created",
            user_id=_user().id,
            rationale=values["change_rationale"],
            increment=False,
        )
        db.session.commit()
        resp, _status = _detail_response(req.id)
        resp.status_code = 201
        resp.headers["Location"] = f"/api/v1/requirements/{req.id}"
        return resp

    def _apply_update(req, data, move_only=False):
        """Apply an edit exactly as the web edit view does. Returns warnings."""
        user = _user()
        errors = []
        values = _common_requirement_fields(data, errors, existing=req)

        if "project_id" in data:
            submitted = data["project_id"]
            if submitted != req.project_id:
                errors.append(
                    "Project cannot be changed after creation to preserve stable requirement IDs."
                )

        new_status = req.status
        status_code = 422
        if "status" in data:
            submitted_status = data["status"]
            new_status = submitted_status if submitted_status else req.status
            if new_status not in ALLOWED_WORKFLOW_STATUSES:
                errors.append("Invalid status.")
            elif new_status != req.status:
                ok, reason, code = can_transition(
                    req.status,
                    new_status,
                    is_author=(req.author_id == user.id),
                    is_admin=user.is_admin,
                )
                if not ok:
                    errors.append(reason)
                    if code == 403:
                        status_code = 403

        parent_id = values.get("parent_id", req.parent_id)
        parent_err = validate_parent(parent_id, req.project_id, req_id=req.id)
        if parent_err:
            errors.append(parent_err)
        if errors:
            raise ApiError(status_code if status_code == 403 else 422, "Validation failed.", errors)

        title = values.get("title", req.title)
        description = values.get("description", req.description or "")
        priority = values.get("priority", req.priority)
        category_id = values.get("category_id", req.category_id)
        sort_order = values.get("sort_order", req.sort_order)

        content_changed = title != req.title or description != (req.description or "")
        substantive_changed = (
            content_changed
            or priority != req.priority
            or category_id != req.category_id
            or parent_id != req.parent_id
        )
        was_approved = req.status == "Approved"

        req.title = title
        req.description = description
        req.category_id = category_id
        req.parent_id = parent_id
        req.sort_order = sort_order
        req.priority = priority

        rationale = values["change_rationale"]
        warnings = []
        if was_approved and substantive_changed:
            req.status = "Draft"
            req.approved_by_id = None
            req.approved_at = None
            note = "Auto-moved from Approved to Draft due to substantive edit."
            rationale = f"{rationale} ({note})" if rationale else note
            warnings.append(
                "Approved requirement was modified and automatically moved back to Draft for re-review."
            )
        elif new_status != req.status:
            req.status = new_status
            if req.status == "Approved":
                req.approved_by_id = user.id
                req.approved_at = datetime.now(m.timezone.utc)
            else:
                req.approved_by_id = None
                req.approved_at = None

        record_revision(
            req,
            action="updated",
            user_id=user.id,
            rationale=rationale,
            increment=True,
        )
        if content_changed:
            flagged = flag_suspect_links(
                req, f"Updated {req.req_key} to rev {req.revision_number}"
            )
            if flagged:
                warnings.append(
                    f"Requirement updated ({flagged} connected trace link(s) flagged as suspect)."
                )
        db.session.commit()
        return warnings

    def _editable(ref):
        req = get_requirement(ref)
        _require_manage(req, "modify")
        if req.is_deleted:
            raise ApiError(409, "Restore this requirement before editing it.")
        return req

    @bp.route("/api/v1/requirements/<ref>", methods=["PATCH", "PUT"])
    def requirements_update(ref):
        req = _editable(ref)
        data = json_body()
        _check_unknown(data, UPDATE_FIELDS)
        warnings = _apply_update(req, data)
        return _detail_response(req.id, warnings=warnings)

    @bp.route("/api/v1/requirements/<ref>/move", methods=["POST"])
    def requirements_move(ref):
        """Reparent / reorder a requirement within its project (hierarchy move)."""
        req = _editable(ref)
        data = json_body()
        _check_unknown(data, {"parent_id", "parent", "sort_order", "change_rationale"})
        if not ({"parent_id", "parent", "sort_order"} & set(data)):
            raise ApiError(422, "Validation failed.", ["Provide parent_id, parent, or sort_order."])
        warnings = _apply_update(req, data, move_only=True)
        return _detail_response(req.id, warnings=warnings)

    @bp.route("/api/v1/requirements/<ref>/transition", methods=["POST"])
    def requirements_transition(ref):
        req = get_requirement(ref)
        if req.is_deleted:
            raise ApiError(409, "Cannot change status of a deleted requirement.")
        data = json_body()
        _check_unknown(data, {"target_status", "status", "change_rationale"})
        errors = []
        target_status = data.get("target_status", data.get("status"))
        if not isinstance(target_status, str) or not target_status.strip():
            errors.append("target_status is required.")
            target_status = ""
        target_status = target_status.strip()
        _p, rationale = _str_field(
            data, "change_rationale", errors, allow_null=True, max_len=MAX_RATIONALE
        )
        _raise_validation(errors)
        user = _user()
        ok, reason, code = can_transition(
            req.status,
            target_status,
            is_author=(req.author_id == user.id),
            is_admin=user.is_admin,
        )
        if not ok:
            raise ApiError(code, reason)

        old_status = req.status
        req.status = target_status
        if target_status == "Approved":
            req.approved_by_id = user.id
            req.approved_at = datetime.now(m.timezone.utc)
        elif old_status == "Approved" or target_status == "Draft":
            req.approved_by_id = None
            req.approved_at = None

        transition_note = f"{old_status} -> {target_status}"
        full_rationale = f"{transition_note}: {rationale}" if rationale else transition_note
        record_revision(
            req,
            action="status_changed",
            user_id=user.id,
            rationale=full_rationale,
            increment=True,
        )
        db.session.commit()
        return _detail_response(req.id)

    @bp.route("/api/v1/requirements/<ref>/transitions")
    def requirements_transitions(ref):
        req = get_requirement(ref)
        user = _user()
        transitions = (
            []
            if req.is_deleted
            else allowed_transitions(
                req.status,
                is_author=(req.author_id == user.id),
                is_admin=user.is_admin,
            )
        )
        return jsonify(
            requirement_id=req.id,
            req_key=req.req_key,
            status=req.status,
            workflow_statuses=list(WORKFLOW_STATUSES),
            allowed_transitions=transitions,
        )

    @bp.route("/api/v1/requirements/<ref>", methods=["DELETE"])
    def requirements_delete(ref):
        req = get_requirement(ref)
        _require_manage(req, "delete")
        if req.is_deleted:
            raise ApiError(409, "Requirement is already deleted.")
        data = json_body(required=False)
        _check_unknown(data, {"change_rationale"})
        errors = []
        _p, rationale = _str_field(
            data, "change_rationale", errors, allow_null=True, max_len=MAX_RATIONALE
        )
        _raise_validation(errors)
        req.is_deleted = True
        req.deleted_at = datetime.now(m.timezone.utc)
        req.deleted_by_id = _user().id
        record_revision(
            req,
            action="deleted",
            user_id=_user().id,
            rationale=rationale or "Soft-deleted requirement.",
            increment=True,
        )
        db.session.commit()
        return _detail_response(req.id)

    @bp.route("/api/v1/requirements/<ref>/restore", methods=["POST"])
    def requirements_restore(ref):
        req = get_requirement(ref)
        _require_manage(req, "restore")
        if not req.is_deleted:
            raise ApiError(409, "Requirement is not deleted.")
        data = json_body(required=False)
        _check_unknown(data, {"change_rationale"})
        errors = []
        _p, rationale = _str_field(
            data, "change_rationale", errors, allow_null=True, max_len=MAX_RATIONALE
        )
        _raise_validation(errors)
        req.is_deleted = False
        req.deleted_at = None
        req.deleted_by_id = None
        record_revision(
            req,
            action="restored",
            user_id=_user().id,
            rationale=rationale or "Restored requirement from Trash.",
            increment=True,
        )
        db.session.commit()
        return _detail_response(req.id)

    # -- Revisions and diff -------------------------------------------------

    def _revisions_query(req):
        from sqlalchemy.orm import joinedload

        return Revision.query.options(
            joinedload(Revision.changed_by),
            joinedload(Revision.category_ref),
            joinedload(Revision.parent_ref),
        ).filter_by(requirement_id=req.id)

    @bp.route("/api/v1/requirements/<ref>/revisions")
    def revisions_list(ref):
        req = get_requirement(ref)
        revs = _revisions_query(req).order_by(Revision.revision_number.desc()).all()
        return jsonify(
            requirement_id=req.id,
            req_key=req.req_key,
            current_revision=req.revision_number,
            items=[revision_json(r) for r in revs],
            total=len(revs),
        )

    @bp.route("/api/v1/requirements/<ref>/revisions/<int:revision_number>")
    def revisions_get(ref, revision_number):
        req = get_requirement(ref)
        rev = _revisions_query(req).filter(Revision.revision_number == revision_number).first()
        if rev is None:
            raise ApiError(404, "Revision not found.")
        return jsonify(revision_json(rev))

    def _rev_arg(*names):
        for name in names:
            value = _int_arg(name, None, minimum=1)
            if value is not None:
                return value
        return None

    @bp.route("/api/v1/requirements/<ref>/diff")
    def revisions_diff(ref):
        req = get_requirement(ref)
        revisions = (
            Revision.query.filter_by(requirement_id=req.id)
            .order_by(Revision.revision_number.asc())
            .all()
        )
        if len(revisions) < 2:
            raise ApiError(409, "At least two revisions are required to view a diff.")
        by_num = {r.revision_number: r for r in revisions}
        to_num = _rev_arg("to", "to_rev") or revisions[-1].revision_number
        from_num = _rev_arg("from", "from_rev")
        if from_num is None:
            earlier = [r.revision_number for r in revisions if r.revision_number < to_num]
            from_num = earlier[-1] if earlier else revisions[0].revision_number
        old_rev = by_num.get(from_num)
        new_rev = by_num.get(to_num)
        if old_rev is None or new_rev is None:
            raise ApiError(404, "Revision not found.")

        cat_ids = {c for c in (old_rev.category_id, new_rev.category_id) if c}
        cat_names = (
            dict(db.session.query(Category.id, Category.name).filter(Category.id.in_(cat_ids)).all())
            if cat_ids
            else {}
        )
        parent_ids = {p for p in (old_rev.parent_id, new_rev.parent_id) if p}
        parent_keys = (
            dict(
                db.session.query(Requirement.id, Requirement.req_key)
                .filter(Requirement.id.in_(parent_ids))
                .all()
            )
            if parent_ids
            else {}
        )
        diff = compute_revision_diff(
            old_rev, new_rev, category_names=cat_names, req_keys=parent_keys
        )
        return jsonify(
            requirement_id=req.id,
            req_key=req.req_key,
            from_revision=revision_json(
                _revisions_query(req).filter(Revision.revision_number == from_num).first()
            ),
            to_revision=revision_json(
                _revisions_query(req).filter(Revision.revision_number == to_num).first()
            ),
            available_revisions=[r.revision_number for r in revisions],
            diff=diff,
        )

    # -- Trace links --------------------------------------------------------

    def _links_query():
        from sqlalchemy.orm import joinedload

        return Link.query.options(
            joinedload(Link.source),
            joinedload(Link.target),
            joinedload(Link.created_by),
            joinedload(Link.cleared_by),
        )

    def _link_owner(link):
        user = _user()
        if user.is_admin:
            return True
        source = db.session.get(Requirement, link.source_id)
        target = db.session.get(Requirement, link.target_id)
        return (source is not None and source.author_id == user.id) or (
            target is not None and target.author_id == user.id
        )

    def _get_link(link_id):
        link = db.session.get(Link, link_id)
        if link is None:
            raise ApiError(404, "Trace link not found.")
        return link

    @bp.route("/api/v1/links")
    def links_list():
        query = _links_query()
        project = request.args.get("project", "").strip()
        if project:
            project_id = _resolve_project_filter(project)
            ids = db.session.query(Requirement.id).filter(Requirement.project_id == project_id)
            query = query.filter(db.or_(Link.source_id.in_(ids), Link.target_id.in_(ids)))
        requirement = request.args.get("requirement", "").strip()
        if requirement:
            req = find_requirement(requirement)
            if req is None:
                raise ApiError(404, f"Requirement {requirement!r} not found.")
            query = query.filter(db.or_(Link.source_id == req.id, Link.target_id == req.id))
        link_type = request.args.get("link_type", "").strip()
        if link_type:
            if link_type not in ALLOWED_LINK_TYPES:
                raise ApiError(400, "Query parameter link_type is not valid.")
            query = query.filter(Link.link_type == link_type)
        if request.args.get("suspect", "") != "":
            query = query.filter(Link.is_suspect.is_(_bool_arg("suspect")))
        if not _bool_arg("include_deleted", False):
            active = db.session.query(Requirement.id).filter(Requirement.is_deleted.is_(False))
            query = query.filter(Link.source_id.in_(active), Link.target_id.in_(active))
        items, meta = _paginate(query.order_by(Link.id.asc()))
        return jsonify(
            items=[link_json(l) for l in items],
            link_types=[{"value": k, "label": v} for k, v in LINK_TYPES],
            **meta,
        )

    @bp.route("/api/v1/links/suspect")
    def links_suspect():
        src_alias = sa.orm.aliased(Requirement)
        tgt_alias = sa.orm.aliased(Requirement)
        query = (
            _links_query()
            .join(src_alias, Link.source_id == src_alias.id)
            .join(tgt_alias, Link.target_id == tgt_alias.id)
            .filter(
                Link.is_suspect.is_(True),
                src_alias.is_deleted.is_(False),
                tgt_alias.is_deleted.is_(False),
            )
            .order_by(Link.suspect_at.desc(), Link.id.desc())
        )
        items, meta = _paginate(query)
        return jsonify(items=[link_json(l) for l in items], **meta)

    @bp.route("/api/v1/links/<int:link_id>")
    def links_get(link_id):
        link = _get_link(link_id)
        return jsonify(link_json(_links_query().filter(Link.id == link.id).one()))

    @bp.route("/api/v1/requirements/<ref>/links")
    def requirement_links(ref):
        req = get_requirement(ref)
        outgoing = (
            _links_query().filter(Link.source_id == req.id).order_by(Link.id.asc()).all()
        )
        incoming = (
            _links_query().filter(Link.target_id == req.id).order_by(Link.id.asc()).all()
        )
        return jsonify(
            requirement_id=req.id,
            req_key=req.req_key,
            outgoing=[link_json(l) for l in outgoing],
            incoming=[link_json(l) for l in incoming],
            link_types=[{"value": k, "label": v} for k, v in LINK_TYPES],
        )

    @bp.route("/api/v1/links", methods=["POST"])
    @bp.route("/api/v1/requirements/<ref>/links", methods=["POST"])
    def links_create(ref=None):
        data = json_body()
        _check_unknown(data, {"source_id", "source", "target_id", "target", "link_type"})
        errors = []
        if ref is None:
            if "source_id" in data and "source" in data:
                errors.append("Provide either source_id or source, not both.")
            source_value = data.get("source_id", data.get("source"))
            if source_value is None:
                errors.append("source_id (or source) is required.")
                req = None
            else:
                source_id = resolve_requirement_ref(source_value, "source", errors)
                req = db.session.get(Requirement, source_id) if source_id else None
        else:
            req = get_requirement(ref)
        if "target_id" in data and "target" in data:
            errors.append("Provide either target_id or target, not both.")
        target_value = data.get("target_id", data.get("target"))
        target_id = None
        if target_value is None:
            errors.append("Please select a target requirement.")
        else:
            target_id = resolve_requirement_ref(target_value, "target", errors)
        link_type = data.get("link_type")
        if not isinstance(link_type, str) or link_type.strip() not in ALLOWED_LINK_TYPES:
            errors.append("Invalid link type.")
        else:
            link_type = link_type.strip()
        _raise_validation(errors)

        _require_manage(req, "add links to")
        if req.is_deleted:
            raise ApiError(409, "Cannot add links to a deleted requirement.")
        if target_id == req.id:
            raise ApiError(422, "Validation failed.", ["A requirement cannot link to itself."])
        target = db.session.get(Requirement, target_id)
        if target is None or target.is_deleted:
            raise ApiError(422, "Validation failed.", ["Target requirement does not exist."])
        existing = Link.query.filter_by(
            source_id=req.id, target_id=target.id, link_type=link_type
        ).first()
        if existing:
            raise ApiError(409, "This trace link already exists.")
        link = Link(
            source_id=req.id,
            target_id=target.id,
            link_type=link_type,
            created_by_id=_user().id,
        )
        db.session.add(link)
        commit_or_conflict("This trace link already exists.")
        resp = jsonify(link_json(_links_query().filter(Link.id == link.id).one()))
        resp.headers["Location"] = f"/api/v1/links/{link.id}"
        return resp, 201

    @bp.route("/api/v1/links/<int:link_id>", methods=["DELETE"])
    def links_delete(link_id):
        link = _get_link(link_id)
        if not _link_owner(link):
            raise ApiError(
                403,
                "Only an author of a linked requirement or an administrator can remove this trace link.",
            )
        db.session.delete(link)
        db.session.commit()
        return "", 204

    @bp.route("/api/v1/links/<int:link_id>/clear-suspect", methods=["POST"])
    def links_clear_suspect(link_id):
        link = _get_link(link_id)
        if not _link_owner(link):
            raise ApiError(
                403,
                "Only an author of a linked requirement or an administrator can clear this suspect link.",
            )
        link.is_suspect = False
        link.cleared_by_id = _user().id
        link.cleared_at = datetime.now(m.timezone.utc)
        db.session.commit()
        return jsonify(link_json(_links_query().filter(Link.id == link.id).one()))

    # Bearer-token requests to /api/v1 carry no cookies, so CSRF does not apply
    # to them; session-authenticated writes are checked in _authenticate().
    # -- Starter templates, CSV import/export, duplicate project (v1.4.0) ------

    import transfer

    def _transfer_call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except transfer.TransferError as err:
            db.session.rollback()
            raise ApiError(err.status, err.message, err.details or None)

    def _commit_transfer(message):
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            raise ApiError(409, message)
        except Exception:
            db.session.rollback()
            raise

    def _csv_payload(require_template=False):
        """Read CSV text (and options) from raw text/csv, multipart, or JSON.

        Returns (csv_text, column_map, refs, template_id).
        """
        ctype = (request.mimetype or "").lower()
        column_map = None
        refs = None
        template_id = None
        if ctype in ("text/csv", "application/csv", "text/plain"):
            raw = request.get_data(cache=True)
            text = _transfer_call(transfer.decode_csv_bytes, raw)
        elif ctype == "multipart/form-data":
            upload = request.files.get("file") or request.files.get("csv_file")
            if upload is not None and upload.filename:
                text = _transfer_call(
                    transfer.decode_csv_bytes, upload.read(transfer.MAX_CSV_BYTES + 1)
                )
            elif request.form.get("csv"):
                text = request.form.get("csv")
            elif not require_template:
                raise ApiError(400, "Multipart requests must include a CSV file in the 'file' field.")
            else:
                text = None
            if request.form.get("column_map"):
                try:
                    column_map = json.loads(request.form.get("column_map"))
                except ValueError:
                    raise ApiError(400, "column_map form field must be a JSON object.")
            if "refs" in request.form:
                raw_refs = request.form.get("refs", "")
                try:
                    refs = json.loads(raw_refs)
                except ValueError:
                    refs = [r.strip() for r in raw_refs.split(",") if r.strip()]
            template_id = request.form.get("template_id") or None
        elif request.is_json:
            data = json_body(required=True)
            _check_unknown(data, {"csv", "column_map", "refs", "template_id"})
            text = data.get("csv")
            if text is not None and not isinstance(text, str):
                raise ApiError(422, "Validation failed.", ["csv must be a string."])
            if text is None and not require_template:
                raise ApiError(422, "Validation failed.", ["csv is required."])
            column_map = data.get("column_map")
            if "refs" in data and data["refs"] is not None:
                refs = data["refs"]
                if not isinstance(refs, list):
                    raise ApiError(422, "Validation failed.", ["refs must be a list of ref strings."])
            template_id = data.get("template_id")
            if template_id is not None and not isinstance(template_id, str):
                raise ApiError(422, "Validation failed.", ["template_id must be a string."])
        else:
            raise ApiError(
                415,
                "Unsupported Content-Type. Send text/csv, multipart/form-data, or application/json.",
            )
        if text is not None and len(text.encode("utf-8")) > transfer.MAX_CSV_BYTES:
            raise ApiError(413, "The CSV data is too large (limit 2 MiB).")
        return text, column_map, refs, template_id

    @bp.route("/api/v1/templates")
    def templates_list():
        items = transfer.list_templates()
        return jsonify(items=items, total=len(items))

    @bp.route("/api/v1/templates/<template_id>")
    def templates_get(template_id):
        meta, text = _transfer_call(transfer.load_template, template_id)
        preview = _transfer_call(transfer.build_preview, text)
        data = transfer.public_preview(preview)
        data["template"] = meta
        return jsonify(data)

    @bp.route("/api/v1/projects/<ref>/import/template", methods=["POST"])
    def projects_import_template(ref):
        proj = get_project(ref)
        if request.is_json:
            data = json_body()
            _check_unknown(data, {"template_id", "refs"})
            template_id = data.get("template_id")
            refs = data.get("refs")
            if not isinstance(template_id, str) or not template_id.strip():
                raise ApiError(422, "Validation failed.", ["template_id is required and must be a string."])
            if refs is not None and not isinstance(refs, list):
                raise ApiError(422, "Validation failed.", ["refs must be a list of ref strings."])
        else:
            _text, _cm, refs, template_id = _csv_payload(require_template=True)
            if not template_id:
                raise ApiError(422, "Validation failed.", ["template_id is required."])
        meta, text = _transfer_call(transfer.load_template, template_id)
        preview = _transfer_call(transfer.build_preview, text)
        result = _transfer_call(
            transfer.import_rows, proj, preview, refs, _user().id, "starter template " + meta["name"]
        )
        _commit_transfer("The import could not be saved because of a conflict. Nothing was imported.")
        result["project"] = project_json(proj, _active_project_counts())
        result["template"] = meta
        return jsonify(result), 201

    def _preview_response(proj, text, column_map):
        preview = _transfer_call(transfer.build_preview, text, column_map)
        data = transfer.public_preview(preview)
        data["project"] = {"id": proj.id, "key": proj.key, "name": proj.name}
        return jsonify(data)

    @bp.route("/api/v1/projects/<ref>/import/csv/preview", methods=["POST"])
    def projects_import_csv_preview(ref):
        proj = get_project(ref)
        text, column_map, _refs, _tid = _csv_payload()
        return _preview_response(proj, text, column_map)

    @bp.route("/api/v1/projects/<ref>/import/csv", methods=["POST"])
    def projects_import_csv(ref):
        proj = get_project(ref)
        text, column_map, refs, _tid = _csv_payload()
        preview = _transfer_call(transfer.build_preview, text, column_map)
        if preview["errors"]:
            raise ApiError(422, "The CSV cannot be imported.", preview["errors"])
        result = _transfer_call(transfer.import_rows, proj, preview, refs, _user().id, "CSV file")
        _commit_transfer("The import could not be saved because of a conflict. Nothing was imported.")
        result["project"] = project_json(proj, _active_project_counts())
        return jsonify(result), 201

    @bp.route("/api/v1/projects/<ref>/export/template.csv")
    def projects_export_template(ref):
        proj = get_project(ref)
        return Response(
            transfer.export_template_csv(proj),
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=" + transfer.template_export_filename(proj)
            },
        )

    @bp.route("/api/v1/projects/<ref>/duplicate", methods=["POST"])
    def projects_duplicate(ref):
        proj = get_project(ref)
        data = json_body()
        _check_unknown(data, {"name", "key", "description"})
        new_project, summary = _transfer_call(
            transfer.duplicate_project,
            proj,
            data.get("name"),
            data.get("key"),
            data.get("description"),
            _user().id,
        )
        _commit_transfer("Project name already exists (or duplicate project key). Nothing was duplicated.")
        resp = jsonify(
            project=project_json(new_project, _active_project_counts()),
            source={"id": proj.id, "key": proj.key, "name": proj.name},
            summary=summary,
        )
        resp.headers["Location"] = "/api/v1/projects/%d" % new_project.id
        return resp, 201

    m.csrf.exempt(bp)
    app.register_blueprint(bp)


def register_error_handlers(app):
    from flask_wtf.csrf import CSRFError

    def _is_api():
        return request.path == "/api/v1" or request.path.startswith("/api/v1/")

    @app.errorhandler(ApiError)
    def _handle_api_error(err):
        return error_response(err.status, err.message, err.details, err.headers)

    @app.errorhandler(CSRFError)
    def _handle_csrf_error(error):
        if _is_api():
            return error_response(
                400,
                "The CSRF token is missing or invalid. Session-authenticated write "
                "requests must send the X-CSRFToken header.",
            )
        return (
            render_template(
                "error.html",
                code=400,
                message="The form submission could not be verified (invalid or "
                "missing CSRF token). Please go back, reload the page, and try again.",
            ),
            400,
        )

    @app.errorhandler(404)
    def _handle_404(err):
        if _is_api():
            return error_response(404, "No such API endpoint or resource.")
        return err

    @app.errorhandler(405)
    def _handle_405(err):
        if _is_api():
            resp = error_response(405, "Method not allowed for this endpoint.")
            allowed = getattr(err, "valid_methods", None)
            if allowed:
                resp.headers["Allow"] = ", ".join(sorted(allowed))
            return resp
        return err

    @app.errorhandler(413)
    def _handle_413(err):
        if _is_api():
            return error_response(413, "Request body is too large.")
        return (
            render_template(
                "error.html",
                code=413,
                message="The uploaded file or request is too large. Please use a smaller file.",
            ),
            413,
        )
