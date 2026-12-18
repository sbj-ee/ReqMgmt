"""Add DOORS-style RM core schema for v1.2.0.

Adds:
- Stable human-readable IDs (projects.key, projects.next_req_seq, requirements.req_key)
- Revision history & soft delete (requirement_revisions table, requirements.revision_number,
  is_deleted, deleted_at, deleted_by_id)
- Enforced approval workflow metadata (requirements.approved_by_id, approved_at) and
  legacy status backfill (Active -> Approved, Deprecated -> Obsolete)
- Hierarchy & typed traceability/suspect links (requirements.parent_id, sort_order,
  requirement_links table)

Revision ID: 0002_rm_core_v120
Revises: 0001_baseline
Create Date: 2026-12-18 00:00:00.000000
"""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from rm import UNASSIGNED_PROJECT_KEY, derive_project_key, format_req_key, map_legacy_status

# revision identifiers, used by Alembic.
revision = "0002_rm_core_v120"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade():
    # 1. Add nullable/defaulted columns on projects first so we can backfill existing rows.
    with op.batch_alter_table("projects") as batch_op:
        batch_op.add_column(sa.Column("key", sa.String(length=12), nullable=True))
        batch_op.add_column(
            sa.Column("next_req_seq", sa.Integer(), nullable=False, server_default="1")
        )

    # 2. Add new columns on requirements (req_key nullable until backfilled).
    with op.batch_alter_table("requirements") as batch_op:
        batch_op.add_column(sa.Column("req_key", sa.String(length=32), nullable=True))
        batch_op.add_column(
            sa.Column("revision_number", sa.Integer(), nullable=False, server_default="1")
        )
        batch_op.add_column(
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("deleted_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("deleted_by_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("approved_by_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("approved_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("parent_id", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0")
        )

    # 3. Create requirement_revisions and requirement_links tables.
    op.create_table(
        "requirement_revisions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("requirement_id", sa.Integer(), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("priority", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=True),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("change_rationale", sa.Text(), nullable=True),
        sa.Column("changed_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["requirement_id"],
            ["requirements.id"],
            name="fk_req_revisions_requirement_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name="fk_req_revisions_category_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["requirements.id"],
            name="fk_req_revisions_parent_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["changed_by_id"],
            ["users.id"],
            name="fk_req_revisions_changed_by_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "requirement_id", "revision_number", name="uq_req_revisions_req_rev"
        ),
    )
    op.create_index(
        "ix_req_revisions_requirement_id",
        "requirement_revisions",
        ["requirement_id"],
        unique=False,
    )

    op.create_table(
        "requirement_links",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("link_type", sa.String(length=32), nullable=False),
        sa.Column("is_suspect", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("suspect_reason", sa.String(length=255), nullable=True),
        sa.Column("suspect_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("cleared_by_id", sa.Integer(), nullable=True),
        sa.Column("cleared_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["requirements.id"],
            name="fk_req_links_source_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_id"],
            ["requirements.id"],
            name="fk_req_links_target_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_id"],
            ["users.id"],
            name="fk_req_links_created_by_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["cleared_by_id"],
            ["users.id"],
            name="fk_req_links_cleared_by_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source_id", "target_id", "link_type", name="uq_req_links_src_tgt_type"
        ),
    )
    op.create_index("ix_req_links_source_id", "requirement_links", ["source_id"], unique=False)
    op.create_index("ix_req_links_target_id", "requirement_links", ["target_id"], unique=False)
    op.create_index("ix_req_links_is_suspect", "requirement_links", ["is_suspect"], unique=False)

    # 4. Data backfill for existing projects and requirements.
    conn = op.get_bind()

    projects_tbl = sa.table(
        "projects",
        sa.column("id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("key", sa.String),
        sa.column("next_req_seq", sa.Integer),
    )
    requirements_tbl = sa.table(
        "requirements",
        sa.column("id", sa.Integer),
        sa.column("title", sa.String),
        sa.column("description", sa.Text),
        sa.column("category_id", sa.Integer),
        sa.column("project_id", sa.Integer),
        sa.column("priority", sa.String),
        sa.column("status", sa.String),
        sa.column("author_id", sa.Integer),
        sa.column("created_at", sa.DateTime),
        sa.column("req_key", sa.String),
        sa.column("revision_number", sa.Integer),
        sa.column("is_deleted", sa.Boolean),
        sa.column("sort_order", sa.Integer),
    )
    revisions_tbl = sa.table(
        "requirement_revisions",
        sa.column("requirement_id", sa.Integer),
        sa.column("revision_number", sa.Integer),
        sa.column("action", sa.String),
        sa.column("title", sa.String),
        sa.column("description", sa.Text),
        sa.column("category_id", sa.Integer),
        sa.column("priority", sa.String),
        sa.column("status", sa.String),
        sa.column("parent_id", sa.Integer),
        sa.column("change_rationale", sa.Text),
        sa.column("changed_by_id", sa.Integer),
        sa.column("created_at", sa.DateTime),
    )

    project_rows = conn.execute(
        sa.select(projects_tbl.c.id, projects_tbl.c.name).order_by(projects_tbl.c.id.asc())
    ).fetchall()

    used_project_keys = set()
    project_key_by_id = {}
    project_seq_by_id = {}

    for pid, pname in project_rows:
        pkey = derive_project_key(pname, used_project_keys)
        used_project_keys.add(pkey)
        project_key_by_id[pid] = pkey
        project_seq_by_id[pid] = 0
        conn.execute(
            projects_tbl.update()
            .where(projects_tbl.c.id == pid)
            .values(key=pkey, next_req_seq=1)
        )

    req_rows = conn.execute(
        sa.select(
            requirements_tbl.c.id,
            requirements_tbl.c.title,
            requirements_tbl.c.description,
            requirements_tbl.c.category_id,
            requirements_tbl.c.project_id,
            requirements_tbl.c.priority,
            requirements_tbl.c.status,
            requirements_tbl.c.author_id,
            requirements_tbl.c.created_at,
        ).order_by(requirements_tbl.c.id.asc())
    ).fetchall()

    unassigned_seq = 0
    now = datetime.now(timezone.utc)
    revision_inserts = []

    for row in req_rows:
        (
            rid,
            title,
            description,
            category_id,
            project_id,
            priority,
            old_status,
            author_id,
            created_at,
        ) = row

        if project_id is not None and project_id in project_key_by_id:
            project_seq_by_id[project_id] += 1
            seq = project_seq_by_id[project_id]
            rkey = format_req_key(project_key_by_id[project_id], seq)
        else:
            unassigned_seq += 1
            rkey = format_req_key(UNASSIGNED_PROJECT_KEY, unassigned_seq)

        new_status = map_legacy_status(old_status)
        conn.execute(
            requirements_tbl.update()
            .where(requirements_tbl.c.id == rid)
            .values(
                req_key=rkey,
                status=new_status,
                revision_number=1,
                is_deleted=False,
                sort_order=0,
            )
        )

        revision_inserts.append(
            {
                "requirement_id": rid,
                "revision_number": 1,
                "action": "migrated",
                "title": title,
                "description": description,
                "category_id": category_id,
                "priority": priority,
                "status": new_status,
                "parent_id": None,
                "change_rationale": "Baseline revision created during v1.2.0 migration.",
                "changed_by_id": author_id,
                "created_at": created_at or now,
            }
        )

    if revision_inserts:
        conn.execute(revisions_tbl.insert(), revision_inserts)

    for pid, max_seq in project_seq_by_id.items():
        conn.execute(
            projects_tbl.update()
            .where(projects_tbl.c.id == pid)
            .values(next_req_seq=max_seq + 1)
        )

    # 5. Tighten NOT NULL constraints, unique constraints, indexes, and FKs.
    with op.batch_alter_table("projects") as batch_op:
        batch_op.alter_column(
            "key",
            existing_type=sa.String(length=12),
            nullable=False,
        )
        batch_op.create_unique_constraint("uq_projects_key", ["key"])

    with op.batch_alter_table("requirements") as batch_op:
        batch_op.alter_column(
            "req_key",
            existing_type=sa.String(length=32),
            nullable=False,
        )
        batch_op.create_unique_constraint("uq_requirements_req_key", ["req_key"])
        batch_op.create_index("ix_requirements_req_key", ["req_key"], unique=False)
        batch_op.create_index("ix_requirements_is_deleted", ["is_deleted"], unique=False)
        batch_op.create_index("ix_requirements_parent_id", ["parent_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_requirements_deleted_by_id",
            "users",
            ["deleted_by_id"],
            ["id"],
        )
        batch_op.create_foreign_key(
            "fk_requirements_approved_by_id",
            "users",
            ["approved_by_id"],
            ["id"],
        )
        batch_op.create_foreign_key(
            "fk_requirements_parent_id",
            "requirements",
            ["parent_id"],
            ["id"],
        )


def downgrade():
    with op.batch_alter_table("requirements") as batch_op:
        batch_op.drop_constraint("fk_requirements_parent_id", type_="foreignkey")
        batch_op.drop_constraint("fk_requirements_approved_by_id", type_="foreignkey")
        batch_op.drop_constraint("fk_requirements_deleted_by_id", type_="foreignkey")
        batch_op.drop_index("ix_requirements_parent_id")
        batch_op.drop_index("ix_requirements_is_deleted")
        batch_op.drop_index("ix_requirements_req_key")
        batch_op.drop_constraint("uq_requirements_req_key", type_="unique")
        batch_op.drop_column("sort_order")
        batch_op.drop_column("parent_id")
        batch_op.drop_column("approved_at")
        batch_op.drop_column("approved_by_id")
        batch_op.drop_column("deleted_by_id")
        batch_op.drop_column("deleted_at")
        batch_op.drop_column("is_deleted")
        batch_op.drop_column("revision_number")
        batch_op.drop_column("req_key")

    op.drop_index("ix_req_links_is_suspect", table_name="requirement_links")
    op.drop_index("ix_req_links_target_id", table_name="requirement_links")
    op.drop_index("ix_req_links_source_id", table_name="requirement_links")
    op.drop_table("requirement_links")

    op.drop_index("ix_req_revisions_requirement_id", table_name="requirement_revisions")
    op.drop_table("requirement_revisions")

    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_constraint("uq_projects_key", type_="unique")
        batch_op.drop_column("next_req_seq")
        batch_op.drop_column("key")
