# Changelog

All notable changes to Requirements Manager are documented in this file.
The application version is stored in the top-level `VERSION` file.

## [1.3.0] - 2026-12-18

### Added

- **JSON REST API under `/api/v1`** covering projects (including the hierarchy tree), requirements (stable `PROJ-REQ-xxxx` keys, filters, hierarchy moves, workflow transitions and approvals, soft delete, restore, and trash), revisions and diffs, trace links (including the suspect queue and clearing suspect flags), categories, and a read-only administrator user list. The API reuses the v1.2.0 business rules and permission checks of the web UI.
- **Per-user API tokens** (`rm_...`) with `read` (GET only) and `full` (read and write) scopes. Only the SHA-256 hash of each token is stored. A token acts as its owner, so the owner's role and authorship rules apply.
- **API Tokens page** (`/tokens`, linked from the user menu): create a token, see the raw token once with a Copy button, list your tokens with prefix, scope, created, last used, and status, and revoke tokens. Create and revoke are CSRF protected.
- `/api/v1` also accepts a signed-in browser session; session write requests must send the `X-CSRFToken` header. Bearer-token requests do not use cookies and are exempt from CSRF.
- **OpenAPI 3.1.0 document** at `/api/openapi.json`, with `info.version` read from `VERSION`.
- **Self-contained API docs** at `/api/docs` with an interactive "Try it" runner that works with a Bearer token or the signed-in session. The page loads only local assets and is served with a strict Content-Security-Policy (no CDN, no inline scripts or styles).
- Health and identity endpoints: `GET /api/v1/health` (public), `GET /api/v1`, `GET /api/v1/me`, and `GET /api/v1/token`.
- Alembic migration `0003_api_tokens_v130` adding the `api_tokens` table (MariaDB 11.8 and SQLite).

### Changed

- API paths return JSON errors of the form `{"error": "..."}` (with a `details` list for validation failures). Web pages keep their HTML error pages.

## [1.2.0] - 2026-12-18

- DOORS-style requirements management core: stable human-readable requirement IDs (`PROJ-REQ-xxxx`) with unique project keys, revision history with diffs, soft delete with Trash and Restore, enforced approval workflow (`Draft`, `In Review`, `Approved`, `Rejected`, `Obsolete`), parent-child hierarchy with a project tree view, and typed trace links with suspect-link flagging and review.
- Alembic migration `0002_rm_core_v120`.

## [1.1.0] - 2026-12-18

- Application version shown in the page footer and returned by `/health`.

## [1.0.0] - 2026-12-18

- Security hardening, deployment configuration fixes, Flask-Migrate migrations (`0001_baseline`), and the pytest suite.
- Earlier: initial Flask application with requirements, projects, categories, user management, role-based access, and CSV export.
