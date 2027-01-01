"""Shared test fake for JobQueueManager: records the intents, can simulate a down broker."""
from __future__ import annotations

from typing import Any

from stremio_http_proxy.manager.job_queue_manager import JobQueueError


class FakeJobQueue:
    def __init__(self, failing: bool = False):
        self.failing = failing
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.optimized: list[str] = []
        self.inspect_result: dict[str, dict[str, list[dict[str, Any]]]] = {
            "active": {},
            "reserved": {},
            "scheduled": {},
        }
        self.inspect_error: Exception | None = None

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        if self.failing:
            raise JobQueueError(f"down: {name}")
        self.calls.append((name, args, kwargs))

    def enqueue_download(self, cache_key: str) -> None:
        self._record("download", cache_key)

    def enqueue_fetch_media(
        self, content_type: str, content_id: str, category: str | None = None
    ) -> str:
        self._record("fetch_media", content_type, content_id, category)
        return f"job-{len(self.calls)}"

    def enqueue_fetch_next_episode(
        self,
        content_type: str,
        content_id: str,
        category: str | None = None,
        countdown: int | None = None,
    ) -> None:
        self._record("fetch_next_episode", content_type, content_id, category, countdown)

    def enqueue_enrich_media_metadata(
        self,
        media_id: int | None,
        imdb_id: str | None,
        media_type: str,
        season: int | None = None,
    ) -> None:
        self._record("enrich_media_metadata", media_id, imdb_id, media_type, season)

    def enqueue_optimize(self, cache_key: str) -> bool:
        self._record("optimize", cache_key)
        self.optimized.append(cache_key)
        return True

    def inspect_tasks(self, timeout: float = 0.5):
        if self.inspect_error is not None:
            raise self.inspect_error
        return self.inspect_result
