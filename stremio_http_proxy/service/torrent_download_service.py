import asyncio
import hashlib
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Awaitable, Callable

import httpx

from stremio_http_proxy.client.qbittorrent_client import QbittorrentClient, QbittorrentError
from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum
from stremio_http_proxy.helper.hash_helper import extract_infohash, normalize_infohash
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.model.cache_entry import CacheEntry
from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent

QB_REMOTE_DOWNLOADS = PurePosixPath("/downloads")
VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts",
    ".wmv", ".flv", ".mpg", ".mpeg", ".ogm", ".vob", ".3gp",
)
INFOHASH_LOCK_TTL_SECONDS = 300
METADATA_POLL_INTERVAL_SECONDS = 0.5
STOP_WAIT_SECONDS = 5.0
STOP_POLL_INTERVAL_SECONDS = 0.25
MAX_TORRENT_BYTES = 10 * 1024 * 1024
HEX_INFOHASH_RE = re.compile(r"[0-9a-f]{40}")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


class TorrentDownloadError(RuntimeError):
    pass


def group_tag(race_group: str, category: str = "stremio-proxy") -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._:-]+", "_", race_group)[:64]
    digest = hashlib.sha1(race_group.encode("utf-8")).hexdigest()[:8]
    return f"sp-g:{category}:{sanitized}-{digest}"


def _enqueue_optimize(cache_key: str) -> bool:
    try:
        from stremio_http_proxy.task.optimize_media_task import optimize_media_task

        optimize_media_task.apply_async(args=[cache_key], queue="transcode")
        return True
    except Exception:
        return False


def normalize_name(value: str | None) -> str:
    text = (value or "").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text.replace("\\", "/")


def is_video_file(file: QbittorrentFile) -> bool:
    return PurePosixPath(file.name.replace("\\", "/")).suffix.lower() in VIDEO_EXTENSIONS


def choose_file(
    files: list[QbittorrentFile],
    target_path: str | None,
    video_size: int | None,
) -> QbittorrentFile | None:
    if not files:
        return None
    videos = [f for f in files if is_video_file(f)]
    if not videos:
        # No obvious video extension: keep the full list so an explicit
        # filename (from behaviorHints) can still match.
        candidates = list(files)
        if not target_path:
            raise TorrentDownloadError("nessun file video nel torrent")
    else:
        candidates = videos

    if target_path:
        target_full = normalize_name(target_path)
        target_base = PurePosixPath(target_full).name
        for file in candidates:
            if normalize_name(file.name) == target_full:
                return file
        base_matches = [f for f in candidates if PurePosixPath(normalize_name(f.name)).name == target_base]
        if len(base_matches) == 1:
            return base_matches[0]
        if len(base_matches) > 1:
            candidates = base_matches
    elif len(candidates) == 1:
        return candidates[0]

    if video_size:
        tolerance = max(1, int(video_size * 0.01))
        size_matches = [f for f in candidates if abs(f.size - video_size) <= tolerance]
        if len(size_matches) == 1:
            return size_matches[0]

    if not target_path and len(candidates) == 1:
        return candidates[0]
    if len(candidates) == 1 and not target_path:
        return candidates[0]
    raise TorrentDownloadError("file target ambiguo")


