import asyncio

from injector import inject

from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.helper.file_match_helper import rank_torrent_files, select_torrent_file
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.model.file_target import FileTarget
from stremio_http_proxy.model.resolved_file import ResolvedFile


class FileResolverService:
    MAX_ATTEMPTS = 5
    REQUEST_TIMEOUT_SECONDS = 1.5
    POLL_INTERVAL_SECONDS = 0.4

    @inject
    def __init__(self, torrserver_client: TorrServerClient, logger_factory: LoggerFactory):
        self.torrserver_client = torrserver_client
        self.logger = logger_factory.get_logger("stremio_http_proxy.file_resolver", "file_resolver.log")

    async def resolve(self, link: str, target: FileTarget) -> ResolvedFile | None:
        file_stats = await self._load_file_stats(link)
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
        return resolved

    async def _load_file_stats(self, link: str) -> list[dict]:
        for _ in range(self.MAX_ATTEMPTS):
            result = await self.torrserver_client.add_and_get_status(link, timeout=self.REQUEST_TIMEOUT_SECONDS)
            if result and result.get("file_stats"):
                return result["file_stats"]
            await asyncio.sleep(self.POLL_INTERVAL_SECONDS)
        return []
