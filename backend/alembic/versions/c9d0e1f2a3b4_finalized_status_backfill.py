"""backfill status='finalized' for already-finalized assessments

Revision ID: c9d0e1f2a3b4
Revises: b2d3f4a5c6e7
Create Date: 2026-07-09 09:00:00.000000

The finalize endpoint used to set ``status = "completed"`` alongside
``finalized_at``. It now sets ``status = "finalized"`` so the lifecycle state
matches the timestamp that actually gates read-only enforcement. This is a
plain string column (no native enum involved), so no AUTOCOMMIT dance is
needed here — just a straightforward UPDATE.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9d0e1f2a3b4"
down_revision: Union[str, Sequence[str], None] = "b2d3f4a5c6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE assessments_v2 SET status = 'finalized' "
            "WHERE finalized_at IS NOT NULL AND status != 'finalized'"
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE assessments_v2 SET status = 'completed' "
            "WHERE finalized_at IS NOT NULL AND status = 'finalized'"
        )
    )
