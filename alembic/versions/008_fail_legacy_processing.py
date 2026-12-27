"""Fail legacy processing cache entries

Revision ID: 008_fail_legacy_processing
Revises: 007_drop_task_entry_table
Create Date: 2026-12-27 20:05:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = "008_fail_legacy_processing"
down_revision: Union[str, None] = "007_drop_task_entry_table"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE cache_entries SET status='failed' WHERE status='processing'")


def downgrade() -> None:
    pass
