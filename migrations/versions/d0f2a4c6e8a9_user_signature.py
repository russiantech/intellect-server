"""users.signature_b64 (certificate signature image)

Revision ID: d0f2a4c6e8a9
Revises: c9e1a3b5d7f8
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d0f2a4c6e8a9"
down_revision: Union[str, None] = "c9e1a3b5d7f8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_col(table, col):
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    if not _has_col("users", "signature_b64"):
        op.add_column("users", sa.Column("signature_b64", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_col("users", "signature_b64"):
        op.drop_column("users", "signature_b64")
