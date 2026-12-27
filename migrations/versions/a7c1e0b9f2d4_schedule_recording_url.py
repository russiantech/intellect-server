"""add schedules.recording_url (additive, nullable)

Revision ID: a7c1e0b9f2d4
Revises: edf501b4a117
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7c1e0b9f2d4"
down_revision: Union[str, None] = "edf501b4a117"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("schedules", sa.Column("recording_url", sa.String(length=1000), nullable=True))


def downgrade() -> None:
    op.drop_column("schedules", "recording_url")
