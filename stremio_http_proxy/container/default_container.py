import logging
import os

from dotenv import load_dotenv
from injector import Injector

from celery import Celery
from celery.signals import after_setup_logger, after_setup_task_logger

from stremio_http_proxy.client.qbittorrent_client import QbittorrentClient
from stremio_http_proxy.client.tmdb_client import TMDBClient
from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.client.upstream_client import UpstreamClient
from stremio_http_proxy.client.upstream_cached_client import UpstreamCachedClient
from stremio_http_proxy.command.serve_command import ServeCommand
from stremio_http_proxy.config.celery_config import CeleryConfig
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.db_manager import DbManager
from stremio_http_proxy.manager.jinja_manager import JinjaManager
from stremio_http_proxy.manager.job_queue_manager import JobQueueManager
from stremio_http_proxy.model.torrent_timings import TorrentTimings
from stremio_http_proxy.manager.media_asset_manager import MediaAssetManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager

import stremio_http_proxy.entity.playback_history  # noqa: F401 — ensure table creation
import stremio_http_proxy.entity.media  # noqa: F401 — ensure table creation
import stremio_http_proxy.entity.media_item  # noqa: F401 — ensure table creation
from stremio_http_proxy.enum.optimize_media_target_enum import OptimizeMediaTargetEnum
from stremio_http_proxy.controller.hub_controller import HubController
from stremio_http_proxy.repository.media_repository import MediaRepository
from stremio_http_proxy.repository.media_item_repository import MediaItemRepository
from stremio_http_proxy.repository.playback_history_repository import PlaybackHistoryRepository
from stremio_http_proxy.service.hub_service import HubService
from stremio_http_proxy.service.media_metadata_service import MediaMetadataService
from stremio_http_proxy.service.download_queue_service import DownloadQueueService
from stremio_http_proxy.service.file_resolver_service import FileResolverService
from stremio_http_proxy.task.enrich_media_metadata_task import EnrichMediaMetadataTask

from stremio_http_proxy.service.basic_auth_service import BasicAuthService
from stremio_http_proxy.service.cache_service import CacheService
from stremio_http_proxy.service.cache_token_service import CacheTokenService
from stremio_http_proxy.service.dashboard_service import DashboardService
from stremio_http_proxy.service.next_episode_prefetch_service import NextEpisodePrefetchService
from stremio_http_proxy.service.content_browser_service import ContentBrowserService
from stremio_http_proxy.service.stream_rewrite_service import StreamRewriteService
from stremio_http_proxy.service.torrent_health_service import TorrentHealthService
from stremio_http_proxy.task.task_registry import TaskRegistry
from stremio_http_proxy.task.fetch_media_task import FetchMediaTask
from stremio_http_proxy.task.fetch_next_episode_task import FetchNextEpisodeTask
from stremio_http_proxy.task.optimize_media_task import OptimizeMediaTask
from stremio_http_proxy.task.download_media_task import DownloadMediaTask
from stremio_http_proxy.task.cleanup_cache_task import CleanupCacheTask
from stremio_http_proxy.task.qbittorrent_sync_task import QbittorrentSyncTask
from stremio_http_proxy.task_names import TASK_QUEUE
from stremio_http_proxy.service.torrent_download_service import TorrentDownloadService
from stremio_http_proxy.controller.playback_controller import PlaybackController


