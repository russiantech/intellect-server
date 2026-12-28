"""course_likes

Revision ID: b8d0f2a4c6e7
Revises: a7c9e1b3d5f6
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8d0f2a4c6e7"
down_revision: Union[str, None] = "a7c9e1b3d5f6"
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
    if not _has_table("course_likes"):
        op.create_table(
            "course_likes",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("course_id", sa.Integer(), sa.ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True),
        )


def downgrade() -> None:
    op.drop_table("course_likes")
