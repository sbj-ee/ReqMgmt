# Changelog

All notable changes to Requirements Manager are documented in this file.
The application version is stored in the top-level `VERSION` file.

## [1.4.0] - 2026-12-18

### Added

- **Built-in starter template packs** stored as plain CSV files in `starter_templates/`: Hardware Engineering (UL / IEC), Embedded / Firmware, Software / Web App, and Network / Infrastructure. Each pack uses `ref` / `parent_ref` columns for its parent-child hierarchy. A starter template can be chosen when creating a project, or opened later from a project's **Starter Templates / Import** page. Both paths show a preview with checkboxes (Select all / Select none) so all rows or only selected rows are imported.
- **CSV import** for any UTF-8 `.csv` file (up to 2 MiB and 2,000 data rows). The preview step shows the detected column mapping (which can be changed), the row count, and per-row errors and warnings: missing title, duplicate `ref`, unknown `parent_ref`, `parent_ref` cycles, and unknown priority (falls back to Medium with a warning). Imported requirements get fresh `PROJ-REQ-xxxx` keys, start in `Draft`, get an initial revision (version 1), and keep their hierarchy. Missing categories are created. Imports are written in one transaction.
- **Export as Template CSV** on every project: active requirements in tree order with portable `ref` / `parent_ref` columns, without project-specific keys, approvals, timestamps, or deleted requirements. Cells that a spreadsheet could treat as a formula (starting with `=`, `+`, `-`, `@`, tab, or carriage return, or with an apostrophe before one) get a leading apostrophe, which the CSV import removes again so exported templates re-import unchanged.
- **Duplicate Project** (project page and projects list): copies a project into a new project with a new name, a new key, and an optional description. Active requirements, their hierarchy, and trace links between them are copied. Copies get fresh `NEWKEY-REQ-xxxx` keys, start in `Draft` without approvals, copied links are not marked suspect, and each copy gets an initial revision (version 1). Deleted requirements and links to other projects or deleted requirements are skipped. The copy runs in one transaction.
- **`/api/v1` endpoints**: `GET /api/v1/templates`, `GET /api/v1/templates/{template_id}`, `POST /api/v1/projects/{ref}/import/template`, `POST /api/v1/projects/{ref}/import/csv/preview`, `POST /api/v1/projects/{ref}/import/csv`, `GET /api/v1/projects/{ref}/export/template.csv`, and `POST /api/v1/projects/{ref}/duplicate`. They use the same logic as the web pages. Write endpoints need a `full` token. The CSV preview never writes, so `read` tokens may call it too. Session-authenticated POST requests need the `X-CSRFToken` header.
- The OpenAPI 3.1.0 document describes the new endpoints and a new `Templates & import` tag.
- **Favicon**: a document-tree icon served as `static/favicon.svg`, a multi-size `static/favicon.ico` (16, 32, and 48 px), and a 180x180 `static/apple-touch-icon.png`. The web pages and `/api/docs` link them, and `/favicon.ico` serves the icon so browsers do not get a 404.
- Request bodies larger than 3 MiB are rejected with HTTP 413.

### Notes

- Verification method, acceptance criteria, tags, and type have no separate fields in the requirement model. On import they are stored as labeled paragraphs at the end of the description, and the template CSV export splits them back into their own columns.
- No database schema changes and no new runtime dependencies.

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
