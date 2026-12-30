import pytest

from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.db_manager import DbManager


def build_manager(tmp_path):
    return CacheManager(
        str(tmp_path),
        DbManager(str(tmp_path / "cache.sqlite")),
        7,
        20,
        LoggerFactory(str(tmp_path / "logs")),
    )


def test_failed_cooldown_defaults_to_twelve_hours(tmp_path):
    manager = build_manager(tmp_path)
    assert manager.failed_cooldown_seconds == 12 * 60 * 60


def test_cache_manager_persists_progress_fields(tmp_path):
    manager = build_manager(tmp_path)
    cache_key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 1)

    manager.mark_downloading(cache_key)
    manager.mark_progress(cache_key, 52428800, 104857600, 50.0, 2097152.0)

    entry = manager.get_entry(cache_key)

    assert entry.status == CacheEntryStatusEnum.DOWNLOADING
    assert entry.downloaded_bytes == 52428800
    assert entry.expected_bytes == 104857600
    assert entry.progress_percent == 50.0
    assert entry.download_speed_bytes_per_second == 2097152.0
    assert entry.last_progress_at is not None


def test_cache_manager_uses_sqlite_instead_of_json_files(tmp_path):
    manager = build_manager(tmp_path)
    cache_key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 1)

    manager.mark_downloading(cache_key)

    assert (tmp_path / "cache.sqlite").exists()
    assert list(tmp_path.glob("*/*.json")) == []


def test_build_cache_key_supports_http_urls(tmp_path):
    manager = build_manager(tmp_path)
    url = "https://toastflix.invalid/clone/manifest.m3u8?d=123"
    key = manager.build_cache_key(url)
    assert key is not None
    assert ":" in key
    prefix, idx = key.split(":", 1)
    assert len(prefix) == 40
    # Deterministic
    assert manager.build_cache_key(url) == key


def test_count_and_candidate_attempted(tmp_path):
    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    media_item_repo = MediaItemRepository(manager.db_manager)
    media = media_repo.upsert_media(imdb_id="tt12345", media_type="series", title="Test Series")
    item = media_item_repo.upsert_media_item(media_id=media.id, season=1, episode=2)

    content_id = "series:tt12345:1:2"
    key1 = "1111111111111111111111111111111111111111:0"
    key2 = "2222222222222222222222222222222222222222:0"

    assert not manager.is_candidate_attempted(key1)
    assert manager.count_active_or_ready_for_content(content_id) == 0
    assert manager.count_ready_for_content(content_id) == 0

    entry1 = manager.get_entry(key1).model_copy(
        update={"status": CacheEntryStatusEnum.QUEUED, "media_item_id": item.id}
    )
    manager._write_entry(key1, entry1)
    assert manager.is_candidate_attempted(key1)
    assert manager.count_active_or_ready_for_content(content_id) == 1
    assert manager.count_ready_for_content(content_id) == 0

    entry1_ready = entry1.model_copy(update={"status": CacheEntryStatusEnum.READY})
    manager._write_entry(key1, entry1_ready)
    assert manager.count_active_or_ready_for_content(content_id) == 1
    assert manager.count_ready_for_content(content_id) == 1

    entry2 = manager.get_entry(key2).model_copy(
        update={"status": CacheEntryStatusEnum.DOWNLOADING, "media_item_id": item.id}
    )
    manager._write_entry(key2, entry2)
    assert manager.count_active_or_ready_for_content(content_id) == 2
    assert manager.count_ready_for_content(content_id) == 1


def test_get_entries_for_content_prefix(tmp_path):
    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    media_item_repo = MediaItemRepository(manager.db_manager)
    media = media_repo.upsert_media(imdb_id="tt12345", media_type="series", title="Test Series")
    item1 = media_item_repo.upsert_media_item(media_id=media.id, season=1, episode=1)
    item2 = media_item_repo.upsert_media_item(media_id=media.id, season=1, episode=2)
    item3 = media_item_repo.upsert_media_item(media_id=media.id, season=2, episode=1)

    key1 = "1111111111111111111111111111111111111111:0"
    key2 = "2222222222222222222222222222222222222222:0"
    key3 = "3333333333333333333333333333333333333333:0"

    entry1 = manager.get_entry(key1).model_copy(
        update={"status": CacheEntryStatusEnum.READY, "media_item_id": item1.id}
    )
    entry2 = manager.get_entry(key2).model_copy(
        update={"status": CacheEntryStatusEnum.DOWNLOADING, "media_item_id": item2.id}
    )
    entry3 = manager.get_entry(key3).model_copy(
        update={"status": CacheEntryStatusEnum.READY, "media_item_id": item3.id}
    )
    manager._write_entry(key1, entry1)
    manager._write_entry(key2, entry2)
    manager._write_entry(key3, entry3)

    results_s1 = manager.get_entries_for_content_prefix("tt12345:1:")
    assert len(results_s1) == 2
    keys_s1 = {k for k, _ in results_s1}
    assert keys_s1 == {key1, key2}

    results_s2 = manager.get_entries_for_content_prefix("tt12345:2:")
    assert len(results_s2) == 1
    assert results_s2[0][0] == key3


