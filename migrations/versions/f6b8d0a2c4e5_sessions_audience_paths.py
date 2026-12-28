"""schedules: path_id, created_by_id, audience, recording_visible + schedule_invitees

Revision ID: f6b8d0a2c4e5
Revises: e5a7c9b1d3f4
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f6b8d0a2c4e5"
down_revision: Union[str, None] = "e5a7c9b1d3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _has_col(table, col):
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(c["name"] == col for c in insp.get_columns(table))


def _has_index(table, idx):
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(i["name"] == idx for i in insp.get_indexes(table))


def upgrade() -> None:
    if not _has_col("schedules", "path_id"):
        op.add_column("schedules", sa.Column("path_id", sa.Integer(), sa.ForeignKey("learning_paths.id", ondelete="SET NULL"), nullable=True))
    if not _has_col("schedules", "created_by_id"):
        op.add_column("schedules", sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    # Existing sessions keep today's behaviour: visible to the course's enrolled learners; recordings visible.
    if not _has_col("schedules", "audience"):
        op.add_column("schedules", sa.Column("audience", sa.String(20), nullable=False, server_default="enrolled"))
    if not _has_col("schedules", "recording_visible"):
        op.add_column("schedules", sa.Column("recording_visible", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    if not _has_index("schedules", "ix_schedules_path_id"):
        op.create_index("ix_schedules_path_id", "schedules", ["path_id"])
    if not _has_table("schedule_invitees"):
        op.create_table(
            "schedule_invitees",
            sa.Column("schedule_id", sa.Integer(), sa.ForeignKey("schedules.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        )


def downgrade() -> None:
    op.drop_table("schedule_invitees")
    op.drop_index("ix_schedules_path_id", table_name="schedules")
    for c in ("recording_visible", "audience", "created_by_id", "path_id"):
        op.drop_column("schedules", c)
