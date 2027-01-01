import asyncio

from fastapi import APIRouter
from fastapi.responses import RedirectResponse
from injector import inject

from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.helper.file_match_helper import build_file_target
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.service.cache_service import CacheService
from stremio_http_proxy.service.download_queue_service import DownloadQueueService
from stremio_http_proxy.service.file_resolver_service import FileResolverService
from stremio_http_proxy.service.next_episode_prefetch_service import NextEpisodePrefetchService


class PlaybackController:
    @inject
    def __init__(
        self,
        torrserver_client: TorrServerClient,
        file_resolver_service: FileResolverService,
        cache_service: CacheService,
        download_queue_service: DownloadQueueService,
        next_episode_prefetch_service: NextEpisodePrefetchService,
        logger_factory: LoggerFactory,
    ):
        self.logger = logger_factory.get_logger("stremio_http_proxy.api", "api.log")
        self.torrserver_client = torrserver_client
        self.file_resolver_service = file_resolver_service
        self.cache_service = cache_service
        self.download_queue_service = download_queue_service
        self.next_episode_prefetch_service = next_episode_prefetch_service
        self._in_flight_requests: set[tuple[str, int | None]] = set()
        self.router = APIRouter(tags=["Playback"])
        self.router.add_api_route("/play", self.play, methods=["GET", "HEAD"])



    async def play(
        self,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
        index: int | None = None,
        content_type: str | None = None,
        content_id: str | None = None,
        filename: str | None = None,
        video_size: int | None = None,
    ) -> RedirectResponse:
        is_http = link.startswith(("http://", "https://"))

        # Cheap local-cache check first: a ready entry for this content can be
        # served without waiting for TorrServer metadata.
        if is_http or content_id:
            fast_route = self._get_cached_route(link, index if is_http else None, content_id=content_id)
            if fast_route is not None:
                self._log_playback(link, index, content_id)
                self._schedule_prefetch(content_type, content_id, category)
                return RedirectResponse(url=fast_route, status_code=307)

        resolved = None
        if not is_http:
            target = build_file_target(
                index=index,
                filename=filename,
                video_size=video_size,
                content_id=content_id,
                content_type=content_type,
            )
            resolved = await self.file_resolver_service.resolve(link, target)

        effective_index = resolved.file_id if resolved is not None else index
        self._log_playback(link, effective_index, content_id)

        # Without a confident resolution the legacy index may point at another
        # episode, so only trust content-based cache lookups in that case.
        cache_index = effective_index
        if resolved is None and not is_http and content_id:
            cache_index = None
        cached_route = self._get_cached_route(link, cache_index, content_id=content_id)
        if cached_route is not None:
            self._schedule_prefetch(content_type, content_id, category)
            return RedirectResponse(url=cached_route, status_code=307)

        # Non-torrent direct HTTP / HLS streams
        if is_http:
            self._schedule_prefetch(content_type, content_id, category)
            self._schedule_downloads(
                link, title, poster, category, index, content_type, content_id,
                filename=filename, video_size=video_size,
            )
            return RedirectResponse(url=link, status_code=307)

        play_index = resolved.file_id if resolved is not None else (index if index is not None and index > 0 else 1)

        self._schedule_prefetch(content_type, content_id, category)
        self._schedule_initialization(link, title, poster, category, play_index)
        if resolved is not None:
            self._schedule_downloads(
                link, title, poster, category, resolved.file_id, content_type, content_id,
                filename=filename, video_size=video_size,
            )

        return RedirectResponse(
            url=self.torrserver_client.build_play_url(link, title, poster, category, play_index),
            status_code=307,
        )

    def _log_playback(
        self,
        link: str,
        index: int | None,
        content_id: str | None,
    ) -> None:
        self.logger.info("Playback link=%s content_id=%s index=%s", link, content_id, index)

    def _schedule_prefetch(
        self,
        content_type: str | None,
        content_id: str | None,
        category: str | None,
    ) -> None:
        if not content_type or not content_id:
            return
        self.next_episode_prefetch_service.schedule_prefetch(content_type, content_id, category)

    def _get_cached_route(self, link: str, index: int | None = None, content_id: str | None = None) -> str | None:
        return self.cache_service.get_cached_route(link, index, content_id=content_id)

    def _schedule_downloads(
        self,
        link: str,
        title: str | None,
        poster: str | None,
        category: str | None,
        index: int | None,
        content_type: str | None,
        content_id: str | None,
        filename: str | None = None,
        video_size: int | None = None,
    ) -> None:
        asyncio.create_task(
            self._enqueue_downloads_in_background(
                link,
                title,
                poster,
                category,
                index,
                content_type,
                content_id,
                filename=filename,
                video_size=video_size,
            )
        )

    def _schedule_initialization(
        self,
        link: str,
        title: str | None,
        poster: str | None,
        category: str | None,
        index: int | None,
    ) -> None:
        request_key = (link, index)
        if request_key in self._in_flight_requests:
            return

        self._in_flight_requests.add(request_key)
        task = asyncio.create_task(self._initialize_in_background(link, title, poster, category, index))
        task.add_done_callback(lambda _: self._in_flight_requests.discard(request_key))

    async def _initialize_in_background(
        self,
        link: str,
        title: str | None,
        poster: str | None,
        category: str | None,
        index: int | None,
    ) -> None:
        try:
            status = await self.torrserver_client.get_torrent_status(link)
            if not (status and status.get("file_stats")):
                await self.torrserver_client.add_torrent(link, title, poster, category)
            await self.torrserver_client.preload(link, title, poster, category, index)
        except Exception:
            self.logger.exception("Unable to initialize TorrServer playback")

    async def _enqueue_downloads_in_background(
        self,
        link: str,
        title: str | None,
        poster: str | None,
        category: str | None,
        index: int | None,
        content_type: str | None,
        content_id: str | None,
        filename: str | None = None,
        video_size: int | None = None,
    ) -> None:
        try:
            await self.download_queue_service.enqueue_download(
                link,
                title,
                poster,
                category,
                index,
                priority=100,
                trigger="playback",
                content_type=content_type,
                content_id=content_id,
                filename=filename,
                video_size=video_size,
            )
        except Exception:
            self.logger.exception("Unable to enqueue cache download work")