class DefaultContainer:
    instance = None

    @staticmethod
    def getInstance() -> "DefaultContainer":
        if DefaultContainer.instance is None:
            DefaultContainer.instance = DefaultContainer()
        return DefaultContainer.instance

    def __init__(self):
        self.injector = Injector()
        load_dotenv()
        self._init_variables()
        self._init_logging()
        self._init_celery()
        self._init_bindings()

    def get(self, key):
        return self.injector.get(key)

    def get_var(self, key: str):
        return getattr(self, key)

    def _init_variables(self) -> None:
        self.app_name = os.environ.get("APP_NAME", "Stremio HTTP Proxy")
        self.debug = os.environ.get("DEBUG", "false").lower() == "true"
        self.api_host = os.environ.get("API_HOST", "0.0.0.0")
        self.api_port = int(os.environ.get("API_PORT", "8691"))
        self.upstream_base_url = os.environ.get("UPSTREAM_BASE_URL", "https://example.com")
        self.torrserver_base_url = os.environ.get("TORRSERVER_BASE_URL", "http://localhost:8090")
        self.torrserver_internal_url = (
            os.environ.get("TORRSERVER_INTERNAL_URL", "").strip() or self.torrserver_base_url
        )
        self.torrserver_basic_auth_user = os.environ.get("TORRSERVER_BASIC_AUTH_USER")
        self.torrserver_basic_auth_password = os.environ.get("TORRSERVER_BASIC_AUTH_PASSWORD")
        self.public_base_url = os.environ.get("PUBLIC_BASE_URL", f"http://localhost:{self.api_port}")
        self.cache_base_url = os.environ.get("CACHE_BASE_URL", "").strip() or self.public_base_url
        self.app_secret = os.environ.get("APP_SECRET")
        self.dashboard_basic_auth_user = os.environ.get("DASHBOARD_BASIC_AUTH_USER")
        self.dashboard_basic_auth_password = os.environ.get("DASHBOARD_BASIC_AUTH_PASSWORD")
        self.cache_token_ttl_seconds = int(os.environ.get("CACHE_TOKEN_TTL_SECONDS", str(72 * 60 * 60)))
        self.log_dir = os.environ.get("LOG_DIR", "var/log")
        self.local_cache_dir = os.environ.get("LOCAL_CACHE_DIR", "var/cache")
        self.media_dir = os.environ.get("MEDIA_DIR", "var/media")
        self.sqlite_path = os.environ.get("SQLITE_PATH", "var/db/cache.sqlite")
        self.database_url = os.environ.get("DATABASE_URL")
        self.local_cache_max_age_days = int(os.environ.get("LOCAL_CACHE_MAX_AGE_DAYS", "7"))
        self.local_cache_max_size_gb = int(os.environ.get("LOCAL_CACHE_MAX_SIZE_GB", "20"))
        self.failed_cache_cooldown_seconds = int(os.environ.get("FAILED_CACHE_COOLDOWN_SECONDS", str(12 * 60 * 60)))
        self.download_max_attempts = int(os.environ.get("DOWNLOAD_MAX_ATTEMPTS", "3"))
        self.download_connect_timeout_seconds = int(os.environ.get("DOWNLOAD_CONNECT_TIMEOUT_SECONDS", "10"))
        self.download_min_progress_bytes = int(os.environ.get("DOWNLOAD_MIN_PROGRESS_BYTES", str(32 * 1024 * 1024)))
        self.download_min_progress_window_seconds = int(os.environ.get("DOWNLOAD_MIN_PROGRESS_WINDOW_SECONDS", "120"))
        self.download_max_total_seconds = int(os.environ.get("DOWNLOAD_MAX_TOTAL_SECONDS", str(45 * 60)))
        self.download_progress_log_interval_seconds = int(os.environ.get("DOWNLOAD_PROGRESS_LOG_INTERVAL_SECONDS", "10"))
        self.cache_enabled = os.environ.get("CACHE_ENABLED", "true").lower() == "true"
        self.torrserver_health_check_enabled = os.environ.get("TORRSERVER_HEALTH_CHECK_ENABLED", "false").lower() == "true"
        self.torrserver_health_check_timeout_seconds = int(os.environ.get("TORRSERVER_HEALTH_CHECK_TIMEOUT_SECONDS", "15"))
        self.next_episode_prefetch_enabled = os.environ.get("NEXT_EPISODE_PREFETCH_ENABLED", "true").lower() == "true"
        self.prefetch_target_completed_per_episode = int(os.environ.get("PREFETCH_TARGET_COMPLETED_PER_EPISODE", "1"))
        self.prefetch_delay_seconds = int(os.environ.get("PREFETCH_DELAY_SECONDS", "120"))
        self.log_level = os.environ.get("LOG_LEVEL", "INFO")
        self.request_timeout_seconds = int(os.environ.get("REQUEST_TIMEOUT_SECONDS", "20"))
        self.template_dir = os.environ.get("TEMPLATE_DIR", "templates")
        self.tmdb_api_key = os.environ.get("TMDB_API_KEY")
        self.optimize_media_enabled = os.environ.get("OPTIMIZE_MEDIA_ENABLED", "true").lower() == "true"
        self.optimize_media_target = OptimizeMediaTargetEnum.from_str(os.environ.get("OPTIMIZE_MEDIA_TARGET"))
        self.optimize_media_gpu_enabled = os.environ.get("OPTIMIZE_MEDIA_GPU_ENABLED", "true").lower() == "true"
        self.optimize_media_vaapi_device = os.environ.get("OPTIMIZE_MEDIA_VAAPI_DEVICE", "/dev/dri/renderD128")
        self.optimize_media_preset = os.environ.get("OPTIMIZE_MEDIA_PRESET", "ultrafast")
        self.redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        self.upstream_cache_enabled = os.environ.get("UPSTREAM_CACHE_ENABLED", "true").lower() == "true"
        self.upstream_cache_ttl_seconds = int(os.environ.get("UPSTREAM_CACHE_TTL_SECONDS", "172800"))
        self.celery_broker_url = os.environ.get("CELERY_BROKER_URL", self.redis_url)
        self.celery_result_backend = os.environ.get("CELERY_RESULT_BACKEND", self.redis_url)
        self.timezone = os.environ.get("TIMEZONE", "Europe/Rome")
        self.celery_connection_timeout = float(os.environ.get("CELERY_CONNECTION_TIMEOUT_SECONDS", "2"))
        self.celery_socket_timeout = float(os.environ.get("CELERY_SOCKET_TIMEOUT_SECONDS", "10"))
        self.celery_task_time_limit = int(os.environ.get("CELERY_TASK_TIME_LIMIT", "7200"))
        self.celery_task_soft_time_limit = int(os.environ.get("CELERY_TASK_SOFT_TIME_LIMIT", "7000"))
        self.celery_visibility_timeout = int(os.environ.get("CELERY_VISIBILITY_TIMEOUT", "14400"))
        self.qbittorrent_url = os.environ.get("QBITTORRENT_URL", "").strip()
        self.qbittorrent_username = os.environ.get("QBITTORRENT_USERNAME", "")
        self.qbittorrent_password = os.environ.get("QBITTORRENT_PASSWORD", "")
        self.qbittorrent_timeout_seconds = int(os.environ.get("QBITTORRENT_TIMEOUT_SECONDS", "15"))
        self.qbittorrent_category = os.environ.get("QBITTORRENT_CATEGORY", "stremio-proxy")
        self.qbittorrent_save_path = os.environ.get("QBITTORRENT_SAVE_PATH", "/downloads/stremio-proxy")
        self.qbittorrent_downloads_path = os.environ.get("QBITTORRENT_DOWNLOADS_PATH", "/downloads")
        self.cache_hardlink_base = os.environ.get("CACHE_HARDLINK_BASE") or None
        self.qbittorrent_sync_interval_seconds = int(os.environ.get("QBITTORRENT_SYNC_INTERVAL_SECONDS", "30"))
        self.qbittorrent_stall_seconds = int(os.environ.get("QBITTORRENT_STALL_SECONDS", "600"))
        self.qbittorrent_metadata_timeout_seconds = int(os.environ.get("QBITTORRENT_METADATA_TIMEOUT_SECONDS", "300"))
        self.qbittorrent_metadata_wait_seconds = int(os.environ.get("QBITTORRENT_METADATA_WAIT_SECONDS", "5"))
        self.qbittorrent_orphan_grace_seconds = int(os.environ.get("QBITTORRENT_ORPHAN_GRACE_SECONDS", "600"))
        self.torrent_race_candidates = int(os.environ.get("TORRENT_RACE_CANDIDATES", "2"))
        if not self.app_secret or not self.app_secret.strip():
            raise ValueError("APP_SECRET environment variable is required")

    def _init_logging(self) -> None:
        logging.basicConfig(level=getattr(logging, self.log_level.upper(), logging.INFO))

    # Task modules loaded by the worker. Explicit on purpose: the task names in
    # task_names.py are not module paths.
    CELERY_TASK_MODULES = (
        "stremio_http_proxy.task.download_media_task",
        "stremio_http_proxy.task.optimize_media_task",
        "stremio_http_proxy.task.fetch_media_task",
        "stremio_http_proxy.task.fetch_next_episode_task",
        "stremio_http_proxy.task.enrich_media_metadata_task",
        "stremio_http_proxy.task.cleanup_cache_task",
        "stremio_http_proxy.task.qbittorrent_sync_task",
    )

    def _init_celery(self) -> None:
        self.celery_config = CeleryConfig(
            app_name=self.app_name,
            broker_url=self.celery_broker_url,
            result_backend=self.celery_result_backend,
            timezone=self.timezone,
            task_time_limit=self.celery_task_time_limit,
            task_soft_time_limit=self.celery_task_soft_time_limit,
            visibility_timeout=self.celery_visibility_timeout,
            broker_connection_timeout=self.celery_connection_timeout,
            socket_connect_timeout=self.celery_connection_timeout,
            socket_timeout=self.celery_socket_timeout,
            redis_socket_connect_timeout=self.celery_connection_timeout,
            redis_socket_timeout=self.celery_socket_timeout,
        )
        cfg = self.celery_config
        self.celery_app = Celery(
            cfg.app_name,
            broker=cfg.broker_url,
            backend=cfg.result_backend,
            include=list(self.CELERY_TASK_MODULES),
        )
        self.celery_app.conf.update(
            task_default_queue="default",
            task_serializer="json",
            accept_content=["json"],
            result_serializer="json",
            timezone=cfg.timezone,
            enable_utc=True,
            task_acks_late=True,
            worker_prefetch_multiplier=1,
            task_time_limit=cfg.task_time_limit,
            task_soft_time_limit=cfg.task_soft_time_limit,
            task_publish_retry=False,
            broker_connection_timeout=cfg.broker_connection_timeout,
            broker_connection_retry=False,
            # retries on startup are governed by the dedicated flag; the worker
            # and beat roots re-enable connection retry for the daemon
            broker_connection_retry_on_startup=False,
            broker_connection_max_retries=0,
            broker_transport_options={
                "visibility_timeout": cfg.visibility_timeout,
                "socket_connect_timeout": cfg.socket_connect_timeout,
                "socket_timeout": cfg.socket_timeout,
            },
            redis_socket_connect_timeout=cfg.redis_socket_connect_timeout,
            redis_socket_timeout=cfg.redis_socket_timeout,
            task_routes={name: {"queue": queue} for name, queue in TASK_QUEUE.items()},
        )
        self.celery_app.set_default()
        self._connect_celery_logging()
        self.job_queue_manager = JobQueueManager(self.celery_app)

    def _connect_celery_logging(self) -> None:
        log_dir = self.log_dir

        def setup_celery_file_logging(logger=None, **kwargs):
            if logger is None:
                return
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.abspath(os.path.join(log_dir, "celery.log"))
            has_file = any(
                isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == log_path
                for h in logger.handlers
            )
            if not has_file:
                fh = logging.FileHandler(log_path, mode="a")
                fh.setFormatter(
                    logging.Formatter(
                        fmt="%(asctime)s %(name)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S",
                    )
                )
                logger.addHandler(fh)

        for signal in (after_setup_logger, after_setup_task_logger):
            signal.connect(
                setup_celery_file_logging,
                weak=False,
                dispatch_uid=f"stremio_celery_file_logging:{log_dir}",
            )

    def _init_bindings(self) -> None:
        celery_app = self.celery_app
        job_queue_manager = self.job_queue_manager
        logger_factory = LoggerFactory(self.log_dir, self.log_level)
        redis_cache_manager = RedisCacheManager(
            redis_url=self.redis_url,
            logger_factory=logger_factory,
            enabled=self.upstream_cache_enabled,
            default_ttl_seconds=self.upstream_cache_ttl_seconds,
        )
        if self.upstream_cache_enabled:
            upstream_client = UpstreamCachedClient(
                base_url=self.upstream_base_url,
                timeout_seconds=self.request_timeout_seconds,
                cache_manager=redis_cache_manager,
                cache_ttl_seconds=self.upstream_cache_ttl_seconds,
            )
        else:
            upstream_client = UpstreamClient(self.upstream_base_url, self.request_timeout_seconds)
        torrserver_client = TorrServerClient(
            self.torrserver_base_url,
            self.request_timeout_seconds,
            self.torrserver_basic_auth_user,
            self.torrserver_basic_auth_password,
            internal_base_url=self.torrserver_internal_url,
        )
        file_resolver_service = FileResolverService(torrserver_client, logger_factory, redis_cache_manager)
        db_manager = DbManager(sqlite_path=self.sqlite_path, db_url=self.database_url)
        cache_manager = CacheManager(
            self.local_cache_dir,
            db_manager,
            self.local_cache_max_age_days,
            self.local_cache_max_size_gb,
            logger_factory,
            failed_cooldown_seconds=self.failed_cache_cooldown_seconds,
            optimizing_lease_seconds=self.celery_task_time_limit + 300,
        )
        basic_auth_service = BasicAuthService(
            self.dashboard_basic_auth_user,
            self.dashboard_basic_auth_password,
        )
        cache_token_service = CacheTokenService(self.app_secret, self.cache_token_ttl_seconds)
        cache_service = CacheService(
            cache_manager,
            self.public_base_url,
            cache_token_service,
            self.cache_enabled,
            cache_base_url=self.cache_base_url,
        )
        torrent_health_service = TorrentHealthService(torrserver_client)
        tmdb_client = TMDBClient(self.tmdb_api_key)
        stream_rewrite_service = StreamRewriteService(
            self.public_base_url,
            cache_manager,
            self.cache_enabled,
            torrent_health_service,
            self.torrserver_health_check_enabled,
            self.torrserver_health_check_timeout_seconds,
            optimize_media_target=self.optimize_media_target,
        )
        media_repository = MediaRepository(db_manager)
        media_item_repository = MediaItemRepository(db_manager)
        media_metadata_service = MediaMetadataService(
            media_repository=media_repository,
            media_item_repository=media_item_repository,
            tmdb_client=tmdb_client,
            logger_factory=logger_factory,
            job_queue=self.job_queue_manager,
        )
        media_asset_manager = MediaAssetManager(self.media_dir, logger_factory)
        content_browser_service = ContentBrowserService(
            upstream_client,
            tmdb_client,
            stream_rewrite_service,
            media_repository=media_repository,
            media_item_repository=media_item_repository,
            media_asset_manager=media_asset_manager,
        )
        download_queue_service = DownloadQueueService(
            cache_manager,
            self.download_max_attempts,
            self.cache_enabled,
            media_metadata_service=media_metadata_service,
            job_queue=self.job_queue_manager,
        )
        next_episode_prefetch_service = NextEpisodePrefetchService(
            upstream_client=upstream_client,
            stream_rewrite_service=stream_rewrite_service,
            download_queue_service=download_queue_service,
            cache_manager=cache_manager,
            enabled=self.next_episode_prefetch_enabled,
            target_completed_per_episode=self.prefetch_target_completed_per_episode,
            delay_seconds=self.prefetch_delay_seconds,
            file_resolver_service=file_resolver_service,
            redis_cache_manager=redis_cache_manager,
            race_candidates=self.torrent_race_candidates,
            job_queue=self.job_queue_manager,
        )
        qbittorrent_client = QbittorrentClient(
            self.qbittorrent_url,
            self.qbittorrent_username,
            self.qbittorrent_password,
            timeout_seconds=self.qbittorrent_timeout_seconds,
        )
        torrent_download_service = TorrentDownloadService(
            qbittorrent_client,
            cache_manager,
            logger_factory,
            torrserver_client=torrserver_client,
            redis_cache_manager=redis_cache_manager,
            category=self.qbittorrent_category,
            save_path=self.qbittorrent_save_path,
            downloads_path=self.qbittorrent_downloads_path,
            hardlink_base=self.cache_hardlink_base,
            timings=TorrentTimings(
                stall_seconds=self.qbittorrent_stall_seconds,
                metadata_timeout_seconds=self.qbittorrent_metadata_timeout_seconds,
                metadata_wait_seconds=self.qbittorrent_metadata_wait_seconds,
                orphan_grace_seconds=self.qbittorrent_orphan_grace_seconds,
                race_target=self.prefetch_target_completed_per_episode,
            ),
            next_episode_prefetch_service=next_episode_prefetch_service,
            job_queue=self.job_queue_manager,
        )

        task_registry = TaskRegistry()
        fetch_next_episode_task = FetchNextEpisodeTask(next_episode_prefetch_service)
        fetch_media_task = FetchMediaTask(next_episode_prefetch_service)
        optimize_media_task = OptimizeMediaTask(
            cache_manager,
            logger_factory,
            optimize_media_enabled=self.optimize_media_enabled,
            optimize_media_target=self.optimize_media_target,
            gpu_enabled=self.optimize_media_gpu_enabled,
            vaapi_device=self.optimize_media_vaapi_device,
            preset=self.optimize_media_preset,
            redis_cache_manager=redis_cache_manager,
        )
        enrich_media_metadata_task = EnrichMediaMetadataTask(media_metadata_service)
        download_media_task = DownloadMediaTask(
            torrserver_client,
            cache_manager,
            logger_factory,
            connect_timeout_seconds=self.download_connect_timeout_seconds,
            min_progress_bytes=self.download_min_progress_bytes,
            min_progress_window_seconds=self.download_min_progress_window_seconds,
            max_total_seconds=self.download_max_total_seconds,
            progress_log_interval_seconds=self.download_progress_log_interval_seconds,
            next_episode_prefetch_service=next_episode_prefetch_service,
            redis_cache_manager=redis_cache_manager,
            torrent_download_service=torrent_download_service,
        )
        cleanup_cache_task = CleanupCacheTask(cache_manager)
        qbittorrent_sync_task = QbittorrentSyncTask(
            torrent_download_service,
            redis_cache_manager=redis_cache_manager,
            interval_seconds=self.qbittorrent_sync_interval_seconds,
        )

        task_registry.register(fetch_next_episode_task)
        task_registry.register(fetch_media_task)
        task_registry.register(optimize_media_task)
        task_registry.register(enrich_media_metadata_task)
        task_registry.register(download_media_task)
        task_registry.register(cleanup_cache_task)
        task_registry.register(qbittorrent_sync_task)
        jinja_manager = JinjaManager(self.template_dir)
        dashboard_service = DashboardService(cache_manager, self.public_base_url, media_repository=media_repository, media_item_repository=media_item_repository)
        playback_history_repository = PlaybackHistoryRepository(db_manager)
        playback_controller = PlaybackController(
            torrserver_client,
            file_resolver_service,
            cache_service,
            download_queue_service,
            next_episode_prefetch_service,
            logger_factory,
            playback_history_repository=playback_history_repository,
            media_metadata_service=media_metadata_service,
        )
        hub_service = HubService(
            playback_history_repository=playback_history_repository,
            media_item_repository=media_item_repository,
            cache_manager=cache_manager,
            next_episode_prefetch_service=next_episode_prefetch_service,
            media_repository=media_repository,
            media_metadata_service=media_metadata_service,
            job_queue=self.job_queue_manager,
        )
        hub_controller = HubController(hub_service, basic_auth_service)
        serve_command = ServeCommand(self.api_host, self.api_port)

        self._bind_local_instances(locals())

    # (type key, local variable name) bound to the injector after construction
    BINDINGS = (
        (LoggerFactory, "logger_factory"),
        (RedisCacheManager, "redis_cache_manager"),
        (TorrServerClient, "torrserver_client"),
        (FileResolverService, "file_resolver_service"),
        (UpstreamClient, "upstream_client"),
        (StreamRewriteService, "stream_rewrite_service"),
        (DbManager, "db_manager"),
        (CacheManager, "cache_manager"),
        (BasicAuthService, "basic_auth_service"),
        (CacheTokenService, "cache_token_service"),
        (CacheService, "cache_service"),
        (DownloadQueueService, "download_queue_service"),
        (DashboardService, "dashboard_service"),
        (TaskRegistry, "task_registry"),
        (NextEpisodePrefetchService, "next_episode_prefetch_service"),
        (PlaybackHistoryRepository, "playback_history_repository"),
        (MediaRepository, "media_repository"),
        (MediaItemRepository, "media_item_repository"),
        (MediaMetadataService, "media_metadata_service"),
        (PlaybackController, "playback_controller"),
        (HubService, "hub_service"),
        (HubController, "hub_controller"),
        (MediaAssetManager, "media_asset_manager"),
        (TMDBClient, "tmdb_client"),
        (ContentBrowserService, "content_browser_service"),
        (DownloadMediaTask, "download_media_task"),
        (CleanupCacheTask, "cleanup_cache_task"),
        (QbittorrentSyncTask, "qbittorrent_sync_task"),
        (TorrentDownloadService, "torrent_download_service"),
        (QbittorrentClient, "qbittorrent_client"),
        (OptimizeMediaTask, "optimize_media_task"),
        (FetchMediaTask, "fetch_media_task"),
        (FetchNextEpisodeTask, "fetch_next_episode_task"),
        (EnrichMediaMetadataTask, "enrich_media_metadata_task"),
        (JinjaManager, "jinja_manager"),
        (ServeCommand, "serve_command"),
        (Celery, "celery_app"),
        (JobQueueManager, "job_queue_manager"),
    )

    def _bind_local_instances(self, scope: dict[str, object]) -> None:
        for key, name in self.BINDINGS:
            self.injector.binder.bind(key, to=scope[name])
