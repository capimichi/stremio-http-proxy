"""Backfill cache_entries.content_id from media_items/media and strip prefixes

Revision ID: 011_backfill_content_id
Revises: 010_widen_timestamps_double
Create Date: 2027-01-01 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011_backfill_content_id"
down_revision: Union[str, None] = "010_widen_timestamps_double"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PREFIXES = ("series:", "movie:")


def _canonical(value: str | None) -> str | None:
    """Inline copy of helper/content_id_helper.normalize_content_id.

    Migrations must stay self-contained: do not import app code here.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    for prefix in _PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return value or None


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT ce.cache_key, ce.content_id, m.imdb_id, mi.season, mi.episode "
            "FROM cache_entries ce "
            "LEFT JOIN media_items mi ON mi.id = ce.media_item_id "
            "LEFT JOIN media m ON m.id = mi.media_id"
        )
    ).fetchall()
    for cache_key, content_id, imdb_id, season, episode in rows:
        canonical = _canonical(content_id)
        if canonical is None and imdb_id:
            canonical = f"{imdb_id}:{season}:{episode}" if season is not None and episode is not None else imdb_id
        if canonical is not None and canonical != content_id:
            conn.execute(
                sa.text("UPDATE cache_entries SET content_id = :cid WHERE cache_key = :key"),
                {"cid": canonical, "key": cache_key},
            )
    op.create_index("ix_cache_entries_content_id", "cache_entries", ["content_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_cache_entries_content_id", table_name="cache_entries")
