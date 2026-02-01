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
python app.py

# Production
gunicorn --bind 0.0.0.0:5000 --workers 3 wsgi:app
```

## Architecture

- **app.py**: App factory (`create_app()`), SQLAlchemy models (User, Project, Category, Requirement), all routes
- **config.py**: Config classes (Development/Testing/Production) with environment-based DB URIs
- **wsgi.py**: Gunicorn entry point
- **Templates**: Bootstrap 5 + Jinja2, all extend `base.html`

### Models

- **User**: Auth via Flask-Login, roles: `admin` (first registered user) and `user`
- **Project**: Groups requirements; any user can create, admin can edit/delete
- **Category**: Lookup table seeded with defaults (Compliance, Regulatory, Business Rule, Security, Operational); admin-managed
- **Requirement**: Title, description, project, category, priority (Critical/High/Medium/Low), status (Draft/Active/In Review/Approved/Deprecated), linked to author

### Auth & Permissions

- Session-based via Flask-Login
- `@login_required` on all routes except login/register
- Requirement edit/delete restricted to author or admin
- User and category management restricted to admin
- Project edit/delete restricted to admin; delete blocked if project has requirements
- Self-service password change for all users

### Database

- MySQL via PyMySQL; database auto-created on first run
- SQLite in-memory for testing config
- Tables auto-created via `db.create_all()` (new columns on existing tables require manual ALTER or migration)
