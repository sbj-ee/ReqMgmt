# Requirements Management

A Flask web application for managing business requirements — compliance, regulatory, business rules, security, and operational — with project grouping, role-based access, and CSV export.

## Features

- **Requirements CRUD** with title, description, priority (Critical/High/Medium/Low), and status tracking (Draft, Active, In Review, Approved, Deprecated)
- **Project grouping** to organize requirements by initiative
- **Category management** with defaults: Compliance, Regulatory, Business Rule, Security, Operational
- **Search and filtering** by status, category, priority, and project
- **CSV export** with the same filter support as the main listing
- **Role-based access** — the first registered user becomes admin; admins manage users and categories
- **Self-service password change** for all users
- **Pagination** across all list views

## Tech Stack

- Python 3 / Flask
- MySQL (via PyMySQL)
- SQLAlchemy ORM + Flask-Login session auth
- Bootstrap 5 frontend with Jinja2 templates

## Setup

### Prerequisites

- Python 3
- MySQL server

### Installation

```bash
git clone https://github.com/sbj-ee/ReqMgmt.git
cd ReqMgmt
pip install -r requirements.txt
```

### Configuration

Copy the example environment file and fill in your database credentials:

```bash
cp .env.example .env
```

Edit `.env`:

```
DB_USER=your_mysql_user
DB_PASSWORD=your_mysql_password
DB_HOST=localhost
DB_NAME=requirements
SECRET_KEY=change-this-to-a-random-string
```

The database and tables are created automatically on first run.

### Running

Development:

```bash
python app.py
```

Production:

```bash
gunicorn --bind 0.0.0.0:5000 --workers 3 wsgi:app
```

## Permissions

| Action | User | Admin |
|---|---|---|
| Create requirements | Yes | Yes |
| Edit/delete own requirements | Yes | Yes |
| Edit/delete any requirement | No | Yes |
| Create projects | Yes | Yes |
| Edit/delete projects | No | Yes |
| Manage categories | No | Yes |
| Manage users | No | Yes |
| Change own password | Yes | Yes |
| Export CSV | Yes | Yes |