def test_write_entry_fallback_on_invalid_media_item_id(tmp_path):
    manager = build_manager(tmp_path)
    key = "4444444444444444444444444444444444444444:0"
    entry = manager.get_entry(key).model_copy(
        update={"status": CacheEntryStatusEnum.QUEUED, "media_item_id": 999999}
    )
    # Should not raise even if foreign key is not found (or gets saved with fallback)
    manager._write_entry(key, entry)
    saved = manager.get_entry(key)
    assert saved.status == CacheEntryStatusEnum.QUEUED


@pytest.mark.asyncio
async def test_reenqueue_entry(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 1)

    # Re-enqueuing non-existent entry returns False
    assert await manager.reenqueue_entry("nonexistent:1") is False

    # Mark failed
    manager.mark_failed(key, "Network timeout", attempt=3)
    entry = manager.get_entry(key)
    assert entry.status == CacheEntryStatusEnum.FAILED
    assert entry.attempt == 3
    assert entry.last_error == "Network timeout"

    # Reenqueue
    success = await manager.reenqueue_entry(key)
    assert success is True

    reenqueued = manager.get_entry(key)
    assert reenqueued.status == CacheEntryStatusEnum.QUEUED
    assert reenqueued.attempt == 0
    assert reenqueued.last_error is None
    assert reenqueued.downloaded_bytes == 0


def test_get_ready_entries_by_content_series_and_movie(tmp_path):
    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    media_item_repo = MediaItemRepository(manager.db_manager)

    media = media_repo.upsert_media(imdb_id="tt0903747", media_type="series", title="Breaking Bad")
    item = media_item_repo.upsert_media_item(media_id=media.id, season=1, episode=1, title="Pilot")

    file_path = tmp_path / "test_ep1.mkv"
    file_path.write_bytes(b"video content")

    key1 = "1111111111111111111111111111111111111111:0"
    entry1 = manager.get_entry(key1).model_copy(
        update={
            "infohash": "1111111111111111111111111111111111111111",
            "cache_index": 0,
            "status": CacheEntryStatusEnum.READY.value,
            "title": "Breaking.Bad.S01E01.720p.mkv",
            "file_path": str(file_path),
            "size_bytes": len(b"video content"),
            "media_item_id": item.id,
            "content_type": "series",
        }
    )
    manager._write_entry(key1, entry1)

    ready = manager.get_ready_entries_by_content("tt0903747:1:1")
    assert len(ready) == 1
    assert ready[0].infohash == "1111111111111111111111111111111111111111"
    assert ready[0].cache_index == 0

    assert len(manager.get_ready_entries_by_content("tt0903747:1:2")) == 0


def test_get_ready_entries_excludes_missing_file_or_non_ready(tmp_path):
    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    media_item_repo = MediaItemRepository(manager.db_manager)

    media = media_repo.upsert_media(imdb_id="tt0111161", media_type="movie", title="The Shawshank Redemption")
    item = media_item_repo.upsert_media_item(media_id=media.id, season=None, episode=None, title="The Shawshank Redemption")

    key1 = "2222222222222222222222222222222222222222:0"
    entry1 = manager.get_entry(key1).model_copy(
        update={
            "infohash": "2222222222222222222222222222222222222222",
            "cache_index": 0,
            "status": CacheEntryStatusEnum.DOWNLOADING.value,
            "title": "Movie Downloading",
            "file_path": str(tmp_path / "nonexistent1.mkv"),
            "media_item_id": item.id,
        }
    )
    manager._write_entry(key1, entry1)

    key2 = "3333333333333333333333333333333333333333:0"
    entry2 = manager.get_entry(key2).model_copy(
        update={
            "infohash": "3333333333333333333333333333333333333333",
            "cache_index": 0,
            "status": CacheEntryStatusEnum.READY.value,
            "title": "Movie Missing File",
            "file_path": str(tmp_path / "missing.mkv"),
            "media_item_id": item.id,
        }
    )
    manager._write_entry(key2, entry2)

    ready = manager.get_ready_entries_by_content("tt0111161")
    assert len(ready) == 0


