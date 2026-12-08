import asyncio
from collections import deque
import logging
import os
import signal
import socket
import time
from typing import Any

from celery import shared_task
import httpx
from injector import inject

from stremio_http_proxy.client.torrserver_client import TorrServerClient
from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.task.abstract_task import AbstractTask

logger = logging.getLogger(__name__)


class DownloadMediaTask(AbstractTask):
    task_name = "stremio_http_proxy.task.download_media_task"
    name = "download_media"

    DOWNLOAD_LOCK_KEY_PREFIX = "download:lock"
    DOWNLOAD_LOCK_EXTRA_TTL_SECONDS = 600

    @inject
    def __init__(
        self,
        torrserver_client: TorrServerClient,
        cache_manager: CacheManager,
        logger_factory: LoggerFactory,
        connect_timeout_seconds: int = 20,
        no_progress_timeout_seconds: int = 30,
        min_progress_bytes: int = 524288,
        min_progress_window_seconds: int = 60,
        max_total_seconds: int = 7200,
        progress_log_interval_seconds: int = 5,
        prefetch_min_progress_bytes: int = 1048576,
        next_episode_prefetch_service: Any = None,
        redis_cache_manager: RedisCacheManager | None = None,
    ):
        self.torrserver_client = torrserver_client
        self.cache_manager = cache_manager
        self.logger = logger_factory.get_logger("stremio_http_proxy.download_task", "download_worker.log")
        self.progress_logger = logger_factory.get_logger("stremio_http_proxy.download_progress", "download_progress.log")
        self.worker_id = socket.gethostname()
        self.connect_timeout_seconds = connect_timeout_seconds
        self.no_progress_timeout_seconds = no_progress_timeout_seconds
        self.min_progress_bytes = min_progress_bytes
        self.min_progress_window_seconds = min_progress_window_seconds
        self.max_total_seconds = max_total_seconds
        self.progress_log_interval_seconds = progress_log_interval_seconds
        self.prefetch_min_progress_bytes = prefetch_min_progress_bytes
        self.next_episode_prefetch_service = next_episode_prefetch_service
        self.redis_cache_manager = redis_cache_manager

    def run(self, *args: Any, **kwargs: Any) -> bool:
        cache_key = args[0] if args else kwargs.get("cache_key")
        if not cache_key:
            self.logger.warning("DownloadMediaTask invoked without cache_key")
            return False
        return asyncio.run(self.execute(cache_key))

    async def execute(self, cache_key: str) -> bool:
        if self.cache_manager.is_ready(cache_key):
            self.logger.info("Cache entry %s already ready, skipping download", cache_key)
            return True

        entry = self.cache_manager.get_entry(cache_key)
        if not entry or not entry.source_link:
            self.logger.warning("Cache entry %s has no source_link", cache_key)
            return False

        if entry.status == CacheEntryStatusEnum.OPTIMIZING:
            self.logger.info("Cache entry %s is being optimized, skipping duplicate download", cache_key)
            return True

        # Duplicate Celery deliveries (playback bursts, retries) must not run
        # concurrently on the same cache key: they share the same .part path
        # and would corrupt each other's output.
        lock_key = f"{self.DOWNLOAD_LOCK_KEY_PREFIX}:{cache_key}"
        if self.redis_cache_manager is not None:
            lock_ttl = self.max_total_seconds + self.DOWNLOAD_LOCK_EXTRA_TTL_SECONDS
            if not await self.redis_cache_manager.set_if_absent(lock_key, "1", lock_ttl):
                self.logger.info("Download for %s already in progress, skipping duplicate task", cache_key)
                return True
            try:
                return await self._execute_locked(cache_key, entry)
            finally:
                await self.redis_cache_manager.delete(lock_key)

        return await self._execute_locked(cache_key, entry)

    async def _execute_locked(self, cache_key: str, entry: Any) -> bool:
        # The entry may have changed while this task was waiting for the lock.
        if self.cache_manager.is_ready(cache_key):
            self.logger.info("Cache entry %s became ready before download start, skipping", cache_key)
            return True
        fresh_entry = self.cache_manager.get_entry(cache_key)
        if fresh_entry is not None:
            entry = fresh_entry
        if entry.status == CacheEntryStatusEnum.OPTIMIZING:
            self.logger.info("Cache entry %s is being optimized, skipping duplicate download", cache_key)
            return True

        link = entry.source_link
        attempt = (entry.attempt or 0) + 1
        self.cache_manager.mark_downloading(cache_key, attempt=attempt)
        self.logger.info("Starting download for %s (attempt %d): %s", cache_key, attempt, link)

        try:
            self.cache_manager.prune()
            if ".m3u8" in link:
                await self._download_hls(cache_key, link)
            elif link.startswith(("http://", "https://")):
                await self._download_http(cache_key, link)
            else:
                await self._download_torrent(cache_key, entry)

            size_bytes = self.cache_manager.finalize_download(cache_key)
            self._on_download_completed(cache_key, size_bytes)
            return True
        except Exception as exc:
            self.logger.exception("Download failed for %s: %s", cache_key, exc)
            self.cache_manager.cleanup_partial(cache_key)
            self.cache_manager.mark_failed(cache_key, str(exc), attempt)
            if self.next_episode_prefetch_service and getattr(entry, "content_id", None):
                try:
                    await self.next_episode_prefetch_service.on_download_failed(
                        entry.content_type, entry.content_id, entry.category
                    )
                except Exception:
                    self.logger.exception("Error triggering fallback for cache_key %s", cache_key)
            raise

    def _terminate_process_group(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass

    async def _download_hls(self, cache_key: str, url: str) -> None:
        work_dir = self.cache_manager.prepare_download_dir(cache_key)
        output_template = str(work_dir / "stream.%(ext)s")

        cmd = [
            "yt-dlp",
            "--downloader-args",
            "ffmpeg_i:-allowed_extensions ALL -allowed_segment_extensions ALL -extension_picky 0",
            "--no-part",
            "--concurrent-fragments",
            "1",
            "--all-formats",
            "-f",
            "bestvideo+all[vcodec=none]/best",
            "--merge-output-format",
            "mkv",
            "-o",
            output_template,
            url,
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise RuntimeError("yt-dlp binary not found in PATH")

        stderr_lines: deque[str] = deque(maxlen=100)

        async def _drain_stderr() -> None:
            if not proc.stderr:
                return
            try:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    decoded = line.decode(errors="replace").strip()
                    if decoded:
                        stderr_lines.append(decoded)
            except Exception:
                pass

        drain_task = asyncio.create_task(_drain_stderr())

        downloaded_bytes = 0
        started_at = time.time()
        window_started_at = started_at
        bytes_at_window_start = 0
        last_progress_log_at = started_at

        try:
            while True:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=float(min(self.progress_log_interval_seconds, 2)))
                    break
                except asyncio.TimeoutError:
                    pass

                now = time.time()
                downloaded_bytes = self.cache_manager.get_download_size(cache_key)
                elapsed_seconds = max(now - started_at, 0.001)
                speed_bytes_per_second = downloaded_bytes / elapsed_seconds

                if now - started_at > self.max_total_seconds:
                    self._terminate_process_group(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    raise TimeoutError("HLS download exceeded maximum duration")

                if now - window_started_at >= self.min_progress_window_seconds:
                    if downloaded_bytes - bytes_at_window_start < self.min_progress_bytes:
                        self._terminate_process_group(proc)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=5.0)
                        except asyncio.TimeoutError:
                            pass
                        raise TimeoutError("HLS download progress stayed below threshold")
                    window_started_at = now
                    bytes_at_window_start = downloaded_bytes

                if now - last_progress_log_at >= self.progress_log_interval_seconds:
                    self.cache_manager.mark_progress(
                        cache_key,
                        downloaded_bytes,
                        None,
                        None,
                        speed_bytes_per_second,
                    )
                    self.progress_logger.info(
                        "cache_key=%s downloaded_mb=%.2f speed_mbps=%.2f elapsed_s=%.0f",
                        cache_key,
                        downloaded_bytes / (1024 * 1024),
                        speed_bytes_per_second / (1024 * 1024),
                        elapsed_seconds,
                    )
                    last_progress_log_at = now

            try:
                await asyncio.wait_for(drain_task, timeout=5.0)
            except asyncio.TimeoutError:
                drain_task.cancel()
        except Exception:
            self._terminate_process_group(proc)
            drain_task.cancel()
            raise

        if proc.returncode != 0:
            error_msg = "\n".join(stderr_lines).strip()
            raise RuntimeError(f"yt-dlp exited with code {proc.returncode}: {error_msg}")

        downloaded_bytes = self.cache_manager.get_download_size(cache_key)
        min_size_bytes = self.cache_manager.get_min_cache_size()
        if downloaded_bytes < min_size_bytes:
            raise RuntimeError(
                f"Download rifiutato: il file è troppo piccolo ({downloaded_bytes} byte). "
                f"Soglia minima: {min_size_bytes} byte."
            )

        self.cache_manager.mark_progress(
            cache_key,
            downloaded_bytes,
            downloaded_bytes,
            100.0,
            downloaded_bytes / max(time.time() - started_at, 0.001),
        )

    async def _download_http(self, cache_key: str, url: str, auth: httpx.Auth | tuple[str, str] | None = None) -> None:
        tmp_path = self.cache_manager.prepare_download_path(cache_key)
        downloaded_bytes = 0
        started_at = time.time()
        last_progress_log_at = started_at
        window_started_at = started_at
        bytes_at_window_start = 0

        timeout = httpx.Timeout(
            connect=self.connect_timeout_seconds,
            read=self.connect_timeout_seconds,
            write=30.0,
            pool=30.0,
        )
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, auth=auth) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                content_len = response.headers.get("content-length")
                expected_bytes = int(content_len) if content_len and content_len.isdigit() else None

                with tmp_path.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        handle.write(chunk)
                        downloaded_bytes += len(chunk)
                        now = time.time()

                        if now - started_at > self.max_total_seconds:
                            raise TimeoutError("HTTP download exceeded maximum duration")

                        if now - window_started_at >= self.min_progress_window_seconds:
                            if downloaded_bytes - bytes_at_window_start < self.min_progress_bytes:
                                raise TimeoutError("HTTP download progress stayed below threshold")
                            window_started_at = now
                            bytes_at_window_start = downloaded_bytes

                        if now - last_progress_log_at >= self.progress_log_interval_seconds:
                            elapsed_seconds = max(now - started_at, 0.001)
                            speed = downloaded_bytes / elapsed_seconds
                            pct = round(min((downloaded_bytes / expected_bytes) * 100, 100), 2) if expected_bytes else None
                            self.cache_manager.mark_progress(cache_key, downloaded_bytes, expected_bytes, pct, speed)
                            last_progress_log_at = now

        if expected_bytes is not None and downloaded_bytes < expected_bytes:
            raise RuntimeError(
                f"Download HTTP incompleto: {downloaded_bytes} byte su {expected_bytes} attesi."
            )

        min_size_bytes = self.cache_manager.get_min_cache_size()
        if downloaded_bytes < min_size_bytes:
            raise RuntimeError(f"HTTP download troppo piccolo ({downloaded_bytes} byte). Soglia minima: {min_size_bytes} byte.")

        self.cache_manager.mark_progress(
            cache_key,
            downloaded_bytes,
            downloaded_bytes,
            100.0,
            downloaded_bytes / max(time.time() - started_at, 0.001),
        )

    async def _download_torrent(self, cache_key: str, entry: Any) -> None:
        download_url = self.torrserver_client.build_download_url(
            link=entry.source_link,
            title=entry.title,
            poster=entry.poster,
            category=entry.category,
            index=entry.cache_index,
        )
        await self._download_http(cache_key, download_url, auth=self.torrserver_client.auth)

    def _on_download_completed(self, cache_key: str, size_bytes: int) -> None:
        self.cache_manager.mark_optimizing(cache_key, size_bytes)
        try:
            from stremio_http_proxy.task.optimize_media_task import optimize_media_task
            optimize_media_task.apply_async(args=[cache_key], queue="transcode")
            self.logger.info("Enqueued optimize_media_task for %s", cache_key)
        except Exception as e:
            self.logger.warning("Failed to dispatch optimize_media_task for %s: %s; falling back to ready", cache_key, e)
            self.cache_manager.mark_ready(cache_key, size_bytes)


