import httpx
from injector import inject

from stremio_http_proxy.client.upstream_client import UpstreamClient
from stremio_http_proxy.helper.file_match_helper import build_file_target
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.service.download_queue_service import DownloadQueueService
from stremio_http_proxy.service.file_resolver_service import FileResolverService
from stremio_http_proxy.service.stream_rewrite_service import StreamRewriteService


class NextEpisodePrefetchService:
    PREFETCH_LOCK_KEY_PREFIX = "prefetch:lock"
    PREFETCH_LOCK_TTL_SECONDS = 180

    @inject
    def __init__(
        self,
        upstream_client: UpstreamClient,
        stream_rewrite_service: StreamRewriteService,
        download_queue_service: DownloadQueueService,
        cache_manager: CacheManager | None = None,
        enabled: bool = True,
        stream_limit: int = 3,
        target_completed_per_episode: int = 1,
        delay_seconds: int = 120,
        file_resolver_service: FileResolverService | None = None,
        redis_cache_manager: RedisCacheManager | None = None,
    ):
        self.upstream_client = upstream_client
        self.stream_rewrite_service = stream_rewrite_service
        self.download_queue_service = download_queue_service
        self.cache_manager = cache_manager
        self.enabled = enabled
        self.stream_limit = stream_limit
        self.target_completed_per_episode = target_completed_per_episode
        self.delay_seconds = delay_seconds
        self.file_resolver_service = file_resolver_service
        self.redis_cache_manager = redis_cache_manager

    def schedule_prefetch(
        self,
        content_type: str | None,
        content_id: str | None,
        category: str | None = None,
        delay_seconds: int | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        if content_type != "series" or not content_id:
            return False
        if not self._build_next_content_ids(content_id):
            return False
        if delay_seconds is None:
            delay_seconds = self.delay_seconds
        try:
            from stremio_http_proxy.task.fetch_next_episode_task import fetch_next_episode_task
            fetch_next_episode_task.apply_async(
                kwargs={
                    "content_type": content_type,
                    "content_id": content_id,
                    "category": category,
                },
                countdown=delay_seconds,
                queue="default",
            )
            return True
        except Exception:
            pass
        if self.cache_manager and hasattr(self.cache_manager, "schedule_prefetch_job"):
            return self.cache_manager.schedule_prefetch_job(
                content_type=content_type,
                content_id=content_id,
                category=category,
                delay_seconds=delay_seconds,
            )
        return False

    async def enqueue_next_episode(
        self,
        content_type: str | None,
        content_id: str | None,
        category: str | None,
    ) -> bool:
        if not self.enabled:
            return False
        next_candidates = self._build_next_content_ids(content_id)
        if not content_type or not next_candidates:
            return False

        for next_content_id in next_candidates:
            if self.cache_manager and hasattr(self.cache_manager, "count_active_or_ready_for_content"):
                active_or_ready = self.cache_manager.count_active_or_ready_for_content(next_content_id)
                if active_or_ready >= self.target_completed_per_episode:
                    return True

            try:
                stream_payload = await self.upstream_client.get_json(f"/stream/{content_type}/{next_content_id}.json")
            except httpx.HTTPStatusError:
                continue

            enqueued = await self.enqueue_candidate_for_content(
                content_type, next_content_id, category, stream_payload=stream_payload
            )
            # If candidate enqueued or episode has streams, we found the right episode — don't fallback to next season
            if enqueued or stream_payload.get("streams"):
                return True

        return False

    async def enqueue_candidate_for_content(
        self,
        content_type: str,
        content_id: str,
        category: str | None,
        stream_payload: dict | None = None,
    ) -> bool:
        if not self.enabled:
            return False

        # Identical prefetch tasks (one per /play burst) run concurrently. The
        # lock makes "check existing copies + enqueue one" atomic, so only the
        # first task for an episode downloads; the others skip immediately.
        lock_key = f"{self.PREFETCH_LOCK_KEY_PREFIX}:{content_id}"
        if not await self._acquire_lock(lock_key):
            return False
        try:
            return await self._enqueue_candidate_locked(content_type, content_id, category, stream_payload)
        finally:
            await self._release_lock(lock_key)

    async def _enqueue_candidate_locked(
        self,
        content_type: str,
        content_id: str,
        category: str | None,
        stream_payload: dict | None,
    ) -> bool:
        if self.cache_manager and hasattr(self.cache_manager, "count_active_or_ready_for_content"):
            active_or_ready = self.cache_manager.count_active_or_ready_for_content(content_id)
            if active_or_ready >= self.target_completed_per_episode:
                return False
        else:
            active_or_ready = 0

        needed = max(1, self.target_completed_per_episode - active_or_ready)

        if stream_payload is None:
            try:
                stream_payload = await self.upstream_client.get_json(f"/stream/{content_type}/{content_id}.json")
            except httpx.HTTPStatusError:
                return False

        candidates = self.stream_rewrite_service.extract_download_candidates(stream_payload)
        if not candidates:
            return False

        enqueued_count = 0
        for candidate in candidates:
            resolved_index = candidate.get("index")
            link = candidate["link"]
            if self.file_resolver_service is not None and not link.startswith(("http://", "https://")):
                target = build_file_target(
                    index=candidate.get("index"),
                    filename=candidate.get("filename"),
                    video_size=candidate.get("video_size"),
                    content_id=content_id,
                    content_type=content_type,
                )
                resolved = await self.file_resolver_service.resolve(link, target)
                if resolved is None:
                    continue
                resolved_index = resolved.file_id

            if self.cache_manager and hasattr(self.cache_manager, "build_cache_key") and hasattr(self.cache_manager, "is_candidate_attempted"):
                cache_key = self.cache_manager.build_cache_key(link, resolved_index)
                if cache_key and self.cache_manager.is_candidate_attempted(cache_key):
                    continue

            await self.download_queue_service.enqueue_download(
                link=link,
                title=candidate.get("title"),
                poster=candidate.get("poster"),
                category=category,
                index=resolved_index,
                priority=20,
                trigger="next_episode_prefetch",
                content_type=content_type,
                content_id=content_id,
            )
            enqueued_count += 1
            if enqueued_count >= needed:
                break

        return enqueued_count > 0

    async def on_download_failed(
        self,
        content_type: str | None,
        content_id: str | None,
        category: str | None,
    ) -> None:
        if not content_type or not content_id:
            return
        await self.enqueue_candidate_for_content(content_type, content_id, category)

    async def _acquire_lock(self, key: str) -> bool:
        if self.redis_cache_manager is None:
            return True
        return await self.redis_cache_manager.set_if_absent(key, "1", self.PREFETCH_LOCK_TTL_SECONDS)

    async def _release_lock(self, key: str) -> None:
        if self.redis_cache_manager is None:
            return
        await self.redis_cache_manager.delete(key)

    def _build_next_content_ids(self, content_id: str | None) -> list[str]:
        if not isinstance(content_id, str) or not content_id.strip():
            return []
        parts = content_id.split(":")
        if len(parts) < 3 or not parts[-1].isdigit() or not parts[-2].isdigit():
            return []
        base_id = ":".join(parts[:-2])
        season = int(parts[-2])
        episode = int(parts[-1])
        return [f"{base_id}:{season}:{episode + 1}", f"{base_id}:{season + 1}:1"]