def test_cache_manager_mark_deleted(tmp_path):
    manager = build_manager(tmp_path)
    infohash = "1234567890123456789012345678901234567890"
    index = 0
    cache_key = manager.build_cache_key_from_parts(infohash, index)

    media_dir = tmp_path / infohash
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / f"{index}.media"
    media_file.write_bytes(b"dummy media content")
    tmp_file = media_dir / f"{index}.part"
    tmp_file.write_bytes(b"dummy tmp content")

    dummy_size = 15 * 1024 * 1024
    entry = manager.get_entry(cache_key).model_copy(
        update={
            "infohash": infohash,
            "cache_index": index,
            "status": CacheEntryStatusEnum.READY.value,
            "title": "Test Title",
            "file_path": str(media_file),
            "size_bytes": dummy_size,
            "downloaded_bytes": dummy_size,
            "progress_percent": 100.0,
        }
    )
    manager._write_entry(cache_key, entry)
    assert manager.is_ready(cache_key) is True
    assert media_file.exists() is True

    # Mark deleted
    deleted_entry = manager.mark_deleted(cache_key, reason="wrong file uploaded")

    assert deleted_entry.status == CacheEntryStatusEnum.DELETED
    assert deleted_entry.last_error == "wrong file uploaded"
    assert deleted_entry.downloaded_bytes == 0
    assert deleted_entry.size_bytes == 0
    assert deleted_entry.progress_percent == 0.0
    assert deleted_entry.file_path == str(media_file)

    # Verify physical file deletion
    assert not media_file.exists()
    assert not tmp_file.exists()
    assert manager.is_ready(cache_key) is False

    # Check persistence
    persisted = manager.get_entry(cache_key)
    assert persisted.status == CacheEntryStatusEnum.DELETED
    assert persisted.last_error == "wrong file uploaded"


def test_cache_manager_uniform_download_dir_lifecycle(tmp_path):
    manager = build_manager(tmp_path)
    cache_key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 0)

    # 1. prepare_download_dir
    work_dir = manager.prepare_download_dir(cache_key)
    assert work_dir.exists() and work_dir.is_dir()
    assert manager.get_download_size(cache_key) == 0

    # 2. Simulate multi-part HLS download with .ytdl file
    video_part = work_dir / "stream.f2150.mp4"
    audio_part = work_dir / "stream.faudio-ita.mp4"
    ytdl_file = work_dir / "stream.f2150.mp4.ytdl"

    video_part.write_bytes(b"v" * 1000)
    audio_part.write_bytes(b"a" * 500)
    ytdl_file.write_bytes(b"metadata" * 10)

    # get_download_size sums files excluding .ytdl
    assert manager.get_download_size(cache_key) == 1500

    # 3. Simulate merge into mkv and finalize_download
    merged_mkv = work_dir / "stream.mkv"
    merged_mkv.write_bytes(b"m" * 1500)
    video_part.unlink()
    audio_part.unlink()

    final_size = manager.finalize_download(cache_key)
    assert final_size == 1500

    # Directory was cleaned up and final file is at media_path
    assert not work_dir.exists()
    media_path = manager._media_path("abcdef1234567890abcdef1234567890abcdef12", 0)
    assert media_path.exists()
    assert media_path.stat().st_size == 1500


def test_cache_manager_uniform_download_dir_cleanup_partial(tmp_path):
    manager = build_manager(tmp_path)
    cache_key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 0)

    work_dir = manager.prepare_download_dir(cache_key)
    (work_dir / "temp_file.part").write_bytes(b"data")

    assert work_dir.exists()
    manager.cleanup_partial(cache_key)
    assert not work_dir.exists()








