import pytest

from stremio_http_proxy.container.default_container import DefaultContainer


@pytest.fixture(autouse=True)
def _isolated_sqlite(monkeypatch, tmp_path):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "cache.sqlite"))
    monkeypatch.delenv("DATABASE_URL", raising=False)


def test_default_container_requires_app_secret(monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.delenv("APP_SECRET", raising=False)
    DefaultContainer.instance = None

    with pytest.raises(ValueError, match="APP_SECRET environment variable is required"):
        DefaultContainer()


def test_default_container_loads_prefetch_and_download_env_vars(monkeypatch, tmp_path):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("DOWNLOAD_MIN_PROGRESS_WINDOW_SECONDS", "120")
    monkeypatch.setenv("DOWNLOAD_MAX_TOTAL_SECONDS", "1800")
    monkeypatch.setenv("PREFETCH_TARGET_COMPLETED_PER_EPISODE", "2")

    container = DefaultContainer()
    assert container.download_min_progress_window_seconds == 120
    assert container.download_max_total_seconds == 1800
    assert container.prefetch_target_completed_per_episode == 2

    # Also test default values
    DefaultContainer.instance = None
    monkeypatch.delenv("DOWNLOAD_MIN_PROGRESS_WINDOW_SECONDS", raising=False)
    monkeypatch.delenv("DOWNLOAD_MAX_TOTAL_SECONDS", raising=False)
    monkeypatch.delenv("PREFETCH_TARGET_COMPLETED_PER_EPISODE", raising=False)

    default_container = DefaultContainer()
    assert default_container.download_min_progress_window_seconds == 120
    assert default_container.download_max_total_seconds == 2700
    assert default_container.prefetch_target_completed_per_episode == 1


def test_default_container_loads_cache_base_url(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://proxy.example.com")
    monkeypatch.setenv("CACHE_BASE_URL", "http://192.168.1.100:8691")

    container = DefaultContainer()
    assert container.public_base_url == "https://proxy.example.com"
    assert container.cache_base_url == "http://192.168.1.100:8691"

    # Default fallback when CACHE_BASE_URL is not set
    DefaultContainer.instance = None
    monkeypatch.delenv("CACHE_BASE_URL", raising=False)
    default_container = DefaultContainer()
    assert default_container.cache_base_url == "https://proxy.example.com"

    # Default fallback when CACHE_BASE_URL is empty
    DefaultContainer.instance = None
    monkeypatch.setenv("CACHE_BASE_URL", "  ")
    empty_container = DefaultContainer()
    assert empty_container.cache_base_url == "https://proxy.example.com"


def test_default_container_loads_torrserver_internal_url(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("TORRSERVER_BASE_URL", "https://torrserver.example.com")
    monkeypatch.setenv("TORRSERVER_INTERNAL_URL", "http://torrserver:8090")

    container = DefaultContainer()
    assert container.torrserver_base_url == "https://torrserver.example.com"
    assert container.torrserver_internal_url == "http://torrserver:8090"

    # Default fallback when TORRSERVER_INTERNAL_URL is not set
    DefaultContainer.instance = None
    monkeypatch.delenv("TORRSERVER_INTERNAL_URL", raising=False)
    default_container = DefaultContainer()
    assert default_container.torrserver_internal_url == "https://torrserver.example.com"

    # Default fallback when TORRSERVER_INTERNAL_URL is empty
    DefaultContainer.instance = None
    monkeypatch.setenv("TORRSERVER_INTERNAL_URL", "   ")
    empty_container = DefaultContainer()
    assert empty_container.torrserver_internal_url == "https://torrserver.example.com"


def test_default_container_registers_optimize_media_task(monkeypatch):
    from stremio_http_proxy.task.task_registry import TaskRegistry
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    container = DefaultContainer()
    registry = container.get(TaskRegistry)
    assert registry.has("optimize_media")


def test_default_container_download_queue_has_no_media_metadata_service(monkeypatch):
    from stremio_http_proxy.service.download_queue_service import DownloadQueueService

    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    container = DefaultContainer()
    dqs = container.get(DownloadQueueService)
    assert not hasattr(dqs, "media_metadata_service")


def test_default_container_injects_upstream_cached_client_when_enabled(monkeypatch):
    from stremio_http_proxy.client.upstream_client import UpstreamClient
    from stremio_http_proxy.client.upstream_cached_client import UpstreamCachedClient
    from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager

    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("UPSTREAM_CACHE_ENABLED", "true")
    container = DefaultContainer()

    upstream_client = container.get(UpstreamClient)
    assert isinstance(upstream_client, UpstreamCachedClient)
    assert container.get(RedisCacheManager) is not None


def test_default_container_injects_plain_upstream_client_when_disabled(monkeypatch):
    from stremio_http_proxy.client.upstream_client import UpstreamClient
    from stremio_http_proxy.client.upstream_cached_client import UpstreamCachedClient

    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("UPSTREAM_CACHE_ENABLED", "false")
    container = DefaultContainer()

    upstream_client = container.get(UpstreamClient)
    assert type(upstream_client) is UpstreamClient


from stremio_http_proxy.enum.optimize_media_target_enum import OptimizeMediaTargetEnum


def test_default_container_defaults_optimize_media_target_to_compatible(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.delenv("OPTIMIZE_MEDIA_TARGET", raising=False)
    container = DefaultContainer()
    assert container.optimize_media_target == OptimizeMediaTargetEnum.COMPATIBLE


def test_default_container_parses_optimize_media_target_variations(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("OPTIMIZE_MEDIA_TARGET", "web_ready")
    container = DefaultContainer()
    assert container.optimize_media_target == OptimizeMediaTargetEnum.WEB_READY_MP4

    DefaultContainer.instance = None
    monkeypatch.setenv("OPTIMIZE_MEDIA_TARGET", "disabled")
    container2 = DefaultContainer()
    assert container2.optimize_media_target == OptimizeMediaTargetEnum.NONE


def test_default_container_loads_celery_timeout_env_vars(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("CELERY_TASK_TIME_LIMIT", "3600")
    monkeypatch.setenv("CELERY_TASK_SOFT_TIME_LIMIT", "3500")
    monkeypatch.setenv("CELERY_VISIBILITY_TIMEOUT", "7200")

    container = DefaultContainer()
    assert container.celery_task_time_limit == 3600
    assert container.celery_task_soft_time_limit == 3500
    assert container.celery_visibility_timeout == 7200

    DefaultContainer.instance = None
    monkeypatch.delenv("CELERY_TASK_TIME_LIMIT", raising=False)
    monkeypatch.delenv("CELERY_TASK_SOFT_TIME_LIMIT", raising=False)
    monkeypatch.delenv("CELERY_VISIBILITY_TIMEOUT", raising=False)

    default_container = DefaultContainer()
    assert default_container.celery_task_time_limit == 7200
    assert default_container.celery_task_soft_time_limit == 7000
    assert default_container.celery_visibility_timeout == 14400





def test_default_container_loads_qbittorrent_env_vars(monkeypatch):
    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    for key in (
        "QBITTORRENT_URL", "CACHE_HARDLINK_BASE", "QBITTORRENT_SYNC_INTERVAL_SECONDS",
        "TORRENT_RACE_CANDIDATES", "QBITTORRENT_STALL_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    container = DefaultContainer()
    assert container.qbittorrent_url == ""
    assert container.qbittorrent_category == "stremio-proxy"
    assert container.qbittorrent_save_path == "/downloads/stremio-proxy"
    assert container.qbittorrent_downloads_path == "/downloads"
    assert container.cache_hardlink_base is None
    assert container.qbittorrent_sync_interval_seconds == 30
    assert container.torrent_race_candidates == 2

    DefaultContainer.instance = None
    monkeypatch.setenv("QBITTORRENT_URL", "http://qbittorrent:8080")
    monkeypatch.setenv("QBITTORRENT_USERNAME", "admin")
    monkeypatch.setenv("QBITTORRENT_PASSWORD", "pw")
    monkeypatch.setenv("QBITTORRENT_DOWNLOADS_PATH", "/mnt/wd/downloads")
    monkeypatch.setenv("CACHE_HARDLINK_BASE", "/mnt/wd/stremio_http_proxy/var/cache")
    monkeypatch.setenv("QBITTORRENT_SYNC_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("TORRENT_RACE_CANDIDATES", "3")
    monkeypatch.setenv("QBITTORRENT_STALL_SECONDS", "900")
    container = DefaultContainer()
    assert container.qbittorrent_url == "http://qbittorrent:8080"
    assert container.qbittorrent_downloads_path == "/mnt/wd/downloads"
    assert container.cache_hardlink_base == "/mnt/wd/stremio_http_proxy/var/cache"
    assert container.qbittorrent_sync_interval_seconds == 60
    assert container.torrent_race_candidates == 3
    assert container.qbittorrent_stall_seconds == 900
