"""learning_paths revenue-split override columns (additive, nullable)

Revision ID: d4f6b8a0c2e3
Revises: c3e5a7b9d1f2
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d4f6b8a0c2e3"
down_revision: Union[str, None] = "c3e5a7b9d1f2"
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
    if not _has_col("learning_paths", "creator_pct"):
        op.add_column("learning_paths", sa.Column("creator_pct", sa.Float(), nullable=True))
    if not _has_col("learning_paths", "platform_pct"):
        op.add_column("learning_paths", sa.Column("platform_pct", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("learning_paths", "platform_pct")
    op.drop_column("learning_paths", "creator_pct")
