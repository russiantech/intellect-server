"""calendar_events table (instructor calendar)

Revision ID: e1a3c5d7f9b0
Revises: d0f2a4c6e8a9
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e1a3c5d7f9b0"
down_revision: Union[str, None] = "d0f2a4c6e8a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("calendar_events"):
        return
    op.create_table(
        "calendar_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("event_type", sa.String(30), nullable=False, server_default="class"),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("all_day", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("location", sa.String(255), nullable=True),
        sa.Column("url", sa.String(500), nullable=True),
        sa.Column("color", sa.String(9), nullable=True),
        sa.Column("audience", sa.String(20), nullable=False, server_default="enrolled"),
        sa.Column("course_id", sa.Integer(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=True),
        sa.Column("lesson_id", sa.Integer(), sa.ForeignKey("lessons.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("recurrence", sa.String(20), nullable=False, server_default="none"),
        sa.Column("recurrence_days", sa.String(20), nullable=True),
        sa.Column("recurrence_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_calendar_events_start", "calendar_events", ["starts_at"])
    op.create_index("ix_calendar_events_course_id", "calendar_events", ["course_id"])
    op.create_index("ix_calendar_events_created_by_id", "calendar_events", ["created_by_id"])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("calendar_events"):
        op.drop_table("calendar_events")
