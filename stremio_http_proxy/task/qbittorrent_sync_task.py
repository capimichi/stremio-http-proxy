import asyncio
import logging
import uuid
from typing import Any

from celery import shared_task
from injector import inject

from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.service.torrent_download_service import TorrentDownloadService
from stremio_http_proxy.task.abstract_task import AbstractPeriodicTask
from stremio_http_proxy.task_names import QBITTORRENT_SYNC_TASK

logger = logging.getLogger(__name__)

SYNC_LOCK_KEY = "qbittorrent:sync:lock"


class QbittorrentSyncTask(AbstractPeriodicTask):
    task_name = QBITTORRENT_SYNC_TASK
    name = "qbittorrent_sync"

    @inject
    def __init__(
        self,
        torrent_download_service: TorrentDownloadService,
        redis_cache_manager: RedisCacheManager | None = None,
        interval_seconds: int = 30,
    ):
        self.torrent_download_service = torrent_download_service
        self.redis_cache_manager = redis_cache_manager
        self.interval_seconds = interval_seconds

    @classmethod
    def get_schedule(cls, container: Any) -> float:
        try:
            task: QbittorrentSyncTask = container.get(QbittorrentSyncTask)
            return float(task.interval_seconds)
        except Exception:
            return 30.0

    def run(self, *args: Any, **kwargs: Any) -> bool:
        service = self.torrent_download_service
        if not service.qbittorrent_client.configured:
            logger.debug("qBittorrent non configurato, sync saltato")
            return True
        try:
            return asyncio.run(self._run_locked())
        except Exception:
            logger.exception("qbittorrent_sync_task errore")
            return False

    async def _run_locked(self) -> bool:
        token = uuid.uuid4().hex
        ttl = max(int(self.interval_seconds) * 4, 600)
        redis = self.redis_cache_manager
        if redis is not None:
            acquired = await redis.acquire_lock(SYNC_LOCK_KEY, token, ttl)
            if not acquired:
                return True
        try:
            await self.torrent_download_service.sync()
            return True
        except Exception:
            logger.exception("qbittorrent sync fallito")
            return False
        finally:
            if redis is not None:
                await redis.release_lock(SYNC_LOCK_KEY, token)


@shared_task(name=QBITTORRENT_SYNC_TASK, bind=True, max_retries=0)
def qbittorrent_sync_task(self):
    from stremio_http_proxy.container.default_container import DefaultContainer

    container = DefaultContainer.getInstance()
    task: QbittorrentSyncTask = container.get(QbittorrentSyncTask)
    return task.run()
