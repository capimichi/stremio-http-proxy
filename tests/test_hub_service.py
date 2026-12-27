import time
from unittest.mock import MagicMock
import pytest

from stremio_http_proxy.entity.cache_entry import CacheEntry as CacheEntryRecord
from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.manager.db_manager import DbManager
from stremio_http_proxy.model.cache_entry import CacheEntry as CacheEntryModel
from stremio_http_proxy.repository.playback_history_repository import PlaybackHistoryRepository
from stremio_http_proxy.service.hub_service import HubService


@pytest.fixture
def db_manager(tmp_path):
    sqlite_file = tmp_path / "test_hub.sqlite"
    return DbManager(str(sqlite_file))


@pytest.fixture
def playback_history_repo(db_manager):
    return PlaybackHistoryRepository(db_manager)


def test_playback_history_record_and_list(playback_history_repo):
    entry1 = playback_history_repo.record_playback(
        content_id="tt0944947:1:1",
        content_type="series",
        title="Game of Thrones S01E01",
        poster="https://example.com/poster.jpg",
        category="tv",
        source_link="magnet:?xt=urn:btih:abc123def456",
        infohash="abc123def456",
        file_index=1,
    )
    assert entry1.id is not None
    assert entry1.content_id == "tt0944947:1:1"

    # Record another playback for same content_id later
    time.sleep(0.01)
    entry2 = playback_history_repo.record_playback(
        content_id="tt0944947:1:2",
        content_type="series",
        title="Game of Thrones S01E02",
    )

    recent = playback_history_repo.list_recent(limit=10)
    assert len(recent) == 2
    assert recent[0].content_id == "tt0944947:1:2"
    assert recent[1].content_id == "tt0944947:1:1"


def test_hub_service_get_recent_media(playback_history_repo):
    playback_history_repo.record_playback(
        content_id="tt111:1:1",
        content_type="series",
        title="Show S01E01",
        poster="https://img.test/p.jpg",
    )

    mock_cache_manager = MagicMock()
    mock_entry = CacheEntryModel(
        cache_key="hash1:1",
        infohash="hash1",
        cache_index=1,
        status=CacheEntryStatusEnum.READY.value,
        title="Show S01E01 1080p",
        size_bytes=1000000000,
        file_path="/tmp/video.mkv",
        tmp_path="/tmp/video.mkv.tmp",
    )
    mock_cache_manager.get_entries_for_content.return_value = [("hash1:1", mock_entry)]
    mock_cache_manager.parse_cache_key.return_value = ("hash1", 1)

    mock_prefetch_service = MagicMock()

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=mock_prefetch_service,
    )

    recent = service.get_recent_media(limit=5)
    assert len(recent) == 1
    item = recent[0]
    assert item["content_id"] == "tt111:1:1"
    assert item["imdb_id"] == "tt111"
    assert item["season"] == 1
    assert item["episode"] == 1
    assert item["status"] == "ready"
    assert item["streams_count"] == 1
    assert "stremio://detail/series/tt111/1/1" in item["stremio_url"]


def test_hub_service_cache_season(playback_history_repo):
    from unittest.mock import patch
    mock_cache_manager = MagicMock()
    mock_prefetch_service = MagicMock()

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=mock_prefetch_service,
    )

    # 1. With Celery available
    with patch("stremio_http_proxy.task.fetch_media_task.fetch_media_task.apply_async") as mock_celery:
        res = service.cache_season(content_id="tt999", season=2, total_episodes=5, category="tv")
        assert res["success"] is True
        assert res["enqueued_count"] == 5
        assert mock_celery.call_count == 5
        assert mock_prefetch_service.schedule_prefetch.call_count == 0

    # 2. Fallback to prefetch_service when Celery fails
    with patch("stremio_http_proxy.task.fetch_media_task.fetch_media_task.apply_async", side_effect=Exception("celery down")):
        res = service.cache_season(content_id="tt999", season=2, total_episodes=5, category="tv")
        assert res["success"] is True
        assert res["enqueued_count"] == 5
        assert mock_prefetch_service.schedule_prefetch.call_count == 5


