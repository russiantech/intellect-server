"""enrolment learning mode (self-paced / instructor-led) and source

Revision ID: e7a9b1c3d5f6
Revises: d6f8a0b2c4e5
"""
import sqlalchemy as sa
from alembic import op

revision = "e7a9b1c3d5f6"
down_revision = "d6f8a0b2c4e5"
branch_labels = None
depends_on = None

TABLES = ("enrollments", "path_enrollments")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for t in TABLES:
        have = {c["name"] for c in insp.get_columns(t)}
        if "learning_mode" not in have:
            op.add_column(t, sa.Column("learning_mode", sa.String(20), nullable=False, server_default="self_paced"))
        if "instructor_led_since" not in have:
            op.add_column(t, sa.Column("instructor_led_since", sa.DateTime(timezone=True), nullable=True))
        if "source" not in have:
            op.add_column(t, sa.Column("source", sa.String(20), nullable=True))
    # Backfill the source of existing rows (non-destructive: only fills NULLs)
    bind.execute(sa.text("UPDATE enrollments SET source='admin' WHERE source IS NULL AND admin_assigned = :t"), {"t": True})
    bind.execute(sa.text("UPDATE enrollments SET source='path' WHERE source IS NULL AND path_enrollment_id IS NOT NULL"))
    bind.execute(sa.text(
        "UPDATE enrollments SET source='paid' WHERE source IS NULL AND EXISTS ("
        "SELECT 1 FROM payments p WHERE p.user_id = enrollments.user_id AND p.course_id = enrollments.course_id AND p.tx_status = 'successful')"))
    bind.execute(sa.text("UPDATE enrollments SET source='free' WHERE source IS NULL"))
    bind.execute(sa.text(
        "UPDATE path_enrollments SET source='paid' WHERE source IS NULL AND EXISTS ("
        "SELECT 1 FROM payments p WHERE p.user_id = path_enrollments.user_id AND p.path_id = path_enrollments.path_id AND p.tx_status = 'successful')"))
    bind.execute(sa.text("UPDATE path_enrollments SET source='free' WHERE source IS NULL"))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for t in TABLES:
        have = {c["name"] for c in insp.get_columns(t)}
        with op.batch_alter_table(t) as b:
            for col in ("source", "instructor_led_since", "learning_mode"):
                if col in have:
                    b.drop_column(col)