def test_is_candidate_attempted_failed_cooldown(tmp_path):
    import time
    manager = build_manager(tmp_path)
    key = "3333333333333333333333333333333333333333:0"

    assert not manager.is_candidate_attempted(key)

    # Mark as failed just now
    manager.mark_failed(key, "error occurred", attempt=1)
    assert manager.is_candidate_attempted(key, failed_cooldown_seconds=3600) is True

    # Artificially age the failure past cooldown (e.g., 4000s ago)
    old_time = time.time() - 4000
    entry = manager.get_entry(key).model_copy(update={"last_accessed_at": old_time, "created_at": old_time})
    manager._write_entry(key, entry)

    # After cooldown has elapsed, candidate is eligible again
    assert manager.is_candidate_attempted(key, failed_cooldown_seconds=3600) is False


def test_prune_removes_old_failed_entries(tmp_path):
    import time
    manager = build_manager(tmp_path)
    recent_failed_key = "4444444444444444444444444444444444444444:0"
    old_failed_key = "5555555555555555555555555555555555555555:0"

    # Recent failure (< 24h)
    manager.mark_failed(recent_failed_key, "recent error", attempt=1)

    # Old failure (> 24h, e.g. 30h)
    old_time = time.time() - (30 * 3600)
    manager.mark_failed(old_failed_key, "old error", attempt=1)
    old_entry = manager.get_entry(old_failed_key).model_copy(update={"last_accessed_at": old_time, "created_at": old_time})
    manager._write_entry(old_failed_key, old_entry)

    # Run prune
    manager.prune()

    # Recent failed entry should still exist
    assert manager.get_entry(recent_failed_key).status == CacheEntryStatusEnum.FAILED

    # Old failed entry should be pruned
    assert manager.get_entry(old_failed_key).status == CacheEntryStatusEnum.MISSING


def test_mark_optimizing_sets_lease_expiry(tmp_path):
    import time
    manager = build_manager(tmp_path)
    key = "6666666666666666666666666666666666666666:0"

    before = time.time()
    entry = manager.mark_optimizing(key, 1024)

    assert entry.status == CacheEntryStatusEnum.OPTIMIZING
    assert entry.processing_expires_at is not None
    assert entry.processing_expires_at > before + manager.optimizing_lease_seconds - 5


def test_prune_fails_expired_optimizing_and_removes_opt_temp_files(tmp_path):
    import time
    manager = build_manager(tmp_path)
    infohash = "7777777777777777777777777777777777777777"
    key = f"{infohash}:0"
    entry_dir = tmp_path / infohash
    entry_dir.mkdir(parents=True)
    media_file = entry_dir / "0.media"
    media_file.write_bytes(b"media")
    leftover_mp4 = entry_dir / "0.opt.mp4"
    leftover_mkv = entry_dir / "0.opt.mkv"
    unrelated_opt = entry_dir / "1.opt.mp4"
    for path in (leftover_mp4, leftover_mkv, unrelated_opt):
        path.write_bytes(b"partial")

    manager.mark_optimizing(key, 5)
    expired = manager.get_entry(key).model_copy(update={"processing_expires_at": time.time() - 1})
    manager._write_entry(key, expired)

    manager.prune()

    entry = manager.get_entry(key)
    assert entry.status == CacheEntryStatusEnum.FAILED
    assert entry.processing_expires_at is None
    assert entry.last_error
    assert not leftover_mp4.exists()
    assert not leftover_mkv.exists()
    assert unrelated_opt.exists()


def test_prune_keeps_active_optimizing_entry(tmp_path):
    manager = build_manager(tmp_path)
    key = "8888888888888888888888888888888888888888:0"

    manager.mark_optimizing(key, 1024)
    manager.prune()

    assert manager.get_entry(key).status == CacheEntryStatusEnum.OPTIMIZING


