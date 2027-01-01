from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def test_backfill_populates_and_normalizes_content_id(tmp_path):
    db_path = tmp_path / "backfill.sqlite"
    cfg = _alembic_config(db_path)
    command.upgrade(cfg, "010_widen_timestamps_double")

    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = 1.0
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO media (id, imdb_id, type, title, created_at, last_accessed_at) VALUES "
            "(1, 'tt0903747', 'series', 'BB', :now, :now), "
            "(2, 'tt0111161', 'movie', 'Shawshank', :now, :now), "
            "(3, NULL, 'movie', 'NoImdb', :now, :now)"
        ), {"now": now})
        conn.execute(sa.text(
            "INSERT INTO media_items (id, media_id, season, episode, created_at, last_accessed_at) VALUES "
            "(10, 1, 1, 1, :now, :now), (11, 2, NULL, NULL, :now, :now), (12, 3, NULL, NULL, :now, :now)"
        ), {"now": now})
        conn.execute(sa.text(
            "INSERT INTO cache_entries (cache_key, infohash, cache_index, status, file_path, tmp_path, "
            "size_bytes, downloaded_bytes, attempt, created_at, last_accessed_at, qb_raised_priority, "
            "media_item_id, content_id) VALUES "
            "('k1', 'a', 0, 'ready', '/f1', '/t1', 0, 0, 0, :now, :now, 0, 10, NULL), "
            "('k2', 'b', 0, 'ready', '/f2', '/t2', 0, 0, 0, :now, :now, 0, 11, NULL), "
            "('k3', 'c', 0, 'ready', '/f3', '/t3', 0, 0, 0, :now, :now, 0, NULL, 'series:tt0149460:1:3'), "
            "('k4', 'd', 0, 'ready', '/f4', '/t4', 0, 0, 0, :now, :now, 0, NULL, 'movie:tt0133093'), "
            "('k5', 'e', 0, 'ready', '/f5', '/t5', 0, 0, 0, :now, :now, 0, 12, NULL), "
            "('k6', 'f', 0, 'ready', '/f6', '/t6', 0, 0, 0, :now, :now, 0, NULL, NULL)"
        ), {"now": now})

    command.upgrade(cfg, "head")

    with engine.connect() as conn:
        rows = dict(conn.execute(sa.text("SELECT cache_key, content_id FROM cache_entries")).fetchall())
    assert rows == {
        "k1": "tt0903747:1:1",
        "k2": "tt0111161",
        "k3": "tt0149460:1:3",
        "k4": "tt0133093",
        "k5": None,
        "k6": None,
    }
    indices = {index["name"] for index in sa.inspect(engine).get_indexes("cache_entries")}
    assert "ix_cache_entries_content_id" in indices
