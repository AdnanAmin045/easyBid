"""Contests: open Freelancer contests and the work prepared for them

Revision ID: 0018
Revises: 0017
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json = postgresql.JSONB()
    op.create_table(
        "contests",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("url", sa.String(500), nullable=False, server_default=""),
        sa.Column("type", sa.String(30), nullable=False, server_default=""),
        sa.Column("currency", sa.String(10), nullable=False, server_default="USD"),
        sa.Column("prize", sa.Float(), nullable=False, server_default="0"),
        sa.Column("prize_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("skills", json, nullable=False, server_default="[]"),
        sa.Column("skill_ids", json, nullable=False, server_default="[]"),
        sa.Column("categories", json, nullable=False, server_default="[]"),
        sa.Column("upgrades", json, nullable=False, server_default="[]"),
        sa.Column("entry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ai_forbidden", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("posted_at", sa.DateTime(timezone=True)),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("draft", json),
        sa.Column("drafted_at", sa.DateTime(timezone=True)),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_contests_status", "contests", ["status"])
    op.create_index("ix_contests_ends_at", "contests", ["ends_at"])
    op.create_index("ix_contests_prize_usd", "contests", ["prize_usd"])


def downgrade() -> None:
    op.drop_table("contests")
