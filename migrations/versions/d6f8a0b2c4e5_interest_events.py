"""interest events for recommendations

Revision ID: d6f8a0b2c4e5
Revises: c5e7a9b1d3f4
"""
import sqlalchemy as sa
from alembic import op

revision = "d6f8a0b2c4e5"
down_revision = "c5e7a9b1d3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("interest_events"):
        return
    op.create_table(
        "interest_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("anon_id", sa.String(64), nullable=True),
        sa.Column("event_type", sa.String(20), nullable=False),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=True),
        sa.Column("path_id", sa.Integer(), sa.ForeignKey("learning_paths.id", ondelete="CASCADE"), nullable=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id", ondelete="CASCADE"), nullable=True),
        sa.Column("query", sa.String(200), nullable=True),
        sa.Column("weight", sa.Float(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_interest_user_created", "interest_events", ["user_id", "created_at"])
    op.create_index("ix_interest_anon_created", "interest_events", ["anon_id", "created_at"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("interest_events"):
        op.drop_table("interest_events")
