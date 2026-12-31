"""discount_targets (multi course/path discounts) + discounts.created_by_id

Revision ID: f2b4d6e8a0c1
Revises: e1a3c5d7f9b0
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f2b4d6e8a0c1"
down_revision: Union[str, None] = "e1a3c5d7f9b0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("discounts") and "created_by_id" not in {c["name"] for c in insp.get_columns("discounts")}:
        with op.batch_alter_table("discounts") as b:
            b.add_column(sa.Column("created_by_id", sa.Integer(), nullable=True))
            b.create_foreign_key("fk_discounts_created_by", "users", ["created_by_id"], ["id"], ondelete="SET NULL")
        op.create_index("ix_discounts_created_by_id", "discounts", ["created_by_id"])
    if not insp.has_table("discount_targets"):
        op.create_table(
            "discount_targets",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("discount_id", sa.Integer(), sa.ForeignKey("discounts.id", ondelete="CASCADE"), nullable=False),
            sa.Column("course_id", sa.Integer(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=True),
            sa.Column("path_id", sa.Integer(), sa.ForeignKey("learning_paths.id", ondelete="CASCADE"), nullable=True),
        )
        op.create_index("ix_discount_targets_discount_id", "discount_targets", ["discount_id"])
        op.create_index("ix_discount_targets_course_id", "discount_targets", ["course_id"])
        op.create_index("ix_discount_targets_path_id", "discount_targets", ["path_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("discount_targets"):
        op.drop_table("discount_targets")
    if insp.has_table("discounts") and "created_by_id" in {c["name"] for c in insp.get_columns("discounts")}:
        op.drop_index("ix_discounts_created_by_id", table_name="discounts")
        with op.batch_alter_table("discounts") as b:
            b.drop_constraint("fk_discounts_created_by", type_="foreignkey")
            b.drop_column("created_by_id")
