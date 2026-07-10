"""drop dead tables (calibration_exercises, password_reset_used)

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-07-09 12:00:00.000000

Dead-code removal:
- calibration_exercises backed the CalibrationExercise model; no endpoint or
  engine ever read/wrote it (the /questions/{id}/calibration endpoint read the
  question bank, and has itself been removed as unused).
- password_reset_used backed the legacy token-based password reset flow
  (/password-reset/*). Production auth + password reset is Supabase; the
  endpoints, model, and helpers are removed with this migration.

Both are plain tables (no native Postgres enums involved), so no AUTOCOMMIT
dance is needed. Downgrade recreates both (DDL verbatim from the ac8ed3c6f884
baseline) so the chain stays reversible — data is not restored.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d0e1f2a3b4c5"
down_revision: Union[str, Sequence[str], None] = "c9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_DROP_ORDER = [
    "calibration_exercises",
    "password_reset_used",
]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    for table in _DROP_ORDER:
        if table in existing:
            op.drop_table(table)


def downgrade() -> None:
    # DDL verbatim from the ac8ed3c6f884 baseline migration.
    op.create_table(
        "password_reset_used",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("password_reset_used", schema=None) as b:
        b.create_index(b.f("ix_password_reset_used_id"), ["id"], unique=False)
        b.create_index(b.f("ix_password_reset_used_token_hash"), ["token_hash"], unique=True)

    op.create_table(
        "calibration_exercises",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("auditor_id", sa.Integer(), nullable=False),
        sa.Column("exercise_type", sa.String(length=20), nullable=False),
        sa.Column("case_study_id", sa.String(length=20), nullable=True),
        sa.Column("irr_score", sa.Float(), nullable=True),
        sa.Column("deviation_details", sa.JSON(), nullable=True),
        sa.Column("bias_pattern", sa.String(length=50), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["auditor_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("calibration_exercises", schema=None) as b:
        b.create_index(b.f("ix_calibration_exercises_id"), ["id"], unique=False)
