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
