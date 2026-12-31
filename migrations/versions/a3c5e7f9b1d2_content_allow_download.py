"""topic_contents.allow_download (instructor opt-in for downloads)

Revision ID: a3c5e7f9b1d2
Revises: f2b4d6e8a0c1
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a3c5e7f9b1d2"
down_revision: Union[str, None] = "f2b4d6e8a0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("topic_contents") and "allow_download" not in {c["name"] for c in insp.get_columns("topic_contents")}:
        op.add_column("topic_contents", sa.Column("allow_download", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("topic_contents") and "allow_download" in {c["name"] for c in insp.get_columns("topic_contents")}:
        with op.batch_alter_table("topic_contents") as b:
            b.drop_column("allow_download")
