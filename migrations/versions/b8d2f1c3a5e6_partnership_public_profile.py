"""public agency profile columns on partnerships (additive, opt-in)

Revision ID: b8d2f1c3a5e6
Revises: a7c1e0b9f2d4
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8d2f1c3a5e6"
down_revision: Union[str, None] = "a7c1e0b9f2d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("partnerships", sa.Column("slug", sa.String(length=160), nullable=True))
    op.add_column("partnerships", sa.Column("about", sa.Text(), nullable=True))
    op.add_column("partnerships", sa.Column("website", sa.String(length=500), nullable=True))
    op.add_column("partnerships", sa.Column("is_public", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.create_index("ix_partnerships_slug", "partnerships", ["slug"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_partnerships_slug", table_name="partnerships")
    op.drop_column("partnerships", "is_public")
    op.drop_column("partnerships", "website")
    op.drop_column("partnerships", "about")
    op.drop_column("partnerships", "slug")
