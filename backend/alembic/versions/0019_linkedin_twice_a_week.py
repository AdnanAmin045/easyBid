"""LinkedIn: post twice a week (Tuesday and Thursday) on both profiles instead of every day

Revision ID: 0019
Revises: 0018
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TWICE_A_WEEK = [1, 3]
EVERY_DAY = [0, 1, 2, 3, 4, 5, 6]


def _set_days(days: list[int]) -> None:
    conn = op.get_bind()
    row = conn.execute(sa.text("SELECT data FROM linkedin_config WHERE id = 1")).first()
    if row is None or not row.data:
        return  # nothing saved yet: the new defaults apply
    data = dict(row.data)
    for target in ("personal", "company"):
        if isinstance(data.get(target), dict):
            data[target] = {**data[target], "days": days}
    conn.execute(sa.text("UPDATE linkedin_config SET data = CAST(:data AS JSONB) WHERE id = 1"), {"data": json.dumps(data)})


def upgrade() -> None:
    _set_days(TWICE_A_WEEK)


def downgrade() -> None:
    _set_days(EVERY_DAY)
