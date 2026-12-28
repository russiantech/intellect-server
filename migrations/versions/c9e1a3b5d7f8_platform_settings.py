"""platform_settings (admin-editable payout rules)

Revision ID: c9e1a3b5d7f8
Revises: b8d0f2a4c6e7
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c9e1a3b5d7f8"
down_revision: Union[str, None] = "b8d0f2a4c6e7"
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
    if not _has_table("platform_settings"):
        op.create_table(
            "platform_settings",
            sa.Column("key", sa.String(80), primary_key=True),
            sa.Column("value", sa.String(200), nullable=False),
            sa.Column("updated_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        )


def downgrade() -> None:
    op.drop_table("platform_settings")
