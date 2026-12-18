"""Add per-user API tokens table for v1.3.0.

Creates api_tokens (SHA-256 token hashes, display prefix, read/full scope,
usage and revocation timestamps) owned by users.

Compatible with MariaDB 11.8 and SQLite: only CREATE TABLE / CREATE INDEX /
DROP TABLE are used, all columns have explicit lengths, and timestamps are
set by the application (no server-side DATETIME defaults).

The table creation is skipped when api_tokens already exists, which happens
when an upgraded application started (and ran create_all) before
"flask db upgrade" was run.

Revision ID: 0003_api_tokens_v130
Revises: 0002_rm_core_v120
Create Date: 2026-12-18 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision = "0003_api_tokens_v130"
down_revision = "0002_rm_core_v120"
branch_labels = None
depends_on = None


def _has_table(name, offline_default=False):
    # Offline (--sql) mode has no live connection to inspect; emit the DDL.
    if context.is_offline_mode():
        return offline_default
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    if _has_table("api_tokens"):
        return
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("token_prefix", sa.String(length=16), nullable=False),
        sa.Column("scope", sa.String(length=8), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_api_tokens_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_api_tokens_token_hash"),
    )
    op.create_index("ix_api_tokens_user_id", "api_tokens", ["user_id"], unique=False)


def downgrade():
    if not _has_table("api_tokens", offline_default=True):
        return
    op.drop_table("api_tokens")
