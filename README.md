# Requirements Management

A Flask web application for managing business requirements — compliance, regulatory, business rules, security, and operational — with project grouping, role-based access, and CSV export.

## Features

- **Stable human-readable IDs** (`PROJ-REQ-0001`) backed by unique project keys (`[A-Z0-9]{2,12}`) and per-project monotonic sequences (immutable once assigned, searchable, and sortable)
- **Revision history, diff, and soft delete** — automatic revision snapshots on every create, edit, workflow transition, soft delete, and restore, with optional change rationale, side-by-side HTML-escaped diffs, and a Trash view with Restore
- **Enforced approval workflow** (`Draft` → `In Review` → `Approved` / `Rejected` / `Obsolete`) with server-side transition and role enforcement; substantive edits to an `Approved` requirement automatically return it to `Draft` for re-review
- **Hierarchy & traceability / suspect links** — same-project parent-child hierarchy with cycle prevention and an indented Project Hierarchy Tree view, typed trace links (`derives_from`, `refines`, `depends_on`, `conflicts_with`), automatic suspect-link flagging on content edits, and a Suspect Links review queue
- **Project grouping** to organize requirements by initiative
- **Category management** with defaults: Compliance, Regulatory, Business Rule, Security, Operational
- **Search, filtering, and column sorting** by key, title, description, status, category, priority, project, and suspect-link status
- **CSV export** including `Req Key`, `Parent Req Key`, `Revision`, `Approved By`, and `Suspect Links` counts (spreadsheet formula injection is neutralized)
- **Role-based access** — the first account created through `/register` becomes the administrator; administrators create all further accounts
- **Self-service password change** for all users
- **Pagination** across all list views
- **Health check** endpoint at `/health`
- **Starter templates, CSV import, and Duplicate Project** — four built-in starter template packs (Hardware Engineering UL/IEC, Embedded/Firmware, Software/Web App, Network/Infrastructure), CSV import with preview, column mapping, and validation, Export as Template CSV, and Duplicate Project (see [Starter templates, CSV import, and Duplicate Project](#starter-templates-csv-import-and-duplicate-project))
- **JSON REST API** under `/api/v1` with per-user Bearer API tokens, an OpenAPI 3.1.0 document, and self-contained `/api/docs` (see [JSON API](#json-api))
- **Version display**: the application version is shown in the footer of every page and reported by `/health`

## Security

- CSRF protection on every POST form (Flask-WTF)
- Public self-registration is disabled once the first administrator account exists
- Login redirect (`?next=`) only accepts same-site relative paths
- Login rate limiting per client IP and per username (HTTP 429 after repeated failures)
- Logout requires a CSRF-protected POST
- Secure session cookies (`HttpOnly`, `SameSite=Lax`, `Secure` in production) with a 12-hour lifetime
- Security headers, including a Content-Security-Policy, on every response
- Server-side validation of priority, status, role, and password length (minimum 8 characters)
- Protection against demoting or deleting yourself as administrator, and against removing the last administrator
- Database schema changes tracked with Flask-Migrate (Alembic)

## Tech Stack

- Python 3 / Flask
- MySQL or MariaDB (via PyMySQL)
- SQLAlchemy ORM, Flask-Migrate, Flask-Login session auth, Flask-WTF CSRF
- Bootstrap 5 frontend with Jinja2 templates

## Setup

### Prerequisites

- Python 3.10+
- MySQL or MariaDB server

### Installation

```bash
git clone https://github.com/sbj-ee/ReqMgmt.git
cd ReqMgmt
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
```

### Configuration

Copy the example environment file and fill in your settings:

```bash
cp .env.example .env
```

| Variable | Purpose |
|---|---|
| `FLASK_CONFIG` | `production` (default) or `development`. Production keeps `DEBUG` off. |
| `SECRET_KEY` | Signs session cookies and CSRF tokens. If unset, a random key is stored in `.secret_key` with mode `0600`. |
| `DATABASE_URL` | Full SQLAlchemy URL, e.g. `mysql+pymysql://reqmgmt_user:change-me@localhost:3306/requirements`. Takes precedence over the `DB_*` variables. |
| `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_NAME` | Alternative database settings. `DB_HOST` defaults to `localhost`, `DB_PORT` to `3306`, `DB_NAME` to `requirements`. Passwords with special characters are escaped safely. |
| `AUTO_CREATE_DB` | `true` (default) runs `CREATE DATABASE IF NOT EXISTS` on startup. Set `false` if the application user only has privileges on an existing database. |
| `USE_PROXY_FIX` | `true` (default in production) trusts `X-Forwarded-*` headers from one reverse-proxy hop. |
| `SESSION_COOKIE_SECURE` | `true` (default in production). Set `false` only for plain-HTTP testing. |

On a fresh installation, create the schema with the migrations (or let the application create the tables on first startup):

```bash
flask --app app db upgrade
```

Then open the application and use `/register` once to create the first administrator account.

### Running

Development:

```bash
FLASK_CONFIG=development python app.py
```

This serves on `127.0.0.1:5003` with debug off unless `FLASK_DEBUG=true` is set.

Production (Gunicorn behind a reverse proxy that terminates HTTPS):

```bash
gunicorn --bind 127.0.0.1:5003 --workers 3 wsgi:app
```

Configure the reverse proxy to pass `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`. See `deploy/reqmgmt.service.example` for a sample systemd unit.

Note: login rate-limit counters are kept in memory per process, so with several Gunicorn workers each worker counts separately.

## Database migrations

Schema changes are managed with Flask-Migrate (Alembic) in `migrations/`.

**Existing installations** created by earlier releases (tables created with `db.create_all()`) already have the baseline schema. Record the baseline as applied once, without changing any tables:

```bash
flask --app app db stamp head
```

After that, apply future migrations with:

```bash
flask --app app db upgrade
```

**New installations** can build the schema directly:

```bash
flask --app app db upgrade
```

## Starter templates, CSV import, and Duplicate Project

Version 1.4.0 adds:

### Starter template packs

Four built-in packs are stored as plain CSV files in `starter_templates/` (listed in `starter_templates/templates.json`):

| Pack | id | Contents |
|---|---|---|
| Hardware Engineering (UL / IEC) | `hardware-ul-iec` | UL/IEC 62368-1 and IEC 61010-1 safety, insulation, creepage and clearance, dielectric withstand (hi-pot), thermal and abnormal operation, flammability and enclosure, EMC/EMI (FCC, CISPR, IEC 61000), ESD, environmental, labeling and compliance documentation |
| Embedded / Firmware | `embedded-firmware` | Power, boot and reset, watchdog supervision, communications, OTA updates and security, fault handling, memory and timing |
| Software / Web App | `software-web-app` | Authentication and RBAC, data integrity and audit, API and OpenAPI, performance and availability, backup and recovery |
| Network / Infrastructure | `network-infrastructure` | Redundancy and high availability, routing, BGP and VLANs, monitoring and alerting, security, TLS and firewall, disaster recovery and change control |

Each pack uses `ref` and `parent_ref` columns to describe its hierarchy. Packs also carry `verification_method` and `acceptance_criteria` columns.

- **When creating a project**: choose a pack in the optional **Starter Template** field. After the project is created, the template preview opens.
- **For an existing project**: open **Starter Templates / Import** on the project page.

The preview lists every row with its hierarchy and validation results. Use the checkboxes, **Select all**, or **Select none** to choose rows, then **Import Selected** or **Import All Valid Rows**. If a selected row's parent is not imported, the row is attached to its nearest imported ancestor, or placed at the top level.

### CSV import

On **Starter Templates / Import**, upload a UTF-8 `.csv` file (up to 2 MiB and 2,000 data rows). Nothing is written until you confirm the preview.

The preview shows the column mapping, the row count, and per-row errors and warnings. Common header names are recognized automatically (`ref`, `parent_ref`, `title`, `description`, `category`, `priority`, `sort_order`, `rationale`, `verification_method`, `acceptance_criteria`, `tags`, `type`, `status`, and aliases such as `name` or `summary` for the title). You can change the mapping and re-validate.

| Condition | Result |
|---|---|
| Missing title, duplicate `ref`, unknown `parent_ref`, `parent_ref` cycle, invalid `ref`, title over 200 characters | Row error. The row cannot be imported. |
| Unknown priority | Warning. Medium is used. |
| `status` other than Draft | Warning. Ignored, because imports start in Draft. |
| No column maps to `title` | File error. Nothing can be imported. |

On import, each requirement gets a fresh `PROJ-REQ-xxxx` key, starts in `Draft`, gets an initial revision (version 1), and keeps its parent-child hierarchy. Missing categories are created (category names are matched case-insensitively). The `rationale` column becomes the initial revision's change rationale. Verification method, acceptance criteria, tags, and type have no separate fields in the requirement model, so they are stored as labeled paragraphs at the end of the description.

### Export as Template CSV

**Export as Template CSV** on a project downloads its active requirements in tree order with portable `ref` / `parent_ref` values (`R1`, `R2`, ...). Project-specific keys, approvals, timestamps, and deleted requirements are left out. The file can be imported into any project. Cells that a spreadsheet could treat as a formula (starting with `=`, `+`, `-`, `@`, tab, or carriage return) get a leading apostrophe. The CSV import removes that apostrophe again, so an exported template re-imports unchanged. The existing requirements export (`/export`) already applies the same protection.

### Duplicate Project

**Duplicate Project** on a project page (or **Duplicate** in the projects list) creates a new project with a new name, a new key (validated and unique; derived from the name if left blank), and an optional description (the source description is kept if left blank). It copies all active requirements, their hierarchy, and trace links between them. Copies get fresh `NEWKEY-REQ-xxxx` keys, start in `Draft` without approvals, copied links are not marked suspect, and each copy gets an initial revision (version 1). Deleted requirements, and links to other projects or to deleted requirements, are skipped. The whole copy is one transaction, so a failure leaves nothing behind.

## JSON API

Version 1.3.0 adds a JSON REST API under `/api/v1`.

- **Interactive docs**: [`/api/docs`](/api/docs) is a self-contained API reference (no CDN) with a "Try it" runner.
- **OpenAPI 3.1.0**: [`/api/openapi.json`](/api/openapi.json) describes every endpoint. Its `info.version` comes from the `VERSION` file.

### API tokens

Each signed-in user can create personal API tokens on the **API Tokens** page (user menu → API Tokens). Choose a name and a scope:

| Scope | Allowed |
|---|---|
| `read` | Read requests only (`GET`, `HEAD`), plus the CSV import preview (`POST .../import/csv/preview`), which never writes |
| `full` | Read and write requests |

The raw token (`rm_...`) is shown only once, right after it is created. Only its SHA-256 hash is stored. A token acts as the user who created it, so it has the same permissions as that user (for example, only administrators can approve requirements). Revoking a token takes effect immediately.

```bash
curl -H "Authorization: Bearer rm_..." https://reqmgmt.example.com/api/v1/requirements?project=DEMO
```

A signed-in browser session can call `/api/v1` as well. Session requests that change data must include the CSRF token in an `X-CSRFToken` header. Bearer-token requests do not use cookies, so they do not need a CSRF token.

Responses are JSON. Errors use the form `{"error": "message"}`, plus a `details` list for validation failures (`422`). Missing, invalid, or revoked credentials return `401`; insufficient scope or permissions return `403`; conflicts such as duplicates return `409`.

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/health` | Public health check with version |
| GET | `/api/v1`, `/api/v1/me`, `/api/v1/token` | API index and current authentication context |
| GET, POST | `/api/v1/projects` | List, create projects |
| GET, PATCH, DELETE | `/api/v1/projects/{id or key}` | Get, update (admin), delete (admin) |
| GET | `/api/v1/projects/{id or key}/tree` | Hierarchy tree with depth |
| GET, POST | `/api/v1/requirements` | List with filters, create (assigns `PROJ-REQ-xxxx`) |
| GET | `/api/v1/requirements/trash` | Soft-deleted requirements |
| GET, PATCH, DELETE | `/api/v1/requirements/{id or key}` | Get, update, soft delete |
| POST | `/api/v1/requirements/{id or key}/move` | Reparent or reorder |
| POST | `/api/v1/requirements/{id or key}/transition` | Workflow transition / approval |
| GET | `/api/v1/requirements/{id or key}/transitions` | Transitions allowed for the caller |
| POST | `/api/v1/requirements/{id or key}/restore` | Restore from Trash |
| GET | `/api/v1/requirements/{id or key}/revisions`, `.../revisions/{n}` | Revision history |
| GET | `/api/v1/requirements/{id or key}/diff?from=&to=` | Diff between revisions |
| GET, POST | `/api/v1/requirements/{id or key}/links` | Links of a requirement, add a link |
| GET, POST | `/api/v1/links` | List, create trace links |
| GET | `/api/v1/links/suspect` | Suspect link review queue |
| GET, DELETE | `/api/v1/links/{id}` | Get, delete a trace link |
| POST | `/api/v1/links/{id}/clear-suspect` | Mark a suspect link as reviewed |
| GET, POST | `/api/v1/categories` | List, create (admin) categories |
| GET, PATCH, DELETE | `/api/v1/categories/{id}` | Get, rename (admin), delete (admin) |
| GET | `/api/v1/users`, `/api/v1/users/{id}` | User list (admin, read only) |
| GET | `/api/v1/templates`, `/api/v1/templates/{template_id}` | List starter template packs, preview one pack |
| POST | `/api/v1/projects/{id or key}/import/template` | Import a starter template, all rows or selected `refs` (`full`) |
| POST | `/api/v1/projects/{id or key}/import/csv/preview` | Preview and validate CSV without writing (`read` or `full`) |
| POST | `/api/v1/projects/{id or key}/import/csv` | Import CSV, all valid rows or selected `refs` (`full`) |
| GET | `/api/v1/projects/{id or key}/export/template.csv` | Download the project as a portable template CSV |
| POST | `/api/v1/projects/{id or key}/duplicate` | Duplicate a project (`full`) |

### Upgrading to 1.4.0

1.4.0 does not change the database schema. No migration is needed, and `flask --app app db current` should still show `0003_api_tokens_v130`. There are no new Python dependencies or environment variables.

1. Deploy the new code, including the new `transfer.py` module and the `starter_templates/` directory.
2. Restart the application.
3. Check `/health` reports `1.4.0`, and that `/favicon.ico` returns the icon.

Request bodies larger than 3 MiB are now rejected with HTTP 413 (CSV imports are limited to 2 MiB and 2,000 data rows).

### Upgrading to 1.3.0

1.3.0 adds one table, `api_tokens`. Existing tables and data are not changed. After deploying the new code, apply the migration:

```bash
flask --app app db upgrade
```

- If the database was never stamped with Alembic (tables created by `db.create_all()`), run `flask --app app db stamp 0002_rm_core_v120` first, then `flask --app app db upgrade`.
- If the upgraded application starts before the migration runs, it creates `api_tokens` itself (`db.create_all()` only adds missing tables). The migration detects the existing table and just records revision `0003_api_tokens_v130`, so the order does not matter.
- Check the result with `flask --app app db current` (should show `0003_api_tokens_v130`).
- To roll back the schema: `flask --app app db downgrade 0002_rm_core_v120` (drops `api_tokens` and all tokens).
- No new Python dependencies or environment variables. Restart the application after deploying.

## Backups

Back up the database regularly, for example:

```bash
mariadb-dump --single-transaction --routines --triggers -u backup_user -p requirements > requirements-$(date +%F).sql
```

Also keep a copy of `.env` (or wherever `SECRET_KEY` is stored) and `.secret_key` if it is used; changing the secret key logs everyone out.

Restore with:

```bash
mariadb -u reqmgmt_user -p requirements < requirements-YYYY-MM-DD.sql
```

## Version

The application version is stored in the top-level `VERSION` file, which is the single source of truth. It is displayed as `v<version>` in the footer of every page (including the login page) and returned in the `version` field of the `GET /health` JSON response. If the `VERSION` file is missing or empty, the version is reported as `unknown`.

When releasing, update `VERSION` together with any release notes.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
pip-audit -r requirements.txt
```

The tests use an in-memory SQLite database and do not need MySQL/MariaDB.

## Permissions

| Action | User | Admin |
|---|---|---|
| Create requirements | Yes | Yes |
| Edit/delete own requirements | Yes | Yes |
| Edit/delete/restore any requirement | No | Yes |
| Approve / reject / obsolete / reopen requirements | No | Yes |
| Create projects | Yes | Yes |
| Edit/delete projects | No | Yes |
| Manage categories | No | Yes |
| Manage users | No | Yes |
| Change own password | Yes | Yes |
| Export CSV | Yes | Yes |
