"""Outreach: remember who answered automatically, so they get no follow-ups

Revision ID: 0017
Revises: 0016
"""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outreach_recipients", sa.Column("auto_reply_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("outreach_recipients", "auto_reply_at")
