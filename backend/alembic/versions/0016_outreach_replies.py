"""Outreach: the reply assistant (replies to campaign emails, with a drafted answer)

Revision ID: 0016
Revises: 0015
"""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outreach_recipients", sa.Column("reply_scan_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "outreach_replies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("recipient_id", sa.Integer(), sa.ForeignKey("outreach_recipients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("campaign_id", sa.Integer(), sa.ForeignKey("outreach_campaigns.id", ondelete="CASCADE"), nullable=False),
        sa.Column("direction", sa.String(3), nullable=False, server_default="in"),
        sa.Column("message_key", sa.String(400), nullable=False),
        sa.Column("thread_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("rfc_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("references", sa.Text(), nullable=False, server_default=""),
        sa.Column("from_email", sa.String(320), nullable=False, server_default=""),
        sa.Column("subject", sa.String(500), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("intent", sa.String(30), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("confidence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("draft_subject", sa.String(500), nullable=False, server_default=""),
        sa.Column("draft_body", sa.Text(), nullable=False, server_default=""),
        sa.Column("auto_safe", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("send_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("send_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_message_key", sa.String(400), nullable=False, server_default=""),
        sa.Column("sent_rfc_id", sa.String(400), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("recipient_id", "message_key"),
    )
    op.create_index("ix_outreach_replies_recipient_id", "outreach_replies", ["recipient_id"])
    op.create_index("ix_outreach_replies_campaign_id", "outreach_replies", ["campaign_id"])
    op.create_index("ix_outreach_replies_received_at", "outreach_replies", ["received_at"])
    op.create_index("ix_outreach_replies_status", "outreach_replies", ["status"])
    # Same as the other tables: closed to Supabase's public Data API; the backend owns them.
    op.execute("ALTER TABLE outreach_replies ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("outreach_replies")
    op.drop_column("outreach_recipients", "reply_scan_at")
