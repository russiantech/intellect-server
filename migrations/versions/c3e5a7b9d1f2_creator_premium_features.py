"""creator plans, in-app live rooms, creator-owned paths, certificate issuer (all additive)

Revision ID: c3e5a7b9d1f2
Revises: b8d2f1c3a5e6
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c3e5a7b9d1f2"
down_revision: Union[str, None] = "b8d2f1c3a5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("creator_plan", sa.String(length=20), server_default="free", nullable=False))
    op.add_column("users", sa.Column("creator_plan_expires_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("schedules", sa.Column("room_name", sa.String(length=120), nullable=True))
    op.create_unique_constraint("uq_schedules_room_name", "schedules", ["room_name"])

    op.add_column("learning_paths", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_learning_paths_owner", "learning_paths", "users", ["owner_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_learning_paths_owner_id", "learning_paths", ["owner_id"])

    op.add_column("certificates", sa.Column("issued_by_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_certificates_issued_by", "certificates", "users", ["issued_by_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_certificates_issued_by", "certificates", type_="foreignkey")
    op.drop_column("certificates", "issued_by_id")
    op.drop_index("ix_learning_paths_owner_id", table_name="learning_paths")
    op.drop_constraint("fk_learning_paths_owner", "learning_paths", type_="foreignkey")
    op.drop_column("learning_paths", "owner_id")
    op.drop_constraint("uq_schedules_room_name", "schedules", type_="unique")
    op.drop_column("schedules", "room_name")
    op.drop_column("users", "creator_plan_expires_at")
    op.drop_column("users", "creator_plan")
