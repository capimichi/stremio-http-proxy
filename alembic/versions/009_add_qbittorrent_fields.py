"""Add qBittorrent mapping and race fields to cache_entries

Revision ID: 009_add_qbittorrent_fields
Revises: 008_fail_legacy_processing
Create Date: 2026-12-30 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "009_add_qbittorrent_fields"
down_revision: Union[str, None] = "008_fail_legacy_processing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("cache_entries") as batch:
        batch.add_column(sa.Column("qb_file_index", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("qb_rel_path", sa.Text(), nullable=True))
        batch.add_column(sa.Column("qb_owner", sa.String(16), nullable=True))
        batch.add_column(
            sa.Column("qb_raised_priority", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("race_group", sa.String(128), nullable=True))
        batch.add_column(sa.Column("source_filename", sa.Text(), nullable=True))
        batch.add_column(sa.Column("source_video_size", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("content_id", sa.String(64), nullable=True))
        batch.create_index("ix_cache_entries_race_group", ["race_group"])


def downgrade() -> None:
    with op.batch_alter_table("cache_entries") as batch:
        batch.drop_index("ix_cache_entries_race_group")
        batch.drop_column("content_id")
        batch.drop_column("source_video_size")
        batch.drop_column("source_filename")
        batch.drop_column("race_group")
        batch.drop_column("qb_raised_priority")
        batch.drop_column("qb_owner")
        batch.drop_column("qb_rel_path")
        batch.drop_column("qb_file_index")
