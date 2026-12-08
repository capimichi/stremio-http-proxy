import asyncio

from injector import inject

from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.helper.file_match_helper import rank_torrent_files, select_torrent_file
from stremio_http_proxy.helper.hash_helper import extract_infohash, hash_url
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.model.file_target import FileTarget
from stremio_http_proxy.model.resolved_file import ResolvedFile


class FileResolverService:
    MAX_ATTEMPTS = 5
    REQUEST_TIMEOUT_SECONDS = 1.5
    POLL_INTERVAL_SECONDS = 0.4

    ADD_LOCK_KEY_PREFIX = "torrserver:add"
    ADD_LOCK_TTL_SECONDS = 30
    WAIT_ATTEMPTS = 10
    WAIT_INTERVAL_SECONDS = 0.5

    RESOLUTION_CACHE_KEY_PREFIX = "torrserver:resolution"
    RESOLUTION_CACHE_TTL_SECONDS = 180

    @inject
    def __init__(
        self,
        torrserver_client: TorrServerClient,
        logger_factory: LoggerFactory,
        redis_cache_manager: RedisCacheManager | None = None,
    ):
        self.torrserver_client = torrserver_client
        self.logger = logger_factory.get_logger("stremio_http_proxy.file_resolver", "file_resolver.log")
        self.redis_cache_manager = redis_cache_manager

    async def resolve(self, link: str, target: FileTarget) -> ResolvedFile | None:
        infohash = extract_infohash(link)

        cached = await self._get_cached_resolution(infohash, target)
        if cached is not None:
            self.logger.debug("Using cached resolution for %s (content_id=%s)", link, target.content_id)
            return cached

        file_stats = await self._load_file_stats(link, infohash)
        if not file_stats:
            self.logger.warning("No file metadata available for %s; refusing to resolve file", link)
            return None

        scored_files = rank_torrent_files(file_stats, target)
        resolved = select_torrent_file(scored_files)
        if resolved is None:
            self.logger.warning(
                "Unable to resolve file for %s (content_id=%s, filename=%s, index=%s); top scores: %s",
                link,
                target.content_id,
                target.filename,
                target.file_index,
                [(file.file_id, file.path, file.score) for file in scored_files[:3]],
            )
            return None

        self.logger.info(
            "Resolved file for %s to id=%s (%s) strategy=%s score=%s",
            link,
            resolved.file_id,
            resolved.path,
            resolved.strategy,
            resolved.score,
        )
        await self._cache_resolution(infohash, target, resolved)
        return resolved

    async def _load_file_stats(self, link: str, infohash: str | None) -> list[dict]:
        # Read-only first: most playback bursts hit torrents TorrServer already
        # knows, and status reads must not create/touch torrents.
        status = await self.torrserver_client.get_torrent_status(link, timeout=self.REQUEST_TIMEOUT_SECONDS)
        if status and status.get("file_stats"):
            return status["file_stats"]

        if infohash is None or self.redis_cache_manager is None:
            return await self._add_and_poll(link)

        # Only one caller may add an unknown torrent. The others wait with
        # read-only status polls, so they never send redundant adds.
        lock_key = f"{self.ADD_LOCK_KEY_PREFIX}:{infohash}"
        if await self.redis_cache_manager.set_if_absent(lock_key, "1", self.ADD_LOCK_TTL_SECONDS):
            try:
                return await self._add_and_poll(link)
            finally:
                await self.redis_cache_manager.delete(lock_key)

        for _ in range(self.WAIT_ATTEMPTS):
            await asyncio.sleep(self.WAIT_INTERVAL_SECONDS)
            status = await self.torrserver_client.get_torrent_status(link, timeout=self.REQUEST_TIMEOUT_SECONDS)
            if status and status.get("file_stats"):
                return status["file_stats"]
        return []

    async def _add_and_poll(self, link: str) -> list[dict]:
        for _ in range(self.MAX_ATTEMPTS):
            result = await self.torrserver_client.add_and_get_status(link, timeout=self.REQUEST_TIMEOUT_SECONDS)
            if result and result.get("file_stats"):
                return result["file_stats"]
            await asyncio.sleep(self.POLL_INTERVAL_SECONDS)
        return []

    def _build_resolution_cache_key(self, infohash: str | None, target: FileTarget) -> str | None:
        if not infohash:
            return None
        signature = ":".join(
            [
                infohash,
                target.content_type or "",
                target.content_id or "",
                "" if target.file_index is None else str(target.file_index),
                target.filename or "",
                "" if target.video_size is None else str(target.video_size),
            ]
        )
        return f"{self.RESOLUTION_CACHE_KEY_PREFIX}:{hash_url(signature)}"

    async def _get_cached_resolution(self, infohash: str | None, target: FileTarget) -> ResolvedFile | None:
        if self.redis_cache_manager is None:
            return None
        key = self._build_resolution_cache_key(infohash, target)
        if key is None:
            return None
        cached = await self.redis_cache_manager.get(key)
        if not isinstance(cached, dict):
            return None
        try:
            return ResolvedFile(**cached)
        except Exception:
            return None

    async def _cache_resolution(self, infohash: str | None, target: FileTarget, resolved: ResolvedFile) -> None:
        if self.redis_cache_manager is None:
            return
        key = self._build_resolution_cache_key(infohash, target)
        if key is None:
            return
        await self.redis_cache_manager.set(
            key,
            resolved.model_dump(mode="json"),
            ttl_seconds=self.RESOLUTION_CACHE_TTL_SECONDS,
        )
