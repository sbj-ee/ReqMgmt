# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Flask web application for business requirements management (compliance, regulatory, business rules) with a MySQL backend, Flask-Login session auth, and Bootstrap 5 frontend.

## Requirements

- Python 3
- MySQL database
- `pip install -r requirements.txt`
- Copy `.env.example` to `.env` and configure database credentials

## Running the Application

```bash
# Development
FLASK_CONFIG=development python app.py

# Production
gunicorn --bind 127.0.0.1:5003 --workers 3 wsgi:app
```

## Architecture

- **app.py**: App factory (`create_app()`), SQLAlchemy models (User, Project, Category, Requirement, RequirementRevision, RequirementLink), all routes
- **rm.py**: Pure RM domain helpers (project/requirement keys, workflow state machine, hierarchy cycle checks & tree builder, HTML-safe revision diff)
- **config.py**: Config classes (Development/Testing/Production) with environment-based DB URIs
- **wsgi.py**: Gunicorn entry point
- **Templates**: Bootstrap 5 + Jinja2, all extend `base.html`

### Models

- **User**: Auth via Flask-Login, roles: `admin` (first registered user) and `user`
- **Project**: Groups requirements; any user can create, admin can edit/delete
- **Category**: Lookup table seeded with defaults (Compliance, Regulatory, Business Rule, Security, Operational); admin-managed
- **Requirement**: Stable `req_key` (`PROJ-REQ-0001`), title, description, project, category, priority (Critical/High/Medium/Low), workflow status (Draft/In Review/Approved/Rejected/Obsolete), hierarchy (`parent_id`, `sort_order`), soft-delete fields, approval metadata, linked to author
- **RequirementRevision**: Immutable revision snapshots on create/edit/transition/delete/restore
- **RequirementLink**: Typed traceability links (`derives_from`, `refines`, `depends_on`, `conflicts_with`) with automatic suspect flagging

### Auth & Permissions

- Session-based via Flask-Login
- `@login_required` on all routes except login, register, and `/health`
- `/register` only works while no user exists (creates the first admin); afterwards admins create users
- All POST forms are CSRF-protected; logout is POST-only
- Requirement edit/delete restricted to author or admin
- User and category management restricted to admin
- Project edit/delete restricted to admin; delete blocked if project has requirements
- Self-service password change for all users

### Database

- MySQL via PyMySQL; database auto-created on first run
- SQLite in-memory for testing config
- Tables auto-created via `db.create_all()` on startup; schema changes are tracked with Flask-Migrate (`migrations/`). Existing databases: `flask --app app db stamp head` once, then `flask --app app db upgrade`.

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```
