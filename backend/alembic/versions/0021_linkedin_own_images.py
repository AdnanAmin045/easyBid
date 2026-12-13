"""LinkedIn: no more generated posters. A post carries an image you designed yourself, or none.

Revision ID: 0021
Revises: 0020
"""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("linkedin_posts", "poster", new_column_name="image")
    op.add_column("linkedin_posts", sa.Column("image_type", sa.String(20), nullable=False, server_default=""))
    # A generated poster on a post that has not gone out is taken off, so it is never published. Posts already
    # on LinkedIn keep theirs as a record of what went out.
    op.execute("UPDATE linkedin_posts SET image = NULL, alt_text = '' WHERE status IN ('draft', 'approved', 'failed')")
    op.execute("UPDATE linkedin_posts SET image_type = 'image/png' WHERE image IS NOT NULL")
    op.drop_column("linkedin_posts", "poster_spec")
    op.drop_column("linkedin_config", "logo")
    op.drop_column("linkedin_config", "logo_type")


def downgrade() -> None:
    from sqlalchemy.dialects import postgresql

    op.add_column("linkedin_config", sa.Column("logo_type", sa.String(50), nullable=False, server_default=""))
    op.add_column("linkedin_config", sa.Column("logo", sa.LargeBinary(), nullable=True))
    op.add_column("linkedin_posts", sa.Column("poster_spec", postgresql.JSONB(), nullable=True))
    op.drop_column("linkedin_posts", "image_type")
    op.alter_column("linkedin_posts", "image", new_column_name="poster")
