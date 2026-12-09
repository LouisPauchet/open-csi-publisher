"""status_snapshot: the station status page's stored per-dataset summaries

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-09

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "status_snapshot",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("dataset_id", sa.String(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("live_file", sa.String(), nullable=True),
        sa.Column("live_size", sa.BigInteger(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("read_issue", sa.String(), nullable=True),
        sa.UniqueConstraint("source_id", "dataset_id", name="uq_status_snapshot_source_dataset"),
    )
    op.create_index("ix_status_snapshot_dataset_id", "status_snapshot", ["dataset_id"])


def downgrade() -> None:
    op.drop_index("ix_status_snapshot_dataset_id", table_name="status_snapshot")
    op.drop_table("status_snapshot")