def test_write_entry_retries_only_on_foreign_key_violation(tmp_path, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    item_repo = MediaItemRepository(manager.db_manager)
    media = media_repo.upsert_media(imdb_id="tt777", media_type="movie", title="Movie")
    item = item_repo.upsert_media_item(media_id=media.id)
    key = "9999999999999999999999999999999999999999:0"

    original_save = manager._save_entry
    calls = []

    def flaky_save(cache_key, infohash, index, entry):
        calls.append(entry.media_item_id)
        if entry.media_item_id is not None:
            raise IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed"))
        return original_save(cache_key, infohash, index, entry)

    monkeypatch.setattr(manager, "_save_entry", flaky_save)
    entry = manager.get_entry(key).model_copy(update={"status": CacheEntryStatusEnum.QUEUED, "media_item_id": item.id})
    manager._write_entry(key, entry)

    assert calls == [item.id, None]
    assert manager.get_entry(key).media_item_id is None

    calls.clear()

    def other_error(cache_key, infohash, index, entry):
        calls.append(entry.media_item_id)
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    monkeypatch.setattr(manager, "_save_entry", other_error)
    with pytest.raises(IntegrityError):
        manager._write_entry(key, entry)
    assert calls == [item.id]


def test_summarize_entries_by_media(tmp_path):
    manager = build_manager(tmp_path)
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository

    media_repo = MediaRepository(manager.db_manager)
    item_repo = MediaItemRepository(manager.db_manager)
    media = media_repo.upsert_media(imdb_id="tt123", media_type="series", title="Show")
    ep1 = item_repo.upsert_media_item(media_id=media.id, season=1, episode=1)
    ep2 = item_repo.upsert_media_item(media_id=media.id, season=1, episode=2)

    def write(key, status, media_item_id):
        entry = manager.get_entry(key).model_copy(update={"status": status, "media_item_id": media_item_id})
        manager._write_entry(key, entry)

    write("1" * 40 + ":0", CacheEntryStatusEnum.READY, ep1.id)
    write("2" * 40 + ":0", CacheEntryStatusEnum.READY, ep1.id)
    write("3" * 40 + ":0", CacheEntryStatusEnum.OPTIMIZING, ep2.id)
    write("4" * 40 + ":0", CacheEntryStatusEnum.FAILED, ep2.id)

    summary = manager.summarize_entries_by_media()

    assert summary[media.id] == {"ready": 2, "downloading": 1, "cached_episodes": 1}


def test_qbittorrent_state_enum_mapping():
    from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum as S
    assert S.from_state("stoppedDL").is_stopped()
    assert S.from_state("pausedDL").is_stopped()
    assert S.from_state("pausedUP").is_seeding()       # legacy paused-seeding
    assert S.from_state("stalledUP").is_seeding()
    assert S.from_state("metaDL").is_meta_pending()
    assert S.from_state("queuedDL").is_healthy_waiting()
    assert S.from_state("checkingResumeData").is_healthy_waiting()
    assert S.from_state("moving").is_moving()
    assert S.from_state("stalledDL").is_downloading_activity()
    assert S.from_state("downloading").is_downloading_activity()
    assert S.from_state("weird").is_healthy_waiting() is False
    assert S.from_state("weird").is_downloading_activity() is True   # UNKNOWN counts as download activity -> can stall
    assert S.from_state("error").is_error()
    assert S.from_state("missingFiles").is_error()
    assert S.from_state("stoppedDL").is_healthy_waiting() is False


def test_cache_manager_persists_qbittorrent_mapping_fields(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 1)
    manager.mark_downloading(key)
    entry = manager.get_entry(key)
    manager._write_entry(key, entry.model_copy(update={
        "qb_file_index": 3, "qb_rel_path": "Show/S01E01.mkv",
        "qb_owner": QbittorrentOwnershipEnum.OWNED, "qb_raised_priority": True,
        "race_group": "tt123:1:1", "source_filename": "S01E01.mkv", "source_video_size": 123,
    }))
    stored = manager.get_entry(key)
    assert stored.qb_file_index == 3 and stored.qb_rel_path == "Show/S01E01.mkv"
    assert stored.qb_owner == QbittorrentOwnershipEnum.OWNED and stored.qb_raised_priority is True
    assert stored.race_group == "tt123:1:1" and stored.source_filename == "S01E01.mkv"
    assert stored.source_video_size == 123
    assert CacheEntryStatusEnum.CANCELLED == "cancelled"


def test_try_mark_cancelled_is_conditional(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    assert manager.try_mark_cancelled(key, "race_lost") is False   # MISSING not allowed
    manager.mark_downloading(key, attempt=1)
    assert manager.try_mark_cancelled(key, "race_lost") is True
    assert manager.get_entry(key).status == CacheEntryStatusEnum.CANCELLED
    assert manager.try_mark_cancelled(key, "race_lost") is False   # already cancelled
    assert manager.try_mark_downloading(key, attempt=2) is None    # cancelled cannot revive
    assert manager.try_mark_progress(key, 10, 100, 10.0, 1.0, True) is False
    assert manager.is_candidate_attempted(key) is False


def test_try_mark_progress_advance_clock_flag(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("b" * 40, 1)
    manager.mark_downloading(key, attempt=1)
    manager.try_mark_progress(key, 100, 1000, 10.0, 50.0, advance_clock=False)
    first = manager.get_entry(key).last_progress_at
    import time; time.sleep(0.01)
    manager.try_mark_progress(key, 100, 1000, 10.0, 0.0, advance_clock=False)
    assert manager.get_entry(key).last_progress_at == first
    manager.try_mark_progress(key, 200, 1000, 20.0, 50.0, advance_clock=True)
    assert manager.get_entry(key).last_progress_at > first
    assert manager.get_entry(key).downloaded_bytes == 200


def test_try_mark_downloading_only_from_allowed(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("c" * 40, 1)
    assert manager.try_mark_downloading(key, attempt=1) is not None   # MISSING -> DOWNLOADING
    assert manager.try_mark_downloading(key, attempt=2) is not None   # DOWNLOADING re-mark allowed
    manager.mark_ready(key, 20 * 1024 * 1024)
    assert manager.try_mark_downloading(key, attempt=3) is None       # READY not allowed


def test_try_mark_failed_does_not_increment_attempt_and_is_conditional(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("d" * 40, 1)
    assert manager.try_mark_failed(key, "nope", attempt=1) is False   # MISSING not allowed
    manager.try_mark_downloading(key, attempt=2)
    assert manager.try_mark_failed(key, "boom", attempt=2) is True
    entry = manager.get_entry(key)
    assert entry.status == CacheEntryStatusEnum.FAILED and entry.attempt == 2
    assert manager.try_mark_failed(key, "again", attempt=3) is False
    assert manager.try_mark_optimizing(key, 100) is False


def test_try_mark_optimizing_only_from_downloading(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("e" * 40, 1)
    assert manager.try_mark_optimizing(key, 100) is False
    manager.try_mark_downloading(key, attempt=1)
    assert manager.try_mark_optimizing(key, 100) is True
    entry = manager.get_entry(key)
    assert entry.status == CacheEntryStatusEnum.OPTIMIZING and entry.size_bytes == 100
    assert manager.try_mark_optimizing(key, 100) is False


def test_set_qb_mapping_and_race_group_and_active_by_infohash(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    manager = build_manager(tmp_path)
    k1 = manager.build_cache_key_from_parts("a" * 40, 1)
    k2 = manager.build_cache_key_from_parts("a" * 40, 2)
    for key in (k1, k2):
        manager.mark_downloading(key)
        manager._write_entry(key, manager.get_entry(key).model_copy(update={"race_group": "tt9:1:1"}))
    assert manager.try_set_qb_mapping(k1, 2, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, True) is True
    e1 = manager.get_entry(k1)
    assert (e1.qb_file_index, e1.qb_rel_path, e1.qb_owner, e1.qb_raised_priority) == (2, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, True)
    assert {e.cache_key for e in manager.get_entries_by_race_group("tt9:1:1")} == {k1, k2}
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1, k2}
    assert manager.try_mark_cancelled(k2, "race_lost", allowed=(CacheEntryStatusEnum.DOWNLOADING,)) is True
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1}
    assert {e.cache_key for e in manager.list_inflight_entries_by_infohash("a" * 40)} == {k1}
    assert manager.count_ready_or_optimizing_for_race_group("tt9:1:1") == 0
    manager.mark_optimizing(k1, 123)
    assert manager.count_ready_or_optimizing_for_race_group("tt9:1:1") == 1
    assert manager.list_inflight_entries_by_infohash("a" * 40) == []
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1}
    # mapping cannot be written on a cancelled row
    assert manager.try_set_qb_mapping(k2, 1, "x", QbittorrentOwnershipEnum.OWNED, False) is False


def test_clear_qb_mapping_only_for_terminal_rows(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("f" * 40, 1)
    manager.mark_downloading(key)
    manager.try_set_qb_mapping(key, 1, "a.mkv", QbittorrentOwnershipEnum.OWNED, True)
    assert manager.clear_qb_mapping(key) is False          # DOWNLOADING untouched
    assert manager.get_entry(key).qb_owner == QbittorrentOwnershipEnum.OWNED
    assert manager.try_mark_cancelled(key, "race_lost", allowed=(CacheEntryStatusEnum.DOWNLOADING,)) is True
    assert manager.clear_qb_mapping(key) is True
    e = manager.get_entry(key)
    assert e.qb_owner is None and e.qb_file_index is None and e.qb_rel_path is None and e.qb_raised_priority is False
    assert manager.clear_qb_mapping(key) is False


def test_import_completed_file_hardlinks_without_moving_source(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    src = tmp_path / "downloads" / "Sintel" / "Sintel.mp4"
    src.parent.mkdir(parents=True); src.write_bytes(b"video-bytes")
    assert manager.import_completed_file(key, str(src)) == 11
    media = tmp_path / ("a" * 40) / "1.media"
    assert media.read_bytes() == b"video-bytes" and src.exists()
    assert media.stat().st_ino == src.stat().st_ino and src.stat().st_nlink == 2
    media.unlink(); assert src.read_bytes() == b"video-bytes"


def test_import_completed_file_hardlink_base_and_failure_cleanup(tmp_path, monkeypatch):
    manager = build_manager(tmp_path / "appvar")
    base = tmp_path / "mnt" / "var" / "cache"
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    src = tmp_path / "mnt" / "downloads" / "S" / "S.mkv"
    src.parent.mkdir(parents=True); src.write_bytes(b"x" * 5)
    assert manager.import_completed_file(key, str(src), hardlink_base=str(base)) == 5
    imported = base / ("a" * 40) / "1.media"
    assert imported.read_bytes() == b"x" * 5 and imported.stat().st_ino == src.stat().st_ino
    assert not (base / ("a" * 40) / "1.media.import").exists()
    assert not (tmp_path / "appvar" / ("a" * 40) / "1.media").exists()

    import os, shutil
    real_link = os.link
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("EXDEV")))
    def boom(source, dst, *a, **k):
        from pathlib import Path
        Path(dst).write_bytes(b"partial")
        raise OSError("disk full")
    monkeypatch.setattr(shutil, "copy2", boom)
    with pytest.raises(OSError):
        manager.import_completed_file(key, str(src), hardlink_base=str(tmp_path / "other"))
    assert not list((tmp_path / "other").rglob("*.import"))
    # a failed copy over an existing media file leaves the media file intact
    existing = base / ("a" * 40) / "1.media"
    with pytest.raises(OSError):
        manager.import_completed_file(key, str(src), hardlink_base=str(base))
    assert existing.read_bytes() == b"x" * 5
    monkeypatch.setattr(os, "link", real_link)


@pytest.mark.asyncio
async def test_enqueue_play_on_prefetched_active_entry_keeps_race_group_and_mapping(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    from stremio_http_proxy.model.download_job import DownloadJob
    import time as _time
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 2)
    assert await manager.enqueue_download(DownloadJob(
        job_id="p", cache_key=key, link="magnet:?xt=urn:btih:" + "a" * 40, index=2,
        race_group="tt1:1:2", filename="S01E01.mkv", video_size=100,
        enqueued_at=_time.time(), available_at=_time.time(),
    )) is True
    manager.try_mark_downloading(key, attempt=1)
    manager.try_set_qb_mapping(key, 1, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, False)

    enqueued = await manager.enqueue_download(DownloadJob(
        job_id="play", cache_key=key, link="magnet:?xt=urn:btih:" + "a" * 40, index=2,
        race_group=None, filename=None, video_size=None,
        enqueued_at=_time.time(), available_at=_time.time(),
    ))
    assert enqueued is False
    e = manager.get_entry(key)
    assert e.race_group == "tt1:1:2" and e.qb_owner == QbittorrentOwnershipEnum.OWNED
    assert e.qb_file_index == 1 and e.source_filename == "S01E01.mkv" and e.source_video_size == 100


@pytest.mark.asyncio
async def test_enqueue_inactive_entry_resets_qb_mapping(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    from stremio_http_proxy.model.download_job import DownloadJob
    import time as _time
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 2)
    manager.try_mark_downloading(key, attempt=1)
    manager.try_set_qb_mapping(key, 1, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, True)
    manager._write_entry(key, manager.get_entry(key).model_copy(update={"race_group": "old"}))
    manager.try_mark_failed(key, "x", attempt=1)
    assert await manager.enqueue_download(DownloadJob(
        job_id="p", cache_key=key, link="magnet:?xt=urn:btih:" + "a" * 40, index=2,
        race_group="new", filename="S01E02.mkv", video_size=200,
        enqueued_at=_time.time(), available_at=_time.time(),
    )) is True
    e = manager.get_entry(key)
    assert e.qb_owner is None and e.qb_file_index is None and e.qb_rel_path is None and e.qb_raised_priority is False
    assert e.race_group == "new" and e.source_filename == "S01E02.mkv" and e.source_video_size == 200
