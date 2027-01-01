"""Contract between queue producer and worker side.

Pure constants, outside the ``task`` package on purpose: the queue manager
(producer side) and the container import this module without importing any
task module or the queue framework. Task wrappers and ``TASK_QUEUE`` must
agree; a contract test checks that every name here is registered in the
Celery app.
"""

DOWNLOAD_MEDIA_TASK = "stremio_http_proxy.task.download_media_task"
OPTIMIZE_MEDIA_TASK = "stremio_http_proxy.task.optimize_media_task"
FETCH_MEDIA_TASK = "stremio_http_proxy.task.fetch_media_task"
FETCH_NEXT_EPISODE_TASK = "stremio_http_proxy.task.fetch_next_episode_task"
ENRICH_MEDIA_METADATA_TASK = "stremio_http_proxy.task.enrich_media_metadata_task"
CLEANUP_CACHE_TASK = "stremio_http_proxy.task.cleanup_cache_task"
QBITTORRENT_SYNC_TASK = "stremio_http_proxy.task.qbittorrent_sync_task"

DEFAULT_QUEUE = "default"
DOWNLOADS_QUEUE = "downloads"
TRANSCODE_QUEUE = "transcode"

# Queue names the worker consumes by default (WorkerCommand DEFAULT_QUEUES).
ALL_QUEUES = (DEFAULT_QUEUE, DOWNLOADS_QUEUE, TRANSCODE_QUEUE)

TASK_QUEUE: dict[str, str] = {
    DOWNLOAD_MEDIA_TASK: DOWNLOADS_QUEUE,
    OPTIMIZE_MEDIA_TASK: TRANSCODE_QUEUE,
    FETCH_MEDIA_TASK: DEFAULT_QUEUE,
    FETCH_NEXT_EPISODE_TASK: DEFAULT_QUEUE,
    ENRICH_MEDIA_METADATA_TASK: DEFAULT_QUEUE,
    CLEANUP_CACHE_TASK: DEFAULT_QUEUE,
    QBITTORRENT_SYNC_TASK: DEFAULT_QUEUE,
}
