import os
import shutil
import time
from pathlib import Path

from injector import inject
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
from stremio_http_proxy.entity.cache_entry import CacheEntry as CacheEntryRecord
from stremio_http_proxy.entity.media import Media
from stremio_http_proxy.entity.media_item import MediaItem
from stremio_http_proxy.helper.content_id_helper import parse_content_id
from stremio_http_proxy.helper.hash_helper import extract_infohash, hash_url, normalize_infohash
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.db_manager import DbManager
from stremio_http_proxy.model.cache_entry import CacheEntry as CacheEntryModel
from stremio_http_proxy.model.download_job import DownloadJob

OPTIMIZE_LEASE_EXPIRED_ERROR = "Ottimizzazione scaduta: nessun completamento entro il lease"
DOWNLOADS_IN_PROGRESS_STATUSES = (
    CacheEntryStatusEnum.DOWNLOADING,
    CacheEntryStatusEnum.OPTIMIZING,
)
ACTIVE_CACHE_STATUSES = (
    CacheEntryStatusEnum.READY,
    *DOWNLOADS_IN_PROGRESS_STATUSES,
)


def is_foreign_key_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    args = getattr(orig, "args", ())
    if args and args[0] == 1452:
        return True
    return "foreign key" in str(orig).lower()


class CacheManager:
    @inject
    def __init__(
        self,
        base_dir: str,
        db_manager: DbManager,
        max_age_days: int,
        max_size_gb: int,
        logger_factory: LoggerFactory,
        failed_cooldown_seconds: float = 43200.0,
        optimizing_lease_seconds: int = 7500,
    ):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.db_manager = db_manager
        self.max_age_days = max_age_days
        self.max_size_bytes = max_size_gb * 1024 * 1024 * 1024
        self.logger = logger_factory.get_logger("stremio_http_proxy.cache", "cache.log")
        self.failed_cooldown_seconds = failed_cooldown_seconds
        self.optimizing_lease_seconds = optimizing_lease_seconds

    def build_cache_key(self, link: str, index: int | None = None, content_id: str | None = None) -> str | None:
        infohash = extract_infohash(link)
        if infohash is not None:
            normalized = normalize_infohash(infohash)
            return f"{normalized}:{index or 0}"
        if link and link.startswith(("http://", "https://")):
            url_hash = hash_url(link)
            return f"{url_hash}:{index or 0}"
        return None

    def build_cache_key_from_parts(self, infohash: str, index: int | None = None) -> str:
        return f"{normalize_infohash(infohash)}:{index or 0}"

    def parse_cache_key(self, cache_key: str) -> tuple[str, int]:
        infohash, raw_index = cache_key.split(":", 1)
        return infohash, int(raw_index)

    def get_entry_by_link(self, link: str, index: int | None = None) -> CacheEntryModel | None:
        cache_key = self.build_cache_key(link, index)
        if cache_key is None:
            return None
        return self.get_entry(cache_key)

    def get_entry(self, cache_key: str) -> CacheEntryModel:
        infohash, index = self.parse_cache_key(cache_key)
        media_path = self._media_path(infohash, index)
        tmp_path = self._tmp_path(infohash, index)
        with self.db_manager.session() as session:
            record = session.get(CacheEntryRecord, cache_key)
        if record is None:
            return CacheEntryModel(
                cache_key=cache_key,
                infohash=infohash,
                cache_index=index,
                file_path=str(media_path),
                tmp_path=str(tmp_path),
            )
        return self._to_model(record)

    def get_min_cache_size(self) -> int:
        return 10 * 1024 * 1024

    def is_ready(self, cache_key: str) -> bool:
        entry = self.get_entry(cache_key)

        if entry.status != CacheEntryStatusEnum.READY:
            return False

        min_size_bytes = self.get_min_cache_size()
        if entry.size_bytes is None or entry.size_bytes < min_size_bytes:
            return False

        return Path(entry.file_path).exists()

    def mark_downloading(self, cache_key: str, attempt: int = 0) -> CacheEntryModel:
        entry = self.get_entry(cache_key)
        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.DOWNLOADING,
                "created_at": entry.created_at or now,
                "last_accessed_at": now,
                "downloaded_bytes": 0,
                "expected_bytes": None,
                "progress_percent": None,
                "download_speed_bytes_per_second": None,
                "last_progress_at": now,
                "claimed_at": now,
                "processing_expires_at": now + 180,
                "attempt": attempt,
                "last_error": None,
            }
        )
        self._write_entry(cache_key, updated)
        return updated

    def mark_optimizing(self, cache_key: str, size_bytes: int) -> CacheEntryModel:
        entry = self.get_entry(cache_key)
        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.OPTIMIZING,
                "last_accessed_at": now,
                "size_bytes": size_bytes,
                "downloaded_bytes": size_bytes,
                "progress_percent": 100.0,
                "download_speed_bytes_per_second": None,
                "last_progress_at": now,
                "claimed_at": None,
                "claimed_by": None,
                "processing_expires_at": now + self.optimizing_lease_seconds,
                "last_error": None,
            }
        )
        self._write_entry(cache_key, updated)
        return updated

    def mark_ready(self, cache_key: str, size_bytes: int) -> CacheEntryModel:
        entry = self.get_entry(cache_key)
        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.READY,
                "completed_at": now,
                "last_accessed_at": now,
                "size_bytes": size_bytes,
                "downloaded_bytes": size_bytes,
                "progress_percent": 100.0,
                "download_speed_bytes_per_second": None,
                "last_progress_at": now,
                "claimed_at": None,
                "claimed_by": None,
                "processing_expires_at": None,
                "available_at": None,
                "last_error": None,
            }
        )
        self._write_entry(cache_key, updated)
        return updated

    def mark_failed(self, cache_key: str, error: str, attempt: int) -> CacheEntryModel:
        entry = self.get_entry(cache_key)
        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.FAILED,
                "attempt": attempt,
                "claimed_at": None,
                "claimed_by": None,
                "processing_expires_at": None,
                "last_error": error,
                "last_accessed_at": now,
            }
        )
        self._write_entry(cache_key, updated)
        self.logger.warning("Cache entry %s failed: %s", cache_key, error)
        return updated

    def touch(self, cache_key: str) -> None:
        entry = self.get_entry(cache_key)
        updated = entry.model_copy(update={"last_accessed_at": time.time()})
        self._write_entry(cache_key, updated)

    def mark_progress(
        self,
        cache_key: str,
        downloaded_bytes: int,
        expected_bytes: int | None,
        progress_percent: float | None,
        download_speed_bytes_per_second: float,
    ) -> CacheEntryModel:
        entry = self.get_entry(cache_key)
        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.DOWNLOADING,
                "downloaded_bytes": downloaded_bytes,
                "expected_bytes": expected_bytes,
                "progress_percent": progress_percent,
                "download_speed_bytes_per_second": download_speed_bytes_per_second,
                "last_progress_at": now,
                "last_accessed_at": now,
            }
        )
        self._write_entry(cache_key, updated)
        return updated

    def list_entries_by_status(self, status: str) -> list[tuple[str, CacheEntryModel]]:
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord)
                .where(CacheEntryRecord.status == status)
                .order_by(CacheEntryRecord.last_progress_at.desc(), CacheEntryRecord.created_at.desc())
            ).all()
        return [(record.cache_key, self._to_model(record)) for record in records]

    def count_ready_for_content(self, content_id: str | int) -> int:
        with self.db_manager.session() as session:
            if isinstance(content_id, int) or (isinstance(content_id, str) and content_id.isdigit()):
                query = select(func.count()).select_from(CacheEntryRecord).where(
                    CacheEntryRecord.media_item_id == int(content_id),
                    CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
                )
                return int(session.scalar(query) or 0)

            imdb_id, _, season, episode, _ = parse_content_id(str(content_id))
            query = (
                select(func.count())
                .select_from(CacheEntryRecord)
                .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                .join(Media, MediaItem.media_id == Media.id)
                .where(
                    Media.imdb_id == imdb_id,
                    CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
                )
            )
            if season is not None and episode is not None:
                query = query.where(MediaItem.season == season, MediaItem.episode == episode)
            return int(session.scalar(query) or 0)

    def count_active_or_ready_for_content(self, content_id: str | int) -> int:
        with self.db_manager.session() as session:
            active_statuses = [
                CacheEntryStatusEnum.READY.value,
                CacheEntryStatusEnum.DOWNLOADING.value,
                CacheEntryStatusEnum.QUEUED.value,
                CacheEntryStatusEnum.OPTIMIZING.value,
            ]
            if isinstance(content_id, int) or (isinstance(content_id, str) and content_id.isdigit()):
                query = select(func.count()).select_from(CacheEntryRecord).where(
                    CacheEntryRecord.media_item_id == int(content_id),
                    CacheEntryRecord.status.in_(active_statuses),
                )
                return int(session.scalar(query) or 0)

            imdb_id, _, season, episode, _ = parse_content_id(str(content_id))
            query = (
                select(func.count())
                .select_from(CacheEntryRecord)
                .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                .join(Media, MediaItem.media_id == Media.id)
                .where(
                    Media.imdb_id == imdb_id,
                    CacheEntryRecord.status.in_(active_statuses),
                )
            )
            if season is not None and episode is not None:
                query = query.where(MediaItem.season == season, MediaItem.episode == episode)
            return int(session.scalar(query) or 0)

    def is_candidate_attempted(self, cache_key: str, failed_cooldown_seconds: float | None = None) -> bool:
        cooldown = failed_cooldown_seconds if failed_cooldown_seconds is not None else self.failed_cooldown_seconds
        with self.db_manager.session() as session:
            record = session.get(CacheEntryRecord, cache_key)
            if record is None:
                return False
            if record.status in {
                CacheEntryStatusEnum.READY,
                CacheEntryStatusEnum.QUEUED,
                CacheEntryStatusEnum.DOWNLOADING,
                CacheEntryStatusEnum.OPTIMIZING,
            }:
                return True
            if record.status == CacheEntryStatusEnum.FAILED:
                failed_time = record.last_accessed_at or record.last_progress_at or record.created_at or 0.0
                if (time.time() - failed_time) < cooldown:
                    return True
                return False
            return False

    def list_entries(self) -> list[tuple[str, CacheEntryModel]]:
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord)
                .order_by(CacheEntryRecord.created_at.desc(), CacheEntryRecord.last_accessed_at.desc())
            ).all()
        return [(record.cache_key, self._to_model(record)) for record in records]

    def get_entries_for_content(self, content_id: str | int | None) -> list[tuple[str, CacheEntryModel]]:
        if not content_id:
            return []
        with self.db_manager.session() as session:
            if isinstance(content_id, int) or (isinstance(content_id, str) and content_id.isdigit()):
                records = session.scalars(
                    select(CacheEntryRecord)
                    .where(CacheEntryRecord.media_item_id == int(content_id))
                    .order_by(CacheEntryRecord.created_at.desc())
                ).all()
            else:
                imdb_id, _, season, episode, _ = parse_content_id(str(content_id))
                query = (
                    select(CacheEntryRecord)
                    .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                    .join(Media, MediaItem.media_id == Media.id)
                    .where(Media.imdb_id == imdb_id)
                )
                if season is not None and episode is not None:
                    query = query.where(MediaItem.season == season, MediaItem.episode == episode)
                query = query.order_by(CacheEntryRecord.created_at.desc())
                records = session.scalars(query).all()
        return [(record.cache_key, self._to_model(record)) for record in records]

    def get_entries_for_content_prefix(self, prefix: str) -> list[tuple[str, CacheEntryModel]]:
        if not prefix:
            return []
        with self.db_manager.session() as session:
            parts = prefix.rstrip(":").split(":")
            imdb_id = parts[0]
            season = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
            query = (
                select(CacheEntryRecord)
                .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                .join(Media, MediaItem.media_id == Media.id)
                .where(Media.imdb_id == imdb_id)
            )
            if season is not None:
                query = query.where(MediaItem.season == season)
            query = query.order_by(CacheEntryRecord.created_at.desc())
            records = session.scalars(query).all()
        return [(record.cache_key, self._to_model(record)) for record in records]

    async def enqueue_download(self, job: DownloadJob) -> bool:
        entry = self.get_entry(job.cache_key)
        if entry.status in {
            CacheEntryStatusEnum.QUEUED,
            CacheEntryStatusEnum.DOWNLOADING,
            CacheEntryStatusEnum.OPTIMIZING,
        }:
            # Active entry (e.g. prefetched episode just played): keep its
            # race_group and qBittorrent mapping, only backfill missing source
            # metadata from the new request.
            updates: dict = {}
            if entry.source_filename is None and job.filename is not None:
                updates["source_filename"] = job.filename
            if entry.source_video_size is None and job.video_size is not None:
                updates["source_video_size"] = job.video_size
            if updates:
                self._write_entry(job.cache_key, entry.model_copy(update=updates))
            return False

        now = time.time()
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.QUEUED,
                "race_group": job.race_group,
                "source_filename": job.filename,
                "source_video_size": job.video_size,
                "qb_file_index": None,
                "qb_rel_path": None,
                "qb_owner": None,
                "qb_raised_priority": False,
                "title": job.title,
                "source_link": job.link,
                "poster": job.poster,
                "category": job.category,
                "created_at": now,
                "completed_at": None,
                "downloaded_bytes": 0,
                "expected_bytes": None,
                "progress_percent": None,
                "download_speed_bytes_per_second": None,
                "last_progress_at": None,
                "priority": job.priority,
                "attempt": 0,
                "max_attempts": job.max_attempts,
                "trigger": job.trigger,
                "content_type": job.content_type,
                "content_id": job.content_id,
                "media_item_id": job.media_item_id,
                "available_at": job.available_at,
                "claimed_at": None,
                "claimed_by": None,
                "processing_expires_at": None,
                "last_error": None,
            }
        )
        self._write_entry(job.cache_key, updated)
        self.logger.info("Enqueued job %s for %s", job.job_id, job.cache_key)
        return True

    async def reenqueue_entry(self, cache_key: str) -> bool:
        with self.db_manager.session() as session:
            record = session.get(CacheEntryRecord, cache_key)
            if record is None:
                return False

        entry = self.get_entry(cache_key)
        self.cleanup_partial(cache_key)
        media_path = Path(entry.file_path)
        if media_path.is_file():
            media_path.unlink(missing_ok=True)

        now = time.time()
        job = DownloadJob(
            job_id=cache_key,
            cache_key=cache_key,
            link=entry.source_link or entry.infohash,
            title=entry.title,
            poster=entry.poster,
            category=entry.category,
            index=entry.cache_index,
            priority=entry.priority or 100,
            attempt=0,
            max_attempts=entry.max_attempts or 3,
            trigger=entry.trigger or "manual",
            content_type=entry.content_type,
            content_id=entry.content_id,
            media_item_id=entry.media_item_id,
            enqueued_at=now,
            available_at=now,
        )
        return await self.enqueue_download(job)

    def prune(self) -> None:
        self._expire_stuck_optimizing()
        self._prune_by_age()
        self._prune_by_size()
        self._prune_failed_entries()

    def _expire_stuck_optimizing(self) -> None:
        now = time.time()
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(CacheEntryRecord.status == CacheEntryStatusEnum.OPTIMIZING)
            ).all()
            expired_keys: list[str] = []
            for record in records:
                expires_at = record.processing_expires_at
                if expires_at is None:
                    started_at = record.last_progress_at or record.created_at or 0.0
                    expires_at = started_at + self.optimizing_lease_seconds
                if expires_at <= now:
                    record.status = CacheEntryStatusEnum.FAILED
                    record.processing_expires_at = None
                    record.last_accessed_at = now
                    record.last_error = OPTIMIZE_LEASE_EXPIRED_ERROR
                    expired_keys.append(record.cache_key)
        for cache_key in expired_keys:
            self.logger.warning("Cache entry %s failed: %s", cache_key, OPTIMIZE_LEASE_EXPIRED_ERROR)
            self._remove_optimize_temp_files(cache_key)

    def _remove_optimize_temp_files(self, cache_key: str) -> None:
        try:
            infohash, index = self.parse_cache_key(cache_key)
            entry_dir = self._entry_dir(infohash)
        except ValueError:
            return
        if not entry_dir.is_dir():
            return
        for temp_path in entry_dir.glob(f"{index}.opt.*"):
            temp_path.unlink(missing_ok=True)

    def _prune_failed_entries(self, max_failed_age_hours: float = 24.0) -> None:
        cutoff = time.time() - (max_failed_age_hours * 3600)
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(CacheEntryRecord.status == CacheEntryStatusEnum.FAILED)
            ).all()
        for record in records:
            entry = self._to_model(record)
            timestamp = entry.last_accessed_at or entry.last_progress_at or entry.created_at
            if timestamp and timestamp < cutoff:
                cache_key = self.build_cache_key_from_parts(record.infohash, record.cache_index)
                self._delete_entry(cache_key, "failed_expired")

    def cleanup_partial(self, cache_key: str) -> None:
        infohash, index = self.parse_cache_key(cache_key)
        tmp_dir = self._tmp_dir(infohash, index)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_path = self._tmp_path(infohash, index)
        if tmp_path.exists():
            tmp_path.unlink()
        chunks_dir = self._entry_dir(infohash) / f"chunks_{index}"
        if chunks_dir.exists():
            shutil.rmtree(chunks_dir, ignore_errors=True)

    def prepare_download_dir(self, cache_key: str) -> Path:
        infohash, index = self.parse_cache_key(cache_key)
        media_path = self._media_path(infohash, index)
        media_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = self._tmp_dir(infohash, index)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir

    def prepare_download_path(self, cache_key: str) -> Path:
        tmp_dir = self.prepare_download_dir(cache_key)
        return tmp_dir / "stream.part"

    def get_download_size(self, cache_key: str) -> int:
        infohash, index = self.parse_cache_key(cache_key)
        tmp_dir = self._tmp_dir(infohash, index)
        if tmp_dir.exists():
            return sum(
                f.stat().st_size
                for f in tmp_dir.iterdir()
                if f.is_file() and not f.name.endswith(".ytdl")
            )
        tmp_path = self._tmp_path(infohash, index)
        if tmp_path.exists():
            return tmp_path.stat().st_size
        return 0

    def finalize_download(self, cache_key: str) -> int:
        infohash, index = self.parse_cache_key(cache_key)
        media_path = self._media_path(infohash, index)
        tmp_dir = self._tmp_dir(infohash, index)
        tmp_path = self._tmp_path(infohash, index)

        if tmp_dir.exists():
            candidate_files = [
                f for f in tmp_dir.iterdir()
                if f.is_file() and not f.name.endswith(".ytdl")
            ]
            if candidate_files:
                best_file = max(candidate_files, key=lambda f: f.stat().st_size)
                best_file.replace(media_path)
            shutil.rmtree(tmp_dir, ignore_errors=True)
        elif tmp_path.exists():
            tmp_path.replace(media_path)

        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

        return media_path.stat().st_size if media_path.exists() else 0

    def _row_exists(self, cache_key: str) -> bool:
        with self.db_manager.session() as session:
            return session.get(CacheEntryRecord, cache_key) is not None

    def _run_update(self, stmt) -> int:
        with self.db_manager.session() as session:
            result = session.execute(stmt)
            return int(result.rowcount or 0)

    def try_mark_downloading(self, cache_key: str, attempt: int) -> CacheEntryModel | None:
        infohash, index = self.parse_cache_key(cache_key)
        now = time.time()
        media_path = self._media_path(infohash, index)
        tmp_path = self._tmp_path(infohash, index)
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([
                    CacheEntryStatusEnum.QUEUED.value,
                    CacheEntryStatusEnum.FAILED.value,
                    CacheEntryStatusEnum.MISSING.value,
                    CacheEntryStatusEnum.DOWNLOADING.value,
                ]),
            )
            .values(
                status=CacheEntryStatusEnum.DOWNLOADING.value,
                created_at=func.coalesce(CacheEntryRecord.created_at, now),
                last_accessed_at=now,
                downloaded_bytes=0,
                expected_bytes=None,
                progress_percent=None,
                download_speed_bytes_per_second=None,
                last_progress_at=now,
                claimed_at=now,
                processing_expires_at=now + 180,
                attempt=attempt,
                last_error=None,
            )
        )
        if self._run_update(stmt) == 0:
            if self._row_exists(cache_key):
                return None
            entry = CacheEntryModel(
                cache_key=cache_key,
                infohash=infohash,
                cache_index=index,
                file_path=str(media_path),
                tmp_path=str(tmp_path),
                status=CacheEntryStatusEnum.DOWNLOADING,
                created_at=now,
                last_accessed_at=now,
                downloaded_bytes=0,
                last_progress_at=now,
                claimed_at=now,
                processing_expires_at=now + 180,
                attempt=attempt,
            )
            try:
                self._write_entry(cache_key, entry)
            except IntegrityError:
                return None
            return entry
        return self.get_entry(cache_key)

    def try_mark_cancelled(
        self,
        cache_key: str,
        reason: str,
        allowed: tuple[CacheEntryStatusEnum, ...] = (
            CacheEntryStatusEnum.QUEUED,
            CacheEntryStatusEnum.DOWNLOADING,
        ),
    ) -> bool:
        now = time.time()
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([status.value for status in allowed]),
            )
            .values(
                status=CacheEntryStatusEnum.CANCELLED.value,
                claimed_at=None,
                claimed_by=None,
                processing_expires_at=None,
                last_error=reason,
                last_accessed_at=now,
                last_progress_at=now,
            )
        )
        changed = self._run_update(stmt) > 0
        if changed:
            self.logger.info("Cache entry %s cancelled: %s", cache_key, reason)
        return changed

    def try_mark_progress(
        self,
        cache_key: str,
        downloaded_bytes: int,
        expected_bytes: int | None,
        progress_percent: float | None,
        download_speed_bytes_per_second: float,
        advance_clock: bool,
    ) -> bool:
        now = time.time()
        values: dict = {
            "downloaded_bytes": downloaded_bytes,
            "expected_bytes": expected_bytes,
            "progress_percent": progress_percent,
            "download_speed_bytes_per_second": download_speed_bytes_per_second,
            "last_accessed_at": now,
        }
        if advance_clock:
            values["last_progress_at"] = now
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status == CacheEntryStatusEnum.DOWNLOADING.value,
            )
            .values(**values)
        )
        return self._run_update(stmt) > 0

    def try_set_qb_mapping(
        self,
        cache_key: str,
        qb_file_index: int | None,
        qb_rel_path: str | None,
        qb_owner: QbittorrentOwnershipEnum,
        qb_raised_priority: bool,
        allowed: tuple[CacheEntryStatusEnum, ...] = (
            CacheEntryStatusEnum.QUEUED,
            CacheEntryStatusEnum.DOWNLOADING,
        ),
    ) -> bool:
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([status.value for status in allowed]),
            )
            .values(
                qb_file_index=qb_file_index,
                qb_rel_path=qb_rel_path,
                qb_owner=qb_owner.value,
                qb_raised_priority=bool(qb_raised_priority),
            )
        )
        return self._run_update(stmt) > 0

    def clear_qb_mapping(self, cache_key: str) -> bool:
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([
                    CacheEntryStatusEnum.CANCELLED.value,
                    CacheEntryStatusEnum.FAILED.value,
                ]),
                (CacheEntryRecord.qb_owner.is_not(None))
                | (CacheEntryRecord.qb_file_index.is_not(None))
                | (CacheEntryRecord.qb_rel_path.is_not(None))
                | (CacheEntryRecord.qb_raised_priority.is_(True)),
            )
            .values(
                qb_file_index=None,
                qb_rel_path=None,
                qb_owner=None,
                qb_raised_priority=False,
            )
        )
        return self._run_update(stmt) > 0

    def try_mark_optimizing(
        self,
        cache_key: str,
        size_bytes: int,
        allowed: tuple[CacheEntryStatusEnum, ...] = (CacheEntryStatusEnum.DOWNLOADING,),
    ) -> bool:
        now = time.time()
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([status.value for status in allowed]),
            )
            .values(
                status=CacheEntryStatusEnum.OPTIMIZING.value,
                last_accessed_at=now,
                size_bytes=size_bytes,
                downloaded_bytes=size_bytes,
                progress_percent=100.0,
                download_speed_bytes_per_second=None,
                last_progress_at=now,
                claimed_at=None,
                claimed_by=None,
                processing_expires_at=now + self.optimizing_lease_seconds,
                last_error=None,
            )
        )
        return self._run_update(stmt) > 0

    def try_mark_failed(
        self,
        cache_key: str,
        error: str,
        attempt: int | None = None,
        allowed: tuple[CacheEntryStatusEnum, ...] = (
            CacheEntryStatusEnum.QUEUED,
            CacheEntryStatusEnum.DOWNLOADING,
        ),
    ) -> bool:
        now = time.time()
        values: dict = {
            "status": CacheEntryStatusEnum.FAILED.value,
            "claimed_at": None,
            "claimed_by": None,
            "processing_expires_at": None,
            "last_error": error,
            "last_accessed_at": now,
        }
        if attempt is not None:
            values["attempt"] = attempt
        stmt = (
            update(CacheEntryRecord)
            .where(
                CacheEntryRecord.cache_key == cache_key,
                CacheEntryRecord.status.in_([status.value for status in allowed]),
            )
            .values(**values)
        )
        changed = self._run_update(stmt) > 0
        if changed:
            self.logger.warning("Cache entry %s failed: %s", cache_key, error)
        return changed

    def _entry_dir_under(self, base: Path, infohash: str) -> Path:
        base_dir = base.resolve()
        candidate = (base_dir / infohash).resolve()
        if candidate == base_dir or not candidate.is_relative_to(base_dir):
            raise ValueError(f"Invalid cache infohash: {infohash!r}")
        return candidate

    def import_completed_file(
        self,
        cache_key: str,
        src_path: str,
        hardlink_base: str | None = None,
    ) -> int:
        infohash, index = self.parse_cache_key(cache_key)
        base = Path(hardlink_base) if hardlink_base else self.base_dir
        target_dir = self._entry_dir_under(base, infohash)
        target_dir.mkdir(parents=True, exist_ok=True)
        media_path = target_dir / f"{index}.media"
        staging = target_dir / f"{index}.media.import"
        staging.unlink(missing_ok=True)
        try:
            try:
                os.link(src_path, staging)
            except OSError:
                shutil.copy2(src_path, staging)
            staging.replace(media_path)
        except BaseException:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return media_path.stat().st_size

    def get_entries_by_race_group(self, race_group: str) -> list[CacheEntryModel]:
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(CacheEntryRecord.race_group == race_group)
            ).all()
        return [self._to_model(record) for record in records]

    def list_active_entries_by_infohash(self, infohash: str) -> list[CacheEntryModel]:
        statuses = [
            CacheEntryStatusEnum.QUEUED.value,
            CacheEntryStatusEnum.DOWNLOADING.value,
            CacheEntryStatusEnum.OPTIMIZING.value,
        ]
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(
                    CacheEntryRecord.infohash == normalize_infohash(infohash),
                    CacheEntryRecord.status.in_(statuses),
                )
            ).all()
        return [self._to_model(record) for record in records]

    def list_inflight_entries_by_infohash(self, infohash: str) -> list[CacheEntryModel]:
        statuses = [
            CacheEntryStatusEnum.QUEUED.value,
            CacheEntryStatusEnum.DOWNLOADING.value,
        ]
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(
                    CacheEntryRecord.infohash == normalize_infohash(infohash),
                    CacheEntryRecord.status.in_(statuses),
                )
            ).all()
        return [self._to_model(record) for record in records]

    def count_ready_or_optimizing_for_race_group(self, race_group: str) -> int:
        with self.db_manager.session() as session:
            query = select(func.count()).select_from(CacheEntryRecord).where(
                CacheEntryRecord.race_group == race_group,
                CacheEntryRecord.status.in_([
                    CacheEntryStatusEnum.OPTIMIZING.value,
                    CacheEntryStatusEnum.READY.value,
                ]),
            )
            return int(session.scalar(query) or 0)

    def _write_entry(self, cache_key: str, entry: CacheEntryModel) -> None:
        infohash, index = self.parse_cache_key(cache_key)
        try:
            self._save_entry(cache_key, infohash, index, entry)
        except IntegrityError as e:
            if entry.media_item_id is None or not is_foreign_key_violation(e):
                raise
            self.logger.warning(
                "Failed to save cache entry %s with media_item_id %s, retrying without media_item_id: %s",
                cache_key,
                entry.media_item_id,
                e,
            )
            self._save_entry(
                cache_key,
                infohash,
                index,
                entry.model_copy(update={"media_item_id": None}),
            )

    def _save_entry(self, cache_key: str, infohash: str, index: int, entry: CacheEntryModel) -> None:
        with self.db_manager.session() as session:
            record = session.get(CacheEntryRecord, cache_key)
            if record is None:
                record = CacheEntryRecord(cache_key=cache_key, infohash=infohash, cache_index=index)
                session.add(record)
            self._update_record(record, entry)

    def _entry_dir(self, infohash: str) -> Path:
        base_dir = self.base_dir.resolve()
        candidate = (base_dir / infohash).resolve()
        if candidate == base_dir or not candidate.is_relative_to(base_dir):
            raise ValueError(f"Invalid cache infohash: {infohash!r}")
        return candidate

    def get_media_path(self, cache_key: str) -> Path:
        infohash, index = self.parse_cache_key(cache_key)
        return self._media_path(infohash, index)

    def _media_path(self, infohash: str, index: int) -> Path:
        return self._entry_dir(infohash) / f"{index}.media"

    def _tmp_path(self, infohash: str, index: int) -> Path:
        return self._entry_dir(infohash) / f"{index}.part"

    def _tmp_dir(self, infohash: str, index: int) -> Path:
        return self._entry_dir(infohash) / f"tmp_{index}"

    def _prune_by_age(self) -> None:
        if self.max_age_days <= 0:
            return
        cutoff = time.time() - (self.max_age_days * 86400)
        with self.db_manager.session() as session:
            records = session.scalars(select(CacheEntryRecord)).all()
        for record in records:
            entry = self._to_model(record)
            timestamp = entry.last_accessed_at or entry.completed_at or entry.created_at
            if timestamp and timestamp < cutoff:
                cache_key = self.build_cache_key_from_parts(record.infohash, record.cache_index)
                self._delete_entry(cache_key, "expired")

    def _prune_by_size(self) -> None:
        if self.max_size_bytes <= 0:
            return
        entries: list[tuple[str, CacheEntryModel]] = []
        total_size = 0
        with self.db_manager.session() as session:
            records = session.scalars(select(CacheEntryRecord)).all()
        for record in records:
            entry = self._to_model(record)
            if entry.status != CacheEntryStatusEnum.READY:
                continue
            cache_key = self.build_cache_key_from_parts(record.infohash, record.cache_index)
            total_size += entry.size_bytes
            entries.append((cache_key, entry))

        if total_size <= self.max_size_bytes:
            return

        for cache_key, entry in sorted(entries, key=lambda item: item[1].last_accessed_at or 0):
            self._delete_entry(cache_key, "max_size")
            total_size -= entry.size_bytes
            if total_size <= self.max_size_bytes:
                return

    def _purge_entry_files(self, infohash: str, index: int) -> None:
        for path in (self._media_path(infohash, index), self._tmp_path(infohash, index)):
            if path.exists():
                path.unlink()
        tmp_dir = self._tmp_dir(infohash, index)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        chunks_dir = self._entry_dir(infohash) / f"chunks_{index}"
        if chunks_dir.exists():
            shutil.rmtree(chunks_dir, ignore_errors=True)
        parent = self._entry_dir(infohash)
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()

    def mark_deleted(self, cache_key: str, reason: str = "manual_deletion") -> CacheEntryModel:
        infohash, index = self.parse_cache_key(cache_key)
        self._purge_entry_files(infohash, index)
        entry = self.get_entry(cache_key)
        updated = entry.model_copy(
            update={
                "status": CacheEntryStatusEnum.DELETED,
                "file_path": str(self._media_path(infohash, index)),
                "tmp_path": str(self._tmp_path(infohash, index)),
                "downloaded_bytes": 0,
                "size_bytes": 0,
                "progress_percent": 0.0,
                "download_speed_bytes_per_second": None,
                "completed_at": None,
                "claimed_at": None,
                "claimed_by": None,
                "processing_expires_at": None,
                "last_error": reason,
            }
        )
        self._write_entry(cache_key, updated)
        self.logger.info("Marked cache entry %s as deleted (%s)", cache_key, reason)
        return updated

    def delete_entry(self, cache_key: str, reason: str = "manual") -> None:
        self._delete_entry(cache_key, reason)

    def _delete_entry(self, cache_key: str, reason: str) -> None:
        infohash, index = self.parse_cache_key(cache_key)
        with self.db_manager.session() as session:
            record = session.get(CacheEntryRecord, cache_key)
            if record is not None:
                session.delete(record)
        self._purge_entry_files(infohash, index)
        self.logger.info("Deleted cache entry %s (%s)", cache_key, reason)

    def summarize_entries_by_media(self) -> dict[int, dict[str, int]]:
        summary: dict[int, dict[str, int]] = {}
        with self.db_manager.session() as session:
            status_rows = session.execute(
                select(MediaItem.media_id, CacheEntryRecord.status, func.count(CacheEntryRecord.cache_key))
                .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                .where(CacheEntryRecord.status.in_(ACTIVE_CACHE_STATUSES))
                .group_by(MediaItem.media_id, CacheEntryRecord.status)
            ).all()
            cached_episode_rows = session.execute(
                select(MediaItem.media_id, func.count(func.distinct(CacheEntryRecord.media_item_id)))
                .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                .where(CacheEntryRecord.status == CacheEntryStatusEnum.READY)
                .group_by(MediaItem.media_id)
            ).all()
        for media_id, status, count in status_rows:
            stats = summary.setdefault(media_id, {"ready": 0, "downloading": 0, "cached_episodes": 0})
            if status == CacheEntryStatusEnum.READY:
                stats["ready"] += int(count or 0)
            else:
                stats["downloading"] += int(count or 0)
        for media_id, count in cached_episode_rows:
            stats = summary.setdefault(media_id, {"ready": 0, "downloading": 0, "cached_episodes": 0})
            stats["cached_episodes"] = int(count or 0)
        return summary

    def _resolve_content_id(self, media_item_id: int | None) -> str | None:
        if not media_item_id:
            return None
        try:
            with self.db_manager.session() as session:
                item = session.get(MediaItem, media_item_id)
                if item is not None:
                    media = session.get(Media, item.media_id)
                    if media and media.imdb_id:
                        if item.season is not None and item.episode is not None:
                            return f"{media.imdb_id}:{item.season}:{item.episode}"
                        return media.imdb_id
        except Exception:
            pass
        return None

    def _to_model(self, record: CacheEntryRecord) -> CacheEntryModel:
        content_id = self._resolve_content_id(record.media_item_id) or getattr(record, "content_id", None)
        return CacheEntryModel(
            cache_key=record.cache_key,
            infohash=record.infohash,
            cache_index=record.cache_index,
            status=record.status,
            title=record.title,
            source_link=record.source_link,
            poster=record.poster,
            category=record.category,
            file_path=record.file_path,
            tmp_path=record.tmp_path,
            created_at=record.created_at,
            last_accessed_at=record.last_accessed_at,
            completed_at=record.completed_at,
            size_bytes=record.size_bytes,
            downloaded_bytes=record.downloaded_bytes,
            expected_bytes=record.expected_bytes,
            progress_percent=record.progress_percent,
            download_speed_bytes_per_second=record.download_speed_bytes_per_second,
            last_progress_at=record.last_progress_at,
            priority=record.priority or 100,
            attempt=record.attempt,
            max_attempts=record.max_attempts or 3,
            trigger=record.trigger,
            content_type=record.content_type,
            content_id=content_id,
            media_item_id=record.media_item_id,
            available_at=record.available_at,
            claimed_at=record.claimed_at,
            claimed_by=record.claimed_by,
            processing_expires_at=record.processing_expires_at,
            last_error=record.last_error,
            qb_file_index=record.qb_file_index,
            qb_rel_path=record.qb_rel_path,
            qb_owner=QbittorrentOwnershipEnum(record.qb_owner) if record.qb_owner else None,
            qb_raised_priority=bool(record.qb_raised_priority),
            race_group=record.race_group,
            source_filename=record.source_filename,
            source_video_size=record.source_video_size,
        )

    def _update_record(self, record: CacheEntryRecord, entry: CacheEntryModel) -> None:
        record.status = entry.status
        record.title = entry.title
        record.source_link = entry.source_link
        record.poster = entry.poster
        record.category = entry.category
        record.file_path = entry.file_path
        record.tmp_path = entry.tmp_path
        record.created_at = entry.created_at
        record.last_accessed_at = entry.last_accessed_at
        record.completed_at = entry.completed_at
        record.size_bytes = entry.size_bytes
        record.downloaded_bytes = entry.downloaded_bytes
        record.expected_bytes = entry.expected_bytes
        record.progress_percent = entry.progress_percent
        record.download_speed_bytes_per_second = entry.download_speed_bytes_per_second
        record.last_progress_at = entry.last_progress_at
        record.priority = entry.priority
        record.attempt = entry.attempt
        record.max_attempts = entry.max_attempts
        record.trigger = entry.trigger
        record.content_type = entry.content_type
        if hasattr(entry, "content_id"):
            record.content_id = entry.content_id
        record.media_item_id = entry.media_item_id
        record.available_at = entry.available_at
        record.claimed_at = entry.claimed_at
        record.claimed_by = entry.claimed_by
        record.processing_expires_at = entry.processing_expires_at
        record.last_error = entry.last_error
        record.qb_file_index = entry.qb_file_index
        record.qb_rel_path = entry.qb_rel_path
        record.qb_owner = entry.qb_owner.value if entry.qb_owner else None
        record.qb_raised_priority = bool(entry.qb_raised_priority)
        record.race_group = entry.race_group
        record.source_filename = entry.source_filename
        record.source_video_size = entry.source_video_size

    def get_ready_entry_by_content(self, infohash: str, content_id: str | None) -> CacheEntryModel | None:
        if not content_id:
            return None
        normalized = normalize_infohash(infohash)
        if not normalized:
            return None
        with self.db_manager.session() as session:
            if isinstance(content_id, int) or (isinstance(content_id, str) and content_id.isdigit()):
                query = (
                    select(CacheEntryRecord)
                    .where(
                        CacheEntryRecord.infohash == normalized,
                        CacheEntryRecord.media_item_id == int(content_id),
                        CacheEntryRecord.status == CacheEntryStatusEnum.READY,
                    )
                )
                records = session.scalars(query).all()
            else:
                imdb_id, _, season, episode, _ = parse_content_id(str(content_id))
                query = (
                    select(CacheEntryRecord)
                    .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                    .join(Media, MediaItem.media_id == Media.id)
                    .where(
                        CacheEntryRecord.infohash == normalized,
                        Media.imdb_id == imdb_id,
                        CacheEntryRecord.status == CacheEntryStatusEnum.READY,
                    )
                )
                if season is not None and episode is not None:
                    query = query.where(MediaItem.season == season, MediaItem.episode == episode)
                records = session.scalars(query).all()

        for r in records:
            if Path(r.file_path).exists():
                return self._to_model(r)
        return None

    def is_content_ready(self, infohash: str, content_id: str | None) -> bool:
        return self.get_ready_entry_by_content(infohash, content_id) is not None

    def get_ready_entries_by_content(self, content_id: str | int | None) -> list[CacheEntryModel]:
        if not content_id:
            return []
        with self.db_manager.session() as session:
            if isinstance(content_id, int) or (isinstance(content_id, str) and content_id.isdigit()):
                query = (
                    select(CacheEntryRecord)
                    .where(
                        CacheEntryRecord.media_item_id == int(content_id),
                        CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
                    )
                    .order_by(
                        CacheEntryRecord.last_accessed_at.desc(),
                        CacheEntryRecord.completed_at.desc(),
                        CacheEntryRecord.created_at.desc(),
                    )
                )
                records = session.scalars(query).all()
            else:
                imdb_id, _, season, episode, _ = parse_content_id(str(content_id))
                query = (
                    select(CacheEntryRecord)
                    .join(MediaItem, CacheEntryRecord.media_item_id == MediaItem.id)
                    .join(Media, MediaItem.media_id == Media.id)
                    .where(
                        Media.imdb_id == imdb_id,
                        CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
                    )
                )
                if season is not None and episode is not None:
                    query = query.where(MediaItem.season == season, MediaItem.episode == episode)
                query = query.order_by(
                    CacheEntryRecord.last_accessed_at.desc(),
                    CacheEntryRecord.completed_at.desc(),
                    CacheEntryRecord.created_at.desc(),
                )
                records = session.scalars(query).all()

        ready_entries: list[CacheEntryModel] = []
        for r in records:
            if Path(r.file_path).exists():
                ready_entries.append(self._to_model(r))
        return ready_entries



