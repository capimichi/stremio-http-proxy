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
from stremio_http_proxy.manager.job_queue_manager import JobQueueError, JobQueueManager
from stremio_http_proxy.model.torrent_timings import TorrentTimings
from stremio_http_proxy.helper.file_match_helper import (
    build_file_target,
    rank_torrent_files,
    select_torrent_file,
)
from stremio_http_proxy.helper.hash_helper import extract_infohash, normalize_infohash
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.model.cache_entry import CacheEntry
from stremio_http_proxy.model.file_target import FileTarget
from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent
from stremio_http_proxy.model.resolved_file import ResolvedFile

QB_REMOTE_DOWNLOADS = PurePosixPath("/downloads")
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


def to_file_stats(files: list[QbittorrentFile]) -> list[dict]:
    """Map qBittorrent's 0-based files to the TorrServer file_stats shape (1-based ids)."""
    return [{"id": file.index + 1, "path": file.name, "length": file.size} for file in files]


def _find_qbittorrent_file(
    files: list[QbittorrentFile],
    resolved: ResolvedFile | None,
) -> QbittorrentFile | None:
    if resolved is None:
        return None
    return next((file for file in files if file.index + 1 == resolved.file_id), None)


def choose_file(files: list[QbittorrentFile], target: FileTarget) -> QbittorrentFile | None:
    """Pick the qBittorrent file using the same ranking as TorrServer playback."""
    if not files:
        return None
    scored_files = rank_torrent_files(to_file_stats(files), target)
    return _find_qbittorrent_file(files, select_torrent_file(scored_files))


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
        timings: TorrentTimings | None = None,
        next_episode_prefetch_service=None,
        job_queue: JobQueueManager | None = None,
    ):
        self.qbittorrent_client = qbittorrent_client
        self.cache_manager = cache_manager
        self.torrserver_client = torrserver_client
        self.redis_cache_manager = redis_cache_manager
        self.category = category
        self.save_path = save_path
        self.downloads_path = downloads_path
        self.hardlink_base = hardlink_base
        self.timings = timings or TorrentTimings()
        self.next_episode_prefetch_service = next_episode_prefetch_service
        self.job_queue = job_queue
        self.logger = logger_factory.get_logger("stremio_http_proxy.torrent_download", "torrent_download.log")

    def request_optimization(self, cache_key: str, size_bytes: int) -> bool:
        """Enqueue optimization of a completed download; fall back to READY when the queue is down."""
        try:
            if self.job_queue is None:
                raise JobQueueError("job queue not configured")
            self.job_queue.enqueue_optimize(cache_key)
            self.logger.info("Enqueued optimization for %s", cache_key)
            return True
        except JobQueueError as exc:
            self.logger.warning(
                "Failed to dispatch optimization for %s: %s; falling back to ready", cache_key, exc
            )
            self.cache_manager.mark_ready(cache_key, size_bytes)
            return False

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

    async def _build_target(self, entry: CacheEntry) -> FileTarget:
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
        return build_file_target(
            index=entry.cache_index,
            filename=filename,
            video_size=video_size,
            content_id=entry.content_id,
            content_type=entry.content_type,
        )

    async def _select_file(self, files: list[QbittorrentFile], entry: CacheEntry) -> QbittorrentFile | None:
        target = await self._build_target(entry)
        scored_files = rank_torrent_files(to_file_stats(files), target)
        resolved = select_torrent_file(scored_files)
        chosen = _find_qbittorrent_file(files, resolved)
        if chosen is None:
            self.logger.warning(
                "Nessun file selezionabile per %s (content_id=%s, filename=%s, index=%s); top scores: %s",
                entry.cache_key,
                target.content_id,
                target.filename,
                target.file_index,
                [(file.file_id, file.path, file.score) for file in scored_files[:3]],
            )
            return None
        self.logger.info(
            "File selezionato per %s: indice=%s (%s) strategy=%s score=%s",
            entry.cache_key,
            chosen.index,
            chosen.name,
            resolved.strategy,
            resolved.score,
        )
        return chosen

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
            await self._prepare(cache_key, infohash, entry, QbittorrentOwnershipEnum.OWNED)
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
        await self._prepare(cache_key, infohash, entry, QbittorrentOwnershipEnum.OWNED)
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
        deadline = time.monotonic() + max(0, self.timings.metadata_wait_seconds)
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
            return await self._prepare(cache_key, qhash, entry, owner)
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
        chosen = await self._select_file(files, entry)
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

    def _compute_zero_others(
        self, cache_key: str, infohash: str, owner: QbittorrentOwnershipEnum
    ) -> bool:
        """True when this OWNED entry is the first mapped episode of its torrent.

        Decided under the infohash lock: if another QUEUED/DOWNLOADING entry on
        the same infohash is already mapped we must leave the other file
        priorities untouched (a season pack shared by multiple episodes).
        """
        if owner != QbittorrentOwnershipEnum.OWNED:
            return False
        others = [
            e
            for e in self.cache_manager.list_inflight_entries_by_infohash(infohash)
            if e.cache_key != cache_key and e.qb_file_index is not None
        ]
        return not others

    async def _prepare(
        self,
        cache_key: str,
        qhash: str,
        entry: CacheEntry,
        owner: QbittorrentOwnershipEnum,
    ) -> bool:
        files = await self.qbittorrent_client.get_files(qhash)
        if not files:
            return False
        chosen = await self._select_file(files, entry)
        if chosen is None:
            raise TorrentDownloadError("nessun file selezionabile nel torrent")
        if chosen.size < self.cache_manager.get_min_cache_size():
            raise TorrentDownloadError(f"file troppo piccolo: {chosen.size}")

        zero_others = self._compute_zero_others(cache_key, entry.infohash or "", owner)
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
            state = QbittorrentStateEnum.STOPPED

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

        if owner == QbittorrentOwnershipEnum.ADOPTED:
            # Adoption is only final once the mapping is written; tag the
            # torrent here too so sync() keeps finding it (pending adoption
            # from submit has no tags yet).
            current_tags = t.tags if t is not None else []
            if self.tag_adopted not in current_tags:
                await self.qbittorrent_client.add_tags(
                    qhash, [self.tag_adopted] + self._group_tags_for_entry(entry)
                )

        if raised or (owner == QbittorrentOwnershipEnum.OWNED and (zero_others or state.is_stopped())):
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



    async def sync(self) -> None:
        if not self.qbittorrent_client.configured:
            return
        try:
            owned = await self.qbittorrent_client.get_torrents(tag=self.tag_owned)
            adopted = await self.qbittorrent_client.get_torrents(tag=self.tag_adopted)
        except (QbittorrentError, httpx.HTTPError) as exc:
            self.logger.warning("sync qBittorrent non raggiungibile: %s", exc)
            return
        by_hash: dict[str, QbittorrentTorrent] = {}
        for torrent in [*owned, *adopted]:
            by_hash.setdefault(torrent.match_key, torrent)

        entries = [
            entry
            for _, entry in self.cache_manager.list_entries_by_status(CacheEntryStatusEnum.DOWNLOADING.value)
            if entry.qb_owner is not None or extract_infohash(entry.source_link)
        ]
        groups: dict[str, list[CacheEntry]] = {}
        for entry in entries:
            groups.setdefault(entry.infohash or "", []).append(entry)

        for infohash, group in groups.items():
            try:
                async with self._infohash_lock(infohash, busy_ok=True) as acquired:
                    if not acquired:
                        continue
                    for entry in group:
                        try:
                            await self._process_entry(entry, by_hash.get(infohash), by_hash)
                        except (QbittorrentError, httpx.HTTPError) as exc:
                            self.logger.warning("sync errore per %s: %s", entry.cache_key, exc)
                        except Exception:
                            self.logger.exception("sync errore inatteso per %s", entry.cache_key)
            except Exception:
                self.logger.exception("sync errore sul gruppo %s", infohash)

        await self._sweep_cancelled(by_hash)
        await self._cleanup_orphans(by_hash.values())

    def _current_downloading(self, cache_key: str) -> CacheEntry | None:
        fresh = self.cache_manager.get_entry(cache_key)
        if fresh.status != CacheEntryStatusEnum.DOWNLOADING:
            return None
        return fresh

    async def _process_entry(
        self,
        entry: CacheEntry,
        torrent: QbittorrentTorrent | None,
        by_hash: dict[str, QbittorrentTorrent],
    ) -> None:
        cache_key = entry.cache_key
        if self._current_downloading(cache_key) is None:
            return
        now = time.time()
        pending_adoption = (
            entry.qb_owner == QbittorrentOwnershipEnum.ADOPTED
            and entry.qb_file_index is None
        )
        if torrent is None and pending_adoption and entry.infohash:
            # Pending adoption is written in submit() before the torrent gets
            # its tag, so it is not returned by get_torrents(tag=...).
            torrent = await self.qbittorrent_client.get_torrent(entry.infohash)
        if torrent is None:
            if entry.qb_owner is not None:
                if self.cache_manager.try_mark_failed(
                    cache_key, "torrent scomparso da qBittorrent", attempt=entry.attempt
                ):
                    self.cache_manager.clear_qb_mapping(cache_key)
                    await self._notify_failed(entry)
            return

        qhash = torrent.hash
        owner = (
            QbittorrentOwnershipEnum.OWNED
            if self.tag_owned in torrent.tags
            else QbittorrentOwnershipEnum.ADOPTED
            if self.tag_adopted in torrent.tags
            else QbittorrentOwnershipEnum.ADOPTED
            if pending_adoption
            else None
        )
        if owner is None:
            if self.cache_manager.try_mark_failed(
                cache_key, "torrent non più gestito (tag mancante)", attempt=entry.attempt
            ):
                self.cache_manager.clear_qb_mapping(cache_key)
                await self._notify_failed(entry)
            return

        state = torrent.state
        if state.is_error():
            failed = self.cache_manager.try_mark_failed(
                cache_key, "qBittorrent errore torrent", attempt=entry.attempt
            )
            if failed:
                await self._release_entry(entry, qhash, by_hash)
                self.cache_manager.clear_qb_mapping(cache_key)
                await self._notify_failed(entry)
            return

        if not torrent.has_metadata:
            started = entry.claimed_at or entry.created_at or now
            if now - started > self.timings.metadata_timeout_seconds:
                if self.cache_manager.try_mark_failed(
                    cache_key, "timeout metadati qBittorrent", attempt=entry.attempt
                ):
                    await self._release_entry(entry, qhash, by_hash)
                    self.cache_manager.clear_qb_mapping(cache_key)
                    await self._notify_failed(entry)
            else:
                self._touch(cache_key, entry)
            return

        if entry.qb_file_index is None:
            try:
                prepared = await self._prepare(cache_key, qhash, entry, owner)
            except TorrentDownloadError as exc:
                if self.cache_manager.try_mark_failed(cache_key, str(exc), attempt=entry.attempt):
                    await self._release_entry(entry, qhash, by_hash)
                    self.cache_manager.clear_qb_mapping(cache_key)
                    await self._notify_failed(entry)
                return
            if not prepared:
                return
            recheck = self._current_downloading(cache_key)
            if recheck is None or recheck.qb_file_index is None:
                return
            entry = recheck

        files = await self.qbittorrent_client.get_files(qhash)
        file = next((f for f in files if f.index == entry.qb_file_index), None)
        if file is None:
            if self.cache_manager.try_mark_failed(cache_key, "file mancante nel torrent", attempt=entry.attempt):
                await self._release_entry(entry, qhash, by_hash)
                self.cache_manager.clear_qb_mapping(cache_key)
                await self._notify_failed(entry)
            return

        completed = file.progress >= 1.0 and state not in (
            QbittorrentStateEnum.MOVING, QbittorrentStateEnum.CHECKING,
        )
        if completed:
            local = self._local_path_for(torrent, file)
            if local is None:
                if state.is_seeding() and torrent.progress >= 1.0:
                    await self._fail_and_release(entry, qhash, by_hash, "file fuori da /downloads")
                else:
                    self._touch(cache_key, entry)
                return
            if local.stat().st_size != file.size:
                if state.is_seeding() and torrent.progress >= 1.0:
                    await self._fail_and_release(entry, qhash, by_hash, "dimensione file non corrisponde")
                else:
                    self._touch(cache_key, entry)
                return
            if file.size < self.cache_manager.get_min_cache_size():
                await self._fail_and_release(entry, qhash, by_hash, "file troppo piccolo")
                return
            await self._import_and_release(entry, torrent, file, owner, local, by_hash)
            return

        if state.is_stopped():
            if owner == QbittorrentOwnershipEnum.OWNED:
                await self.qbittorrent_client.start(qhash)
                self.cache_manager.try_mark_progress(
                    cache_key, entry.downloaded_bytes or 0, entry.expected_bytes,
                    entry.progress_percent, 0.0, advance_clock=True,
                )
            return

        downloaded = int(file.size * (file.progress or 0.0))
        advance = downloaded > (entry.downloaded_bytes or 0)
        if state.is_healthy_waiting() or state.is_moving():
            advance = True
        self.cache_manager.try_mark_progress(
            cache_key, downloaded, file.size, (file.progress or 0.0) * 100, torrent.dlspeed,
            advance_clock=advance,
        )
        if state.is_downloading_activity():
            last = entry.last_progress_at or entry.claimed_at or entry.created_at or now
            if now - last > self.timings.stall_seconds:
                await self._fail_and_release(entry, qhash, by_hash, "stallo download qBittorrent")

    async def _fail_and_release(
        self,
        entry: CacheEntry,
        qhash: str,
        by_hash: dict[str, QbittorrentTorrent],
        reason: str,
    ) -> None:
        if not self.cache_manager.try_mark_failed(entry.cache_key, reason, attempt=entry.attempt):
            return
        await self._release_entry(entry, qhash, by_hash)
        self.cache_manager.clear_qb_mapping(entry.cache_key)
        await self._notify_failed(entry)

    def _touch(self, cache_key: str, entry: CacheEntry) -> None:
        self.cache_manager.try_mark_progress(
            cache_key, entry.downloaded_bytes or 0, entry.expected_bytes, entry.progress_percent,
            0.0, advance_clock=True,
        )

    def _local_path_for(self, torrent: QbittorrentTorrent, file: QbittorrentFile) -> Path | None:
        base = Path(self.downloads_path).resolve()
        clean_name = file.name.replace("\\", "/").lstrip("/")
        candidates: list[PurePosixPath] = []
        if torrent.content_path:
            content = PurePosixPath(torrent.content_path)
            if content.name == PurePosixPath(clean_name).name:
                candidates.append(content)
        if torrent.save_path:
            candidates.append(PurePosixPath(torrent.save_path) / clean_name)
        if torrent.download_path:
            candidates.append(PurePosixPath(torrent.download_path) / clean_name)
        for candidate in candidates:
            try:
                rel = candidate.relative_to(QB_REMOTE_DOWNLOADS)
            except ValueError:
                self.logger.warning("percorso qBittorrent fuori da /downloads: %s", candidate)
                continue
            local = (base / rel).resolve()
            if not local.is_relative_to(base):
                self.logger.warning("percorso qBittorrent non valido: %s", candidate)
                continue
            if local.is_file():
                return local
        return None

    async def _import_and_release(
        self,
        entry: CacheEntry,
        torrent: QbittorrentTorrent,
        file: QbittorrentFile,
        owner: QbittorrentOwnershipEnum,
        local: Path,
        by_hash: dict[str, QbittorrentTorrent],
    ) -> None:
        cache_key = entry.cache_key
        qhash = torrent.hash
        try:
            size = await asyncio.to_thread(
                self.cache_manager.import_completed_file, cache_key, str(local), self.hardlink_base
            )
        except OSError as exc:
            self.logger.warning("import %s fallito, ritento: %s", cache_key, exc)
            self._touch(cache_key, entry)
            return
        if not self.cache_manager.try_mark_optimizing(cache_key, size):
            # Cancelled while copying: drop the imported file and release.
            self.cache_manager.get_media_path(cache_key).unlink(missing_ok=True)
            cancelled = self.cache_manager.get_entry(cache_key)
            await self._release_entry(cancelled, qhash, by_hash)
            self.cache_manager.clear_qb_mapping(cache_key)
            return
        try:
            if self.job_queue is None:
                raise JobQueueError("job queue not configured")
            self.job_queue.enqueue_optimize(cache_key)
        except JobQueueError:
            self.cache_manager.mark_ready(cache_key, size)
        if file.priority > 0 and (
            owner == QbittorrentOwnershipEnum.OWNED
            or (owner == QbittorrentOwnershipEnum.ADOPTED and entry.qb_raised_priority)
        ):
            await self.qbittorrent_client.set_file_priorities(qhash, [file.index], 0)
        await self._maybe_delete_or_detag(qhash, torrent, entry.infohash or "")
        if entry.race_group and (
            self.cache_manager.count_ready_or_optimizing_for_race_group(entry.race_group) >= self.timings.race_target
        ):
            await self._cancel_group_losers(entry.race_group, cache_key)

    async def _maybe_delete_or_detag(
        self, qhash: str, torrent: QbittorrentTorrent | None, infohash: str
    ) -> None:
        if torrent is None:
            return
        other_inflight = self.cache_manager.list_inflight_entries_by_infohash(infohash)
        owned = self.tag_owned in torrent.tags
        if owned:
            files = await self.qbittorrent_client.get_files(qhash)
            all_zero = all(f.priority == 0 for f in files)
            if not other_inflight and all_zero:
                try:
                    await self.qbittorrent_client.delete(qhash, delete_files=True)
                except (QbittorrentError, httpx.HTTPError) as exc:
                    self.logger.warning("delete %s fallito, ritento al prossimo giro: %s", qhash, exc)
        elif not other_inflight:
            tags = [self.tag_adopted] + self.group_tags_from(torrent)
            try:
                await self.qbittorrent_client.remove_tags(qhash, tags)
            except (QbittorrentError, httpx.HTTPError) as exc:
                self.logger.warning("remove_tags %s fallito: %s", qhash, exc)

    async def _release_entry(
        self, entry: CacheEntry, qhash: str | None, by_hash: dict[str, QbittorrentTorrent]
    ) -> None:
        infohash = entry.infohash or ""
        torrent = by_hash.get(infohash)
        if qhash is not None and torrent is not None and torrent.hash != qhash:
            torrent = None
        if torrent is None and qhash is None:
            torrent = await self._get_torrent(infohash)
        elif torrent is None and qhash is not None:
            torrent = await self._get_torrent(qhash)
        if torrent is None:
            return
        current_hash = torrent.hash
        files = await self.qbittorrent_client.get_files(current_hash)
        if entry.qb_file_index is not None:
            file = next((f for f in files if f.index == entry.qb_file_index), None)
            if file is not None and file.priority > 0 and (
                entry.qb_owner == QbittorrentOwnershipEnum.OWNED or entry.qb_raised_priority
            ):
                await self.qbittorrent_client.set_file_priorities(current_hash, [file.index], 0)
        await self._maybe_delete_or_detag(current_hash, torrent, infohash)

    async def _cancel_group_losers(self, race_group: str, winner_key: str) -> None:
        for other in self.cache_manager.get_entries_by_race_group(race_group):
            if other.cache_key == winner_key:
                continue
            if other.status not in (CacheEntryStatusEnum.QUEUED, CacheEntryStatusEnum.DOWNLOADING):
                continue
            try:
                async with self._infohash_lock(other.infohash or "", busy_ok=True) as acquired:
                    if not acquired:
                        continue
                    fresh = self.cache_manager.get_entry(other.cache_key)
                    if not self.cache_manager.try_mark_cancelled(other.cache_key, "race_lost"):
                        continue
                    await self._release_entry(fresh, None, {})
            except (QbittorrentError, httpx.HTTPError) as exc:
                self.logger.warning("cancel loser %s errore: %s", other.cache_key, exc)

    async def _sweep_cancelled(self, by_hash: dict[str, QbittorrentTorrent]) -> None:
        for _, entry in self.cache_manager.list_entries_by_status(CacheEntryStatusEnum.CANCELLED.value):
            if entry.qb_owner is None:
                continue
            try:
                async with self._infohash_lock(entry.infohash or "", busy_ok=True) as acquired:
                    if not acquired:
                        continue
                    fresh = self.cache_manager.get_entry(entry.cache_key)
                    if fresh.status != CacheEntryStatusEnum.CANCELLED or fresh.qb_owner is None:
                        continue
                    await self._release_entry(fresh, None, by_hash)
                    self.cache_manager.clear_qb_mapping(entry.cache_key)
            except (QbittorrentError, httpx.HTTPError) as exc:
                self.logger.warning("sweep cancelled %s errore: %s", entry.cache_key, exc)

    async def _cleanup_orphans(self, torrents) -> None:
        now = time.time()
        for torrent in torrents:
            try:
                active = self.cache_manager.list_active_entries_by_infohash(torrent.match_key)
                if active:
                    continue
                if now - (torrent.added_on or 0) <= self.timings.orphan_grace_seconds:
                    continue
                if self.tag_owned in torrent.tags:
                    await self.qbittorrent_client.delete(torrent.hash, delete_files=True)
                elif self.tag_adopted in torrent.tags:
                    await self.qbittorrent_client.remove_tags(
                        torrent.hash, [self.tag_adopted] + self.group_tags_from(torrent)
                    )
            except (QbittorrentError, httpx.HTTPError) as exc:
                self.logger.warning("cleanup orphan %s errore: %s", torrent.hash, exc)

    async def _notify_failed(self, entry: CacheEntry) -> None:
        if self.next_episode_prefetch_service is None or not entry.content_id:
            return
        try:
            await self.next_episode_prefetch_service.on_download_failed(
                entry.content_type, entry.content_id, entry.category
            )
        except Exception:
            self.logger.exception("on_download_failed fallito per %s", entry.cache_key)