@shared_task(name="stremio_http_proxy.task.download_media_task", bind=True, max_retries=None)
def download_media_task(self, cache_key: str):
    from stremio_http_proxy.container.default_container import DefaultContainer

    container = DefaultContainer.getInstance()
    try:
        task: DownloadMediaTask = container.get(DownloadMediaTask)
        return task.run(cache_key)
    except Exception as exc:
        entry = None
        try:
            entry = container.get(CacheManager).get_entry(cache_key)
        except Exception:
            logger.exception("Unable to read cache entry %s while deciding on retry", cache_key)
        if not _should_retry(entry):
            logger.warning("Download %s failed (attempt %s/%s), not retrying: %s",
                           cache_key,
                           getattr(entry, "attempt", None),
                           getattr(entry, "max_attempts", None),
                           exc)
            return False
        raise self.retry(exc=exc, countdown=60)


def _should_retry(entry: Any, default_max_attempts: int | None = None) -> bool:
    """Decide whether a failed download should be retried.

    The attempt counter is stored on the cache entry by DownloadMediaTask, so the
    configured DOWNLOAD_MAX_ATTEMPTS is honoured across worker restarts. If the
    entry cannot be read there is no reliable budget left, so retrying is skipped.
    """
    if entry is None:
        return False
    max_attempts = int(getattr(entry, "max_attempts", None) or default_max_attempts
                       or os.environ.get("DOWNLOAD_MAX_ATTEMPTS", "3"))
    attempt = int(getattr(entry, "attempt", 0) or 0)
    return attempt < max_attempts
