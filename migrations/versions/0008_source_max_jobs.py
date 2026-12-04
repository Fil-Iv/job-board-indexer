"""sources.max_jobs: per-board override of MAX_JOBS_PER_SOURCE

NULL (every existing board) keeps the global cap. ``seed-demo --file`` sets it from the
``max_jobs`` field of coverage/demo_sources*.yaml (e.g. all of PwC's postings, so its
Sofia jobs are in the demo, while other boards stay capped at 1,000).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("max_jobs", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("sources", "max_jobs")
