"""Widen epoch timestamp columns from FLOAT to DOUBLE

MariaDB FLOAT is single precision: at current epoch values (~1.8e9) the
spacing between representable numbers is 128 seconds, so stored timestamps
such as last_progress_at round by up to 64 s and stall detection fires early.
DOUBLE (also a no-op precision-wise on SQLite) keeps sub-microsecond epochs.

Revision ID: 010_widen_timestamps_double
Revises: 009_add_qbittorrent_fields
Create Date: 2026-12-30 14:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "010_widen_timestamps_double"
down_revision: Union[str, None] = "009_add_qbittorrent_fields"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS: dict[str, list[str]] = {
    "cache_entries": [
        "created_at",
        "last_accessed_at",
        "completed_at",
        "last_progress_at",
        "available_at",
        "claimed_at",
        "processing_expires_at",
    ],
    "media": ["created_at", "last_accessed_at"],
    "media_items": ["created_at", "last_accessed_at"],
    "playback_history": ["played_at"],
}


def upgrade() -> None:
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.alter_column(column, existing_type=sa.Float(), type_=sa.Double())


def downgrade() -> None:
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.alter_column(column, existing_type=sa.Double(), type_=sa.Float())