class TorrentDownloadService:
    def __init__(
        self,
        qbittorrent_client: QbittorrentClient,
        cache_manager: CacheManager,
        logger_factory: LoggerFactory,
        torrserver_client: TorrServerClient | None = None,
        redis_cache_manager: RedisCacheManager | None = None,
        category: str = "stremio-proxy",
        save_path: str = "/downloads/stremio-proxy",
        downloads_path: str = "/downloads",
        hardlink_base: str | None = None,
        stall_seconds: int = 600,
        metadata_timeout_seconds: int = 300,
        metadata_wait_seconds: int = 5,
        orphan_grace_seconds: int = 600,
        race_target: int = 1,
        next_episode_prefetch_service=None,
    ):
        self.qbittorrent_client = qbittorrent_client
        self.cache_manager = cache_manager
        self.torrserver_client = torrserver_client
        self.redis_cache_manager = redis_cache_manager
        self.category = category
        self.save_path = save_path
        self.downloads_path = downloads_path
        self.hardlink_base = hardlink_base
        self.stall_seconds = stall_seconds
        self.metadata_timeout_seconds = metadata_timeout_seconds
        self.metadata_wait_seconds = metadata_wait_seconds
        self.orphan_grace_seconds = orphan_grace_seconds
        self.race_target = race_target
        self.next_episode_prefetch_service = next_episode_prefetch_service
        self.logger = logger_factory.get_logger("stremio_http_proxy.torrent_download", "torrent_download.log")

    @property
    def tag_owned(self) -> str:
        return f"{self.category}:owned"

    @property
    def tag_adopted(self) -> str:
        return f"{self.category}:adopted"

    @property
    def group_tag_prefix(self) -> str:
        return f"sp-g:{self.category}:"

    def group_tag(self, race_group: str) -> str:
        return group_tag(race_group, self.category)

    def group_tags_from(self, torrent: QbittorrentTorrent) -> list[str]:
        return [tag for tag in torrent.tags if tag.startswith(self.group_tag_prefix)]

    def _group_tags_for_entry(self, entry: CacheEntry) -> list[str]:
        if not entry.race_group:
            return []
        return [self.group_tag(entry.race_group)]

    @asynccontextmanager
    async def _infohash_lock(self, infohash: str, busy_ok: bool = False):
        if self.redis_cache_manager is None:
            yield True
            return
        key = f"qb:lock:{infohash}"
        token = uuid.uuid4().hex
        acquired = await self.redis_cache_manager.acquire_lock(key, token, INFOHASH_LOCK_TTL_SECONDS)
        if not acquired:
            if busy_ok:
                yield False
                return
            raise TorrentDownloadError("lock infohash occupato, ritentare")
        try:
            yield True
        finally:
            await self.redis_cache_manager.release_lock(key, token)

    async def _get_torrent(self, infohash: str) -> QbittorrentTorrent | None:
        existing = await self.qbittorrent_client.get_torrent(infohash)
        if existing is not None:
            return existing
        torrents = await self.qbittorrent_client.get_torrents()
        return next((t for t in torrents if t.match_key == infohash), None)

    async def _target_path(self, entry: CacheEntry) -> tuple[str | None, int | None]:
        filename = entry.source_filename
        video_size = entry.source_video_size
        if filename is None and self.torrserver_client is not None and entry.source_link:
            try:
                status = await self.torrserver_client.get_torrent_status(entry.source_link)
            except Exception:
                status = None
            file_stats = (status or {}).get("file_stats") or []
            for stat in file_stats:
                if stat.get("id") == entry.cache_index:
                    filename = stat.get("path") or filename
                    video_size = stat.get("length") or video_size
                    break
        if filename:
            # Drop the leading torrent folder (and TorrServer's "/" prefix) so
            # it matches qBittorrent's relative file names too.
            cleaned = filename.strip().replace("\\", "/").lstrip("/")
            if "/" in cleaned:
                cleaned = cleaned.rsplit("/", 1)[-1]
            filename = cleaned
        return filename, video_size

    async def submit(self, cache_key: str) -> bool:
        entry = self.cache_manager.get_entry(cache_key)
        if self.cache_manager.is_ready(cache_key):
            return False
        if entry.status not in (CacheEntryStatusEnum.QUEUED, CacheEntryStatusEnum.DOWNLOADING):
            return False
        infohash = normalize_infohash(extract_infohash(entry.source_link) or "")
        if not HEX_INFOHASH_RE.fullmatch(infohash):
            raise TorrentDownloadError("link torrent senza infohash v1 valido")
        if not self.qbittorrent_client.configured:
            raise QbittorrentError("QBITTORRENT_URL/USER non configurati")

        async with self._infohash_lock(infohash):
            entry = self.cache_manager.get_entry(cache_key)
            if entry.status not in (CacheEntryStatusEnum.QUEUED, CacheEntryStatusEnum.DOWNLOADING):
                return False
            existing = await self._get_torrent(infohash)
            if existing is None:
                return await self._submit_new(cache_key, entry, infohash)

            owner = (
                QbittorrentOwnershipEnum.OWNED
                if self.tag_owned in existing.tags
                else QbittorrentOwnershipEnum.ADOPTED
                if self.tag_adopted in existing.tags
                else None
            )
            if owner is not None:
                return await self._submit_present_ours(cache_key, entry, existing, owner)
            return await self._submit_foreign(cache_key, entry, existing)

    async def _submit_new(self, cache_key: str, entry: CacheEntry, infohash: str) -> bool:
        await self.qbittorrent_client.ensure_category(self.category, self.save_path)
        tags = [self.tag_owned] + self._group_tags_for_entry(entry)
        source_link = (entry.source_link or "").strip()
        magnet_link: str | None = None
        torrent_bytes: bytes | None = None

        if source_link.startswith("magnet:"):
            magnet_link = TorrServerClient.enrich_link(source_link)
        elif source_link.startswith(("http://", "https://")):
            fetched = await self._fetch_torrent_link(source_link)
            if fetched[0] == "magnet":
                magnet_link = fetched[1]
            else:
                torrent_bytes = fetched[1]
        else:
            candidate = extract_infohash(source_link)
            if candidate and HEX_INFOHASH_RE.fullmatch(normalize_infohash(candidate)):
                magnet_link = TorrServerClient.enrich_link(candidate)
            else:
                raise TorrentDownloadError("link torrent non supportato")

        if magnet_link is not None:
            await self.qbittorrent_client.add_torrent(
                link=magnet_link,
                category=self.category,
                tags=tags,
                save_path=self.save_path,
                stopped=True,
            )
            # Record ownership immediately so orphan cleanup protects the
            # torrent even if this submit dies before metadata arrives.
            if not self.cache_manager.try_set_qb_mapping(
                cache_key, None, None, QbittorrentOwnershipEnum.OWNED, False
            ):
                return False
            await self.qbittorrent_client.start(infohash)
            torrent = await self._wait_for_metadata(infohash)
            if torrent is None:
                return True
            await self._prepare(cache_key, infohash, entry, QbittorrentOwnershipEnum.OWNED, zero_others=True)
            return True

        await self.qbittorrent_client.add_torrent(
            torrent_bytes=torrent_bytes,
            category=self.category,
            tags=tags,
            save_path=self.save_path,
            stopped=True,
        )
        if not self.cache_manager.try_set_qb_mapping(
            cache_key, None, None, QbittorrentOwnershipEnum.OWNED, False
        ):
            return False
        await self._prepare(cache_key, infohash, entry, QbittorrentOwnershipEnum.OWNED, zero_others=True)
        return True

    async def _fetch_torrent_link(self, url: str, hops: int = 0) -> tuple[str, str | bytes]:
        if hops > 3:
            raise TorrentDownloadError("troppi redirect per il link .torrent")
        async with httpx.AsyncClient(follow_redirects=False, timeout=15) as client:
            response = await client.get(url)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location") or ""
            if location.startswith("magnet:"):
                return ("magnet", location)
            if not location:
                raise TorrentDownloadError("redirect senza location")
            next_url = str(response.url.join(location))
            return await self._fetch_torrent_link(next_url, hops + 1)
        if response.status_code >= 400:
            raise TorrentDownloadError(f"download .torrent fallito: {response.status_code}")
        content = response.content
        if len(content) > MAX_TORRENT_BYTES:
            raise TorrentDownloadError("file .torrent troppo grande")
        return ("bytes", content)

    async def _wait_for_metadata(self, infohash: str) -> QbittorrentTorrent | None:
        deadline = time.monotonic() + max(0, self.metadata_wait_seconds)
        while True:
            torrent = await self._get_torrent(infohash)
            if torrent is not None and torrent.has_metadata:
                return torrent
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(METADATA_POLL_INTERVAL_SECONDS)

    async def _submit_present_ours(
        self,
        cache_key: str,
        entry: CacheEntry,
        torrent: QbittorrentTorrent,
        owner: QbittorrentOwnershipEnum,
    ) -> bool:
        qhash = torrent.hash
        if entry.qb_file_index is None or entry.qb_owner is None:
            return await self._prepare(cache_key, qhash, entry, owner, zero_others=False)
        if owner == QbittorrentOwnershipEnum.OWNED and torrent.state.is_stopped():
            # Our own torrent that a previous submit stopped for preparation
            # and then crashed: safe to resume. ADOPTED is left untouched.
            await self.qbittorrent_client.start(qhash)
        return True

    async def _submit_foreign(
        self,
        cache_key: str,
        entry: CacheEntry,
        torrent: QbittorrentTorrent,
    ) -> bool:
        qhash = torrent.hash
        files = await self.qbittorrent_client.get_files(qhash)
        if not files:
            # Metadata not yet available: store the intent, tags come later.
            return self.cache_manager.try_set_qb_mapping(
                cache_key, None, None, QbittorrentOwnershipEnum.ADOPTED, False
            )
        target_path, video_size = await self._target_path(entry)
        chosen = choose_file(files, target_path, video_size)
        if chosen is None:
            raise TorrentDownloadError("nessun file selezionabile nel torrent")
        if chosen.size < self.cache_manager.get_min_cache_size():
            raise TorrentDownloadError(f"file troppo piccolo: {chosen.size}")
        raised = chosen.priority == 0
        if raised:
            await self.qbittorrent_client.set_file_priorities(qhash, [chosen.index], 1)
        ok = self.cache_manager.try_set_qb_mapping(
            cache_key, chosen.index, chosen.name, QbittorrentOwnershipEnum.ADOPTED, raised
        )
        if not ok:
            if raised:
                try:
                    await self.qbittorrent_client.set_file_priorities(qhash, [chosen.index], 0)
                except QbittorrentError:
                    self.logger.warning("Rollback priorità fallito per %s", qhash)
            return False
        tags = [self.tag_adopted] + self._group_tags_for_entry(entry)
        await self.qbittorrent_client.add_tags(qhash, tags)
        if raised and torrent.state.is_stopped():
            await self.qbittorrent_client.start(qhash)
        return True

    async def _prepare(
        self,
        cache_key: str,
        qhash: str,
        entry: CacheEntry,
        owner: QbittorrentOwnershipEnum,
        zero_others: bool,
    ) -> bool:
        files = await self.qbittorrent_client.get_files(qhash)
        if not files:
            return False
        target_path, video_size = await self._target_path(entry)
        chosen = choose_file(files, target_path, video_size)
        if chosen is None:
            raise TorrentDownloadError("nessun file selezionabile nel torrent")
        if chosen.size < self.cache_manager.get_min_cache_size():
            raise TorrentDownloadError(f"file troppo piccolo: {chosen.size}")

        t = await self.qbittorrent_client.get_torrent(qhash)
        state = t.state if t is not None else QbittorrentStateEnum.STOPPED
        if (
            owner == QbittorrentOwnershipEnum.OWNED
            and zero_others
            and not state.is_stopped()
            and (state.is_downloading_activity() or state.is_healthy_waiting() or state == QbittorrentStateEnum.META)
        ):
            await self.qbittorrent_client.stop(qhash)
            if not await self._wait_until_stopped(qhash):
                # Never touch file priorities while qBittorrent is running:
                # the next sync pass retries.
                return False

        if owner == QbittorrentOwnershipEnum.OWNED and zero_others:
            others = [f.index for f in files if f.index != chosen.index]
            await self.qbittorrent_client.set_file_priorities(qhash, others, 0)

        raised = owner == QbittorrentOwnershipEnum.ADOPTED and chosen.priority == 0
        await self.qbittorrent_client.set_file_priorities(qhash, [chosen.index], 1)
        if not self.cache_manager.try_set_qb_mapping(
            cache_key, chosen.index, chosen.name, owner, raised
        ):
            if owner == QbittorrentOwnershipEnum.OWNED or raised:
                try:
                    await self.qbittorrent_client.set_file_priorities(qhash, [chosen.index], 0)
                except QbittorrentError:
                    self.logger.warning("Rollback priorità fallito per %s", qhash)
            return False

        if (owner == QbittorrentOwnershipEnum.OWNED and zero_others) or raised:
            await self.qbittorrent_client.start(qhash)
        return True

    async def _wait_until_stopped(self, qhash: str) -> bool:
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        while True:
            torrent = await self.qbittorrent_client.get_torrent(qhash)
            if torrent is None or torrent.state.is_stopped() or torrent.state.is_seeding():
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(STOP_POLL_INTERVAL_SECONDS)
