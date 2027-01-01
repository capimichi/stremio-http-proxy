"""Infrastructure adapter to the background queue (Celery).

Services ask this manager to queue work by intent; the manager knows the task
name and the queue (from ``stremio_http_proxy.task_names``) and publishes by
name with ``send_task``. It never imports a task module and makes no domain
decision. Only broker/transport/timeout failures become ``JobQueueError``.
"""
from __future__ import annotations

from typing import Any

from celery import Celery
from celery.exceptions import TimeoutError as CeleryTimeoutError
from kombu.exceptions import OperationalError as KombuOperationalError

from stremio_http_proxy.task_names import (
    DOWNLOAD_MEDIA_TASK,
    ENRICH_MEDIA_METADATA_TASK,
    FETCH_MEDIA_TASK,
    FETCH_NEXT_EPISODE_TASK,
    OPTIMIZE_MEDIA_TASK,
    TASK_QUEUE,
)


class JobQueueError(Exception):
    """The queue broker is unavailable, slow or rejected the publish (transport only)."""


TRANSPORT_ERRORS = (KombuOperationalError, CeleryTimeoutError, TimeoutError, ConnectionError)


class JobQueueManager:
    def __init__(self, celery_app: Celery):
        self._app = celery_app

    def _enqueue(
        self,
        name: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        countdown: float | None = None,
    ) -> str | None:
        queue = TASK_QUEUE[name]
        try:
            # ignore_result: fire-and-forget jobs need no result backend entry and
            # the Redis backend would otherwise attach a result consumer
            # (extra connection + retry loop that hangs when Redis is down).
            result = self._app.send_task(
                name,
                args=args or [],
                kwargs=kwargs or {},
                queue=queue,
                countdown=countdown,
                retry=False,
                ignore_result=True,
            )
        except TRANSPORT_ERRORS as exc:
            raise JobQueueError(f"cannot publish {name} to queue {queue}: {exc}") from exc
        return getattr(result, "id", None)

    def enqueue_download(self, cache_key: str) -> None:
        self._enqueue(DOWNLOAD_MEDIA_TASK, args=[cache_key])

    def enqueue_fetch_media(
        self,
        content_type: str,
        content_id: str,
        category: str | None = None,
    ) -> str | None:
        return self._enqueue(
            FETCH_MEDIA_TASK,
            kwargs={"content_type": content_type, "content_id": content_id, "category": category},
        )

    def enqueue_fetch_next_episode(
        self,
        content_type: str,
        content_id: str,
        category: str | None = None,
        countdown: int | None = None,
    ) -> None:
        self._enqueue(
            FETCH_NEXT_EPISODE_TASK,
            kwargs={"content_type": content_type, "content_id": content_id, "category": category},
            countdown=countdown,
        )

    def enqueue_enrich_media_metadata(
        self,
        media_id: int | None,
        imdb_id: str | None,
        media_type: str,
        season: int | None = None,
    ) -> None:
        self._enqueue(
            ENRICH_MEDIA_METADATA_TASK,
            kwargs={
                "media_id": media_id,
                "imdb_id": imdb_id,
                "media_type": media_type,
                "season": season,
            },
        )

    def enqueue_optimize(self, cache_key: str) -> bool:
        self._enqueue(OPTIMIZE_MEDIA_TASK, args=[cache_key])
        return True

    def inspect_tasks(self, timeout: float = 0.5) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Snapshot of active/reserved/scheduled tasks across workers.

        Each call is a separate broadcast waiting up to ``timeout`` (worst case
        3 x timeout with no worker answering). A ``None`` reply means no worker
        responded and is normalized to ``{}``; the first transport error raises
        ``JobQueueError`` immediately.
        """
        try:
            inspector = self._app.control.inspect(timeout=timeout)
            if not inspector:
                return {"active": {}, "reserved": {}, "scheduled": {}}
            active = inspector.active() or {}
            reserved = inspector.reserved() or {}
            scheduled = inspector.scheduled() or {}
        except TRANSPORT_ERRORS as exc:
            raise JobQueueError(f"cannot inspect workers: {exc}") from exc
        return {"active": active, "reserved": reserved, "scheduled": scheduled}
