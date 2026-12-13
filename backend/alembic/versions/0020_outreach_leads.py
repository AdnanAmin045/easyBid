"""Outreach leads: a stage, notes, value and a reminder for everyone who answered a campaign

Revision ID: 0020
Revises: 0019
"""
import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

TABLE = "outreach_recipients"


def upgrade() -> None:
    tz = sa.DateTime(timezone=True)
    op.add_column(TABLE, sa.Column("lead_stage", sa.String(20), nullable=False, server_default=""))
    op.add_column(TABLE, sa.Column("lead_stage_by", sa.String(3), nullable=False, server_default=""))
    op.add_column(TABLE, sa.Column("lead_stage_at", tz, nullable=True))
    op.add_column(TABLE, sa.Column("lead_notes", sa.Text(), nullable=False, server_default=""))
    op.add_column(TABLE, sa.Column("lead_value", sa.Float(), nullable=True))
    op.add_column(TABLE, sa.Column("last_reply_at", tz, nullable=True))
    op.add_column(TABLE, sa.Column("remind_at", tz, nullable=True))
    op.add_column(TABLE, sa.Column("reminded_at", tz, nullable=True))
    op.create_index("ix_outreach_recipients_lead_stage", TABLE, ["lead_stage"])
    op.create_index("ix_outreach_recipients_remind_at", TABLE, ["remind_at"])
    # Everyone who already answered becomes a new lead, dated by their latest message.
    op.execute(
        f"""
        UPDATE {TABLE} r SET lead_stage = 'new', lead_stage_by = 'ai',
            last_reply_at = (SELECT max(received_at) FROM outreach_replies m WHERE m.recipient_id = r.id AND m.direction = 'in'),
            lead_stage_at = now()
        WHERE r.status = 'replied'
        """
    )
    # What they said already tells where most of them stand.
    op.execute(
        f"""
        UPDATE {TABLE} r SET lead_stage = CASE latest.intent
                WHEN 'meeting_request' THEN 'meeting'
                WHEN 'interested' THEN 'interested' WHEN 'question' THEN 'interested' WHEN 'pricing' THEN 'interested'
                WHEN 'not_interested' THEN 'lost' WHEN 'unsubscribe' THEN 'lost'
                ELSE 'new' END
        FROM (
            SELECT DISTINCT ON (recipient_id) recipient_id, intent FROM outreach_replies
            WHERE direction = 'in' AND intent <> '' ORDER BY recipient_id, received_at DESC
        ) latest
        WHERE latest.recipient_id = r.id AND r.lead_stage = 'new'
        """
    )


def downgrade() -> None:
    op.drop_index("ix_outreach_recipients_remind_at", TABLE)
    op.drop_index("ix_outreach_recipients_lead_stage", TABLE)
    for column in ("reminded_at", "remind_at", "last_reply_at", "lead_value", "lead_notes", "lead_stage_at", "lead_stage_by", "lead_stage"):
        op.drop_column(TABLE, column)
