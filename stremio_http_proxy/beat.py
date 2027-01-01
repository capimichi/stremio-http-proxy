"""Celery beat entry point. The Celery app is configured by the composition root."""

import sys

from celery import Celery

from stremio_http_proxy.container.default_container import DefaultContainer
from stremio_http_proxy.task_names import (
    CLEANUP_CACHE_TASK,
    QBITTORRENT_SYNC_TASK,
)

container = DefaultContainer.getInstance()
celery_app: Celery = container.get(Celery)
celery_app.conf.broker_connection_retry = True
celery_app.conf.broker_connection_retry_on_startup = True

celery_app.conf.beat_schedule = {
    "cleanup_cache": {
        "task": CLEANUP_CACHE_TASK,
        "schedule": 1800.0,
    },
    "qbittorrent_sync": {
        "task": QBITTORRENT_SYNC_TASK,
        "schedule": float(container.qbittorrent_sync_interval_seconds),
    },
}

if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] != "beat":
        args = ["beat", *args]
    if not any(arg in args for arg in ("-l", "--loglevel")):
        args.extend(["--loglevel=info"])
    celery_app.start(argv=args)
