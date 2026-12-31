"""payouts: manual disbursement fields + payout_events audit trail

Revision ID: b4d6f8a0c2e3
Revises: a3c5e7f9b1d2
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b4d6f8a0c2e3"
down_revision: Union[str, None] = "a3c5e7f9b1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLS = [
    ("disbursement_mode", lambda: sa.Column("disbursement_mode", sa.String(10), nullable=False, server_default="gateway")),
    ("channel", lambda: sa.Column("channel", sa.String(30), nullable=True)),
    ("channel_reference", lambda: sa.Column("channel_reference", sa.String(120), nullable=True)),
    ("admin_comment", lambda: sa.Column("admin_comment", sa.String(500), nullable=True)),
    ("processed_by_id", lambda: sa.Column("processed_by_id", sa.Integer(), nullable=True)),
    ("processed_at", lambda: sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True)),
]


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("payouts"):
        have = {c["name"] for c in insp.get_columns("payouts")}
        for name, make in COLS:
            if name not in have:
                op.add_column("payouts", make())
        if "processed_by_id" not in have:
            with op.batch_alter_table("payouts") as b:
                b.create_foreign_key("fk_payouts_processed_by", "users", ["processed_by_id"], ["id"], ondelete="SET NULL")
    if not insp.has_table("payout_events"):
        op.create_table(
            "payout_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("payout_id", sa.Integer(), sa.ForeignKey("payouts.id", ondelete="CASCADE"), nullable=False),
            sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("action", sa.String(40), nullable=False),
            sa.Column("from_status", sa.String(20), nullable=True),
            sa.Column("to_status", sa.String(20), nullable=True),
            sa.Column("channel", sa.String(30), nullable=True),
            sa.Column("reference", sa.String(120), nullable=True),
            sa.Column("comment", sa.String(500), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_payout_events_payout_id", "payout_events", ["payout_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("payout_events"):
        op.drop_table("payout_events")
    if insp.has_table("payouts"):
        have = {c["name"] for c in insp.get_columns("payouts")}
        with op.batch_alter_table("payouts") as b:
            if "processed_by_id" in have:
                try:
                    b.drop_constraint("fk_payouts_processed_by", type_="foreignkey")
                except Exception:
                    pass
            for name, _ in reversed(COLS):
                if name in have:
                    b.drop_column(name)