def test_hub_service_cache_episode(playback_history_repo):
    from unittest.mock import patch
    mock_cache_manager = MagicMock()
    mock_prefetch_service = MagicMock()

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=mock_prefetch_service,
    )

    # 1. With Celery available
    with patch("stremio_http_proxy.task.fetch_media_task.fetch_media_task.apply_async") as mock_celery:
        mock_celery.return_value = MagicMock(id="celery-job-123")
        res = service.cache_episode(content_id="tt999", season=2, episode=4, content_type="series")
        assert res["success"] is True
        assert res["content_id"] == "tt999:2:4"
        assert res["job_id"] == "celery-job-123"
        mock_celery.assert_called_once()
        assert mock_prefetch_service.schedule_prefetch.call_count == 0

    # 2. Fallback to prefetch_service
    mock_prefetch_service.schedule_prefetch.return_value = True
    with patch("stremio_http_proxy.task.fetch_media_task.fetch_media_task.apply_async", side_effect=Exception("celery down")):
        res = service.cache_episode(content_id="tt999", season=2, episode=4, content_type="series")
        assert res["success"] is True
        assert res["content_id"] == "tt999:2:4"
        assert res["job_id"] is True
        mock_prefetch_service.schedule_prefetch.assert_called_once()


def test_hub_service_library(db_manager, playback_history_repo):
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository
    media_repo = MediaRepository(db_manager)
    media_item_repo = MediaItemRepository(db_manager)
    media = media_repo.upsert_media(imdb_id="tt0903747", media_type="series", title="Breaking Bad", year="2008")
    media_item_repo.upsert_media_item(media_id=media.id, season=1, episode=1, title="Pilot")

    mock_cache_manager = MagicMock()
    mock_cache_manager.summarize_entries_by_media.return_value = {}
    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=MagicMock(),
        media_repository=media_repo, media_item_repository=media_item_repo,
    )

    lib = service.get_library()
    assert lib["total"] == 1
    assert lib["items"][0]["title"] == "Breaking Bad"
    assert lib["items"][0]["total_episodes_count"] == 1

    # Delete media
    del_res = service.delete_media("tt0903747")
    assert del_res["success"] is True
    lib_after = service.get_library()
    assert lib_after["total"] == 0


def test_hub_service_get_season_cache_status(playback_history_repo):
    mock_cache_manager = MagicMock()
    mock_entry_ep1 = CacheEntryModel(
        cache_key="hash1:1",
        infohash="hash1",
        cache_index=1,
        content_id="tt999:1:1",
        status=CacheEntryStatusEnum.READY.value,
        title="Show S01E01",
        size_bytes=1000,
        progress_percent=100.0,
        file_path="/tmp/ep1.mkv",
        tmp_path="/tmp/ep1.mkv.tmp",
    )
    mock_entry_ep2 = CacheEntryModel(
        cache_key="hash2:1",
        infohash="hash2",
        cache_index=1,
        content_id="tt999:1:2",
        status=CacheEntryStatusEnum.DOWNLOADING.value,
        title="Show S01E02",
        size_bytes=0,
        progress_percent=45.5,
        file_path="/tmp/ep2.mkv",
        tmp_path="/tmp/ep2.mkv.tmp",
    )
    mock_cache_manager.get_entries_for_content_prefix.return_value = [
        ("hash1:1", mock_entry_ep1),
        ("hash2:1", mock_entry_ep2),
    ]

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=MagicMock(),
    )

    statuses = service.get_season_cache_status("tt999", 1)
    mock_cache_manager.get_entries_for_content_prefix.assert_called_once_with("tt999:1:")
    assert 1 in statuses
    assert statuses[1]["status"] == "ready"
    assert statuses[1]["progress_percent"] == 100.0
    assert 2 in statuses
    assert statuses[2]["status"] == "downloading"
    assert statuses[2]["progress_percent"] == 45.5


def test_hub_service_get_tasks(playback_history_repo):
    from unittest.mock import patch
    mock_cache_manager = MagicMock()
    mock_prefetch_service = MagicMock()

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=mock_prefetch_service,
    )

    celery_tasks = [
        {
            "id": "celery-1",
            "name": "fetch_next_episode",
            "arguments": {"content_type": "series", "content_id": "tt123:1:2"},
            "status": "pending",
            "scheduled_at": time.time() + 60,
            "created_at": time.time(),
            "updated_at": time.time(),
            "attempt": 0,
            "max_attempts": 3,
            "last_error": None,
            "claimed_by": None,
        }
    ]

    with patch.object(service, "_inspect_celery_tasks", return_value=celery_tasks):
        tasks = service.get_tasks()
    assert len(tasks) == 1
    assert tasks[0]["display_name"] == "Smart Prefetch Episodio"
    assert tasks[0]["season"] == 1
    assert tasks[0]["episode"] == 2
    assert tasks[0]["remaining_seconds"] > 0


