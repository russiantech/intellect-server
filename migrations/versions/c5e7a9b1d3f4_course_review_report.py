"""course review report and submission time

Revision ID: c5e7a9b1d3f4
Revises: b4d6f8a0c2e3
"""
import sqlalchemy as sa
from alembic import op

revision = "c5e7a9b1d3f4"
down_revision = "b4d6f8a0c2e3"
branch_labels = None
depends_on = None


def _cols(insp):
    return {c["name"] for c in insp.get_columns("courses")}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = _cols(insp)
    if "review_report" not in have:
        op.add_column("courses", sa.Column("review_report", sa.Text(), nullable=True))
    if "review_submitted_at" not in have:
        op.add_column("courses", sa.Column("review_submitted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = _cols(insp)
    with op.batch_alter_table("courses") as b:
        if "review_submitted_at" in have:
            b.drop_column("review_submitted_at")
        if "review_report" in have:
            b.drop_column("review_report")
