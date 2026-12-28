"""creator payouts: payout_accounts, payouts, refund_window_days on courses/learning_paths

Revision ID: a7c9e1b3d5f6
Revises: f6b8d0a2c4e5
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7c9e1b3d5f6"
down_revision: Union[str, None] = "f6b8d0a2c4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ts = lambda: [
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
]


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _has_col(table, col):
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(c["name"] == col for c in insp.get_columns(table))


def _has_index(table, idx):
    insp = sa.inspect(op.get_bind())
    return insp.has_table(table) and any(i["name"] == idx for i in insp.get_indexes(table))


def upgrade() -> None:
    if not _has_col("courses", "refund_window_days"):
        op.add_column("courses", sa.Column("refund_window_days", sa.Integer(), nullable=True))
    if not _has_col("learning_paths", "refund_window_days"):
        op.add_column("learning_paths", sa.Column("refund_window_days", sa.Integer(), nullable=True))
    if not _has_col("payments", "refund_window_days"):
        op.add_column("payments", sa.Column("refund_window_days", sa.Integer(), nullable=True))
    if not _has_table("payout_accounts"):
        op.create_table(
            "payout_accounts",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("bank_name", sa.String(120), nullable=False),
            sa.Column("bank_code", sa.String(20), nullable=False),
            sa.Column("account_number", sa.String(20), nullable=False),
            sa.Column("account_name", sa.String(200), nullable=False),
            sa.Column("recipient_code", sa.String(100), nullable=True),
            sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("bank_changed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("auto_payout", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("frozen_reason", sa.String(300), nullable=True),
            *_ts(),
        )
    if not _has_table("payouts"):
        op.create_table(
            "payouts",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("amount", sa.Float(), nullable=False),
            sa.Column("currency", sa.String(10), nullable=False, server_default="NGN"),
            sa.Column("status", sa.String(20), nullable=False, server_default="processing"),
            sa.Column("source", sa.String(10), nullable=False, server_default="manual"),
            sa.Column("reference", sa.String(100), nullable=False, unique=True),
            sa.Column("transfer_code", sa.String(100), nullable=True),
            sa.Column("hold_reason", sa.String(300), nullable=True),
            sa.Column("failure_reason", sa.String(300), nullable=True),
            sa.Column("bank_snapshot", sa.String(300), nullable=True),
            sa.Column("decided_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
            *_ts(),
        )
    if not _has_index("payouts", "ix_payouts_user_id"):
        op.create_index("ix_payouts_user_id", "payouts", ["user_id"])
    if not _has_index("payouts", "ix_payouts_status"):
        op.create_index("ix_payouts_status", "payouts", ["status"])


def downgrade() -> None:
    op.drop_table("payouts")
    op.drop_table("payout_accounts")
    op.drop_column("payments", "refund_window_days")
    op.drop_column("learning_paths", "refund_window_days")
    op.drop_column("courses", "refund_window_days")