def test_hub_service_get_tasks_resolves_title_for_series_content_id(db_manager, playback_history_repo):
    from unittest.mock import patch
    from stremio_http_proxy.repository.media_repository import MediaRepository

    media_repo = MediaRepository(db_manager)
    media_repo.upsert_media(imdb_id="tt123", media_type="series", title="Show Title")
    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=MagicMock(),
        next_episode_prefetch_service=MagicMock(),
        media_repository=media_repo,
    )
    celery_tasks = [
        {
            "id": "celery-1",
            "name": "fetch_media",
            "arguments": {"content_type": "series", "content_id": "tt123:1:2"},
            "status": "pending",
            "scheduled_at": time.time(),
            "created_at": time.time(),
            "updated_at": time.time(),
        }
    ]

    with patch.object(service, "_inspect_celery_tasks", return_value=celery_tasks):
        tasks = service.get_tasks()

    assert tasks[0]["media_title"] == "Show Title"
    assert tasks[0]["season"] == 1
    assert tasks[0]["episode"] == 2


def test_hub_service_library_cached_only_paginates_after_filtering(db_manager, playback_history_repo):
    from stremio_http_proxy.repository.media_repository import MediaRepository
    from stremio_http_proxy.repository.media_item_repository import MediaItemRepository
    from stremio_http_proxy.manager.cache_manager import CacheManager
    from stremio_http_proxy.logger.logger_factory import LoggerFactory

    from pathlib import Path as _Path

    media_repo = MediaRepository(db_manager)
    media_item_repo = MediaItemRepository(db_manager)
    db_parent = _Path(db_manager.engine.url.database).parent
    cache_manager = CacheManager(str(db_parent), db_manager, 7, 20, LoggerFactory(str(db_parent / "logs")))

    cached_media = media_repo.upsert_media(imdb_id="tt001", media_type="movie", title="Cached Movie")
    cached_item = media_item_repo.upsert_media_item(media_id=cached_media.id)
    uncached_media = media_repo.upsert_media(imdb_id="tt002", media_type="movie", title="Uncached Movie")
    media_item_repo.upsert_media_item(media_id=uncached_media.id)

    entry = cache_manager.get_entry("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:0").model_copy(
        update={
            "status": CacheEntryStatusEnum.READY.value,
            "media_item_id": cached_item.id,
        }
    )
    cache_manager._write_entry("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:0", entry)

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=cache_manager,
        next_episode_prefetch_service=MagicMock(),
        media_repository=media_repo,
        media_item_repository=media_item_repo,
    )

    page = service.get_library(cached_only=True, limit=1, offset=0)

    assert [item["id"] for item in page["items"]] == [cached_media.id]
    assert page["total"] == 1
    assert page["items"][0]["ready_streams_count"] == 1
    assert page["items"][0]["cached_episodes_count"] == 1
    assert page["items"][0]["total_episodes_count"] == 1


def test_optimize_media_analyze_streams_ignores_attached_pic(tmp_path):
    from stremio_http_proxy.enum.optimize_media_target_enum import OptimizeMediaTargetEnum
    from stremio_http_proxy.task.optimize_media_task import OptimizeMediaTask

    task = OptimizeMediaTask(MagicMock(), MagicMock(), optimize_media_target=OptimizeMediaTargetEnum.WEB_READY_MP4)
    probe_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "mjpeg",
                "pix_fmt": "yuvj420p",
                "disposition": {"attached_pic": 1},
            },
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "disposition": {"attached_pic": 0},
            },
            {"codec_type": "audio", "codec_name": "aac", "channels": 2},
        ]
    }

    fully_ready, video_ready, audio_ready = task._analyze_streams(probe_data, "mp4")

    assert video_ready is True
    assert audio_ready is True
    assert fully_ready is True


@pytest.mark.asyncio
async def test_hub_service_retry_stream(playback_history_repo):
    from unittest.mock import AsyncMock, patch

    mock_cache_manager = MagicMock()
    mock_cache_manager.reenqueue_entry = AsyncMock(return_value=True)

    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=MagicMock(),
    )

    with patch("stremio_http_proxy.task.download_media_task.download_media_task.apply_async") as mock_apply:
        res = await service.retry_stream("hash:1")
        assert res["success"] is True
        assert res["cache_key"] == "hash:1"
        mock_apply.assert_called_once_with(args=["hash:1"], queue="downloads")
    mock_cache_manager.reenqueue_entry.assert_awaited_once_with("hash:1")


def test_hub_service_delete_stream(playback_history_repo):
    mock_cache_manager = MagicMock()
    service = HubService(
        playback_history_repository=playback_history_repo,
        cache_manager=mock_cache_manager,
        next_episode_prefetch_service=MagicMock(),
    )

    res = service.delete_stream("somehash:0")
    assert res == {"success": True, "cache_key": "somehash:0"}
    mock_cache_manager.mark_deleted.assert_called_once_with("somehash:0", reason="manual_user_request")


