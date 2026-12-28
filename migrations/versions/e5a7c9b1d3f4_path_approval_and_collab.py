"""learning_paths.is_approved (default true) + path_collab_requests

Revision ID: e5a7c9b1d3f4
Revises: d4f6b8a0c2e3
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e5a7c9b1d3f4"
down_revision: Union[str, None] = "d4f6b8a0c2e3"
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
    # server_default true: every existing path stays approved/untouched.
    if not _has_col("learning_paths", "is_approved"):
        op.add_column("learning_paths", sa.Column("is_approved", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    if not _has_table("path_collab_requests"):
        op.create_table(
            "path_collab_requests",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("path_id", sa.Integer(), sa.ForeignKey("learning_paths.id", ondelete="CASCADE"), nullable=False),
            sa.Column("course_id", sa.Integer(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=False),
            sa.Column("requested_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("decided_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    if not _has_index("path_collab_requests", "ix_path_collab_requests_path_id"):
        op.create_index("ix_path_collab_requests_path_id", "path_collab_requests", ["path_id"])
    if not _has_index("path_collab_requests", "ix_path_collab_requests_course_id"):
        op.create_index("ix_path_collab_requests_course_id", "path_collab_requests", ["course_id"])


def downgrade() -> None:
    op.drop_table("path_collab_requests")
    op.drop_column("learning_paths", "is_approved")
