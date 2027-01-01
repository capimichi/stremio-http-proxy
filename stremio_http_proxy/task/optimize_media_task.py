import asyncio
import json
import os
from pathlib import Path
from typing import Any
from celery import shared_task
from injector import inject

from stremio_http_proxy.enum.optimize_media_target_enum import OptimizeMediaTargetEnum
from stremio_http_proxy.helper.media_type_helper import detect_media_type
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.manager.redis_cache_manager import RedisCacheManager
from stremio_http_proxy.task.abstract_task import AbstractTask
from stremio_http_proxy.task_names import OPTIMIZE_MEDIA_TASK


COMPATIBLE_EXTENSIONS = {"mp4", "mkv", "webm"}


class OptimizeMediaTask(AbstractTask):
    task_name = OPTIMIZE_MEDIA_TASK
    name = "optimize_media"

    OPTIMIZE_LOCK_KEY_PREFIX = "optimize:lock"
    OPTIMIZE_LOCK_TTL_SECONDS = 10800
    MIN_PACKET_RATIO = 0.8

    @inject
    def __init__(
        self,
        cache_manager: CacheManager,
        logger_factory: LoggerFactory,
        optimize_media_enabled: bool = True,
        optimize_media_target: OptimizeMediaTargetEnum = OptimizeMediaTargetEnum.COMPATIBLE,
        gpu_enabled: bool = True,
        vaapi_device: str = "/dev/dri/renderD128",
        preset: str = "ultrafast",
        redis_cache_manager: RedisCacheManager | None = None,
    ):
        self.cache_manager = cache_manager
        self.logger = logger_factory.get_logger("stremio_http_proxy.optimize_media", "optimize_media.log")
        self.optimize_media_enabled = optimize_media_enabled
        self.optimize_media_target = optimize_media_target
        self.gpu_enabled = gpu_enabled
        self.vaapi_device = vaapi_device
        self.preset = preset
        self.redis_cache_manager = redis_cache_manager

    async def run(self, arguments: dict[str, Any] | str | None = None, *args: Any, **kwargs: Any) -> bool:
        cache_key = None
        if isinstance(arguments, str):
            cache_key = arguments
        elif isinstance(arguments, dict):
            cache_key = arguments.get("cache_key")
        elif args:
            cache_key = args[0]
        elif kwargs.get("cache_key"):
            cache_key = kwargs.get("cache_key")

        if not cache_key:
            self.logger.warning("OptimizeMediaTask called without cache_key")
            return True

        entry = self.cache_manager.get_entry(cache_key)
        if entry is None:
            self.logger.warning("Cache entry %s not found for optimization", cache_key)
            return True

        status_val = getattr(entry.status, "value", entry.status)
        if status_val not in ("optimizing", "ready"):
            self.logger.info("Cache entry %s status is %s (neither optimizing nor ready), skipping optimization", cache_key, status_val)
            return True

        # Only one optimization may run per cache key: duplicate Celery
        # deliveries share the same .opt temp path and would corrupt it.
        lock_key = f"{self.OPTIMIZE_LOCK_KEY_PREFIX}:{cache_key}"
        if self.redis_cache_manager is not None:
            if not await self.redis_cache_manager.set_if_absent(
                lock_key, "1", self.OPTIMIZE_LOCK_TTL_SECONDS
            ):
                self.logger.info("Optimization for %s already in progress, skipping duplicate task", cache_key)
                return True
            try:
                return await self._run_locked(cache_key, entry)
            finally:
                await self.redis_cache_manager.delete(lock_key)

        return await self._run_locked(cache_key, entry)

    async def _run_locked(self, cache_key: str, entry: Any) -> bool:
        media_path = self.cache_manager.get_media_path(cache_key)
        if not media_path.exists():
            self.logger.warning("Media file %s does not exist on disk", media_path)
            return True

        orig_size = media_path.stat().st_size

        if not self.optimize_media_enabled or self.optimize_media_target == OptimizeMediaTargetEnum.NONE:
            if not await self._is_media_healthy(media_path):
                self._mark_integrity_failed(cache_key, entry, "downloaded media")
                return False
            self.logger.info("Optimization is disabled via config, marking %s ready (%s bytes)", cache_key, orig_size)
            self.cache_manager.mark_ready(cache_key, orig_size)
            return True

        if self.optimize_media_target == OptimizeMediaTargetEnum.COMPATIBLE:
            return await self._run_compatible_optimization(cache_key, entry, media_path, orig_size)

        return await self._run_web_ready_optimization(cache_key, entry, media_path, orig_size)

    async def _is_media_healthy(self, media_path: Path) -> bool:
        # Cheap demux-only integrity check: if the file has far fewer packets
        # than its duration implies, it was truncated or corrupted while being
        # downloaded/remuxed and must not be served.
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-count_packets",
            "-show_entries",
            "stream=codec_type,avg_frame_rate,r_frame_rate,nb_read_packets,duration:format=duration",
            "-of", "json",
            str(media_path),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
        except Exception as e:
            self.logger.warning("Integrity probe failed for %s: %s", media_path, e)
            return False

        if proc.returncode != 0:
            self.logger.warning(
                "Integrity probe could not read %s: %s",
                media_path,
                stderr.decode("utf-8", errors="ignore")[-300:],
            )
            return False

        try:
            probe_data = json.loads(stdout.decode("utf-8", errors="ignore"))
        except Exception:
            return False

        streams = probe_data.get("streams") or []
        if not streams:
            return True

        video = streams[0]
        packets = self._to_float(video.get("nb_read_packets"))
        duration = (
            self._to_float((probe_data.get("format") or {}).get("duration"))
            or self._to_float(video.get("duration"))
        )
        fps = self._parse_frame_rate(video.get("avg_frame_rate")) or self._parse_frame_rate(video.get("r_frame_rate"))
        if packets is None or not duration or not fps:
            return True

        expected = duration * fps
        if expected > 0 and packets < expected * self.MIN_PACKET_RATIO:
            self.logger.warning(
                "Media %s failed integrity check: %s video packets, expected about %s",
                media_path,
                int(packets),
                int(expected),
            )
            return False
        return True

    @staticmethod
    def _to_float(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_frame_rate(value: Any) -> float | None:
        if not isinstance(value, str):
            return None
        numerator, separator, denominator = value.partition("/")
        if not separator:
            return OptimizeMediaTask._to_float(value)
        try:
            num = float(numerator)
            den = float(denominator)
        except (TypeError, ValueError):
            return None
        if den == 0:
            return None
        return num / den

    def _mark_integrity_failed(self, cache_key: str, entry: Any, source: str) -> None:
        attempt = (getattr(entry, "attempt", 0) or 0) + 1
        self.cache_manager.mark_failed(
            cache_key,
            f"Integrità del media non valida ({source}): download incompleto o corrotto",
            attempt,
        )

    async def _probe_media(self, media_path: Path) -> dict | None:
        cmd = [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0 and stdout:
                return json.loads(stdout.decode("utf-8", errors="ignore"))
        except Exception as e:
            self.logger.warning("ffprobe failed on %s: %s", media_path, e)
        return None

    def _is_vaapi_available(self) -> bool:
        if not self.gpu_enabled or not self.vaapi_device:
            return False
        try:
            dev = Path(self.vaapi_device)
            return dev.exists() and os.access(dev, os.R_OK | os.W_OK)
        except Exception:
            return False

    def _analyze_streams(self, probe_data: dict | None, ext: str) -> tuple[bool, bool, bool]:
        """
        Returns:
            (is_already_fully_web_ready, is_video_web_ready, is_audio_web_ready)
        """
        if not probe_data:
            return False, False, False

        streams = probe_data.get("streams", [])
        video_streams = [
            s
            for s in streams
            if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
        ]
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

        is_video_web_ready = False
        if video_streams:
            v0 = video_streams[0]
            v_codec = (v0.get("codec_name") or "").lower()
            v_pix_fmt = (v0.get("pix_fmt") or "").lower()
            if v_codec == "h264" and v_pix_fmt in ("yuv420p", "yuvj420p"):
                is_video_web_ready = True

        is_audio_web_ready = True
        if not audio_streams:
            is_audio_web_ready = True
        else:
            for a in audio_streams:
                a_codec = (a.get("codec_name") or "").lower()
                a_channels = a.get("channels", 2)
                if not (a_codec in ("aac", "mp3") and a_channels <= 2):
                    is_audio_web_ready = False
                    break

        is_already_fully_web_ready = (
            ext.lower() == "mp4" and is_video_web_ready and is_audio_web_ready
        )
        return is_already_fully_web_ready, is_video_web_ready, is_audio_web_ready

    async def _run_web_ready_optimization(self, cache_key: str, entry: Any, media_path: Path, orig_size: int) -> bool:
        _, ext = detect_media_type(media_path)
        probe_data = await self._probe_media(media_path)
        is_fully_ready, is_video_ready, is_audio_ready = self._analyze_streams(probe_data, ext)

        if is_fully_ready:
            if not await self._is_media_healthy(media_path):
                self._mark_integrity_failed(cache_key, entry, "downloaded media")
                return False
            self.cache_manager.mark_ready(cache_key, orig_size)
            self.logger.info("Media %s is already web-ready MP4 (size: %s bytes)", cache_key, orig_size)
            return True

        self.logger.info(
            "Optimizing media %s to web-ready MP4 (video_ready=%s, audio_ready=%s, ext=%s)...",
            cache_key, is_video_ready, is_audio_ready, ext,
        )

        temp_mp4_path = media_path.with_suffix(".opt.mp4")

        use_gpu = self._is_vaapi_available() and not is_video_ready
        cmd = self._build_ffmpeg_cmd(
            media_path,
            temp_mp4_path,
            is_video_ready=is_video_ready,
            is_audio_ready=is_audio_ready,
            use_gpu=use_gpu,
        )

        success = await self._run_ffmpeg(cmd)
        if not success and use_gpu:
            self.logger.warning("GPU web-ready optimization failed for %s, falling back to CPU transcode...", cache_key)
            cmd_cpu = self._build_ffmpeg_cmd(
                media_path,
                temp_mp4_path,
                is_video_ready=is_video_ready,
                is_audio_ready=is_audio_ready,
                use_gpu=False,
            )
            success = await self._run_ffmpeg(cmd_cpu)

        if success and temp_mp4_path.exists() and temp_mp4_path.stat().st_size > 0:
            return await self._finalize_optimized(
                cache_key, entry, media_path, temp_mp4_path, orig_size, "web-ready MP4"
            )

        if temp_mp4_path.exists():
            temp_mp4_path.unlink(missing_ok=True)
        return await self._keep_original_or_fail(cache_key, entry, media_path, orig_size)

    def _build_ffmpeg_cmd(
        self,
        src: Path,
        dest: Path,
        is_video_ready: bool,
        is_audio_ready: bool,
        use_gpu: bool,
    ) -> list[str]:
        cmd = ["ffmpeg", "-y"]
        if use_gpu:
            cmd.extend([
                "-hwaccel", "vaapi",
                "-hwaccel_device", self.vaapi_device,
                "-hwaccel_output_format", "vaapi",
            ])

        cmd.extend(["-i", str(src)])
        cmd.extend(["-map", "0:v:0", "-map", "0:a?", "-sn"])

        if is_video_ready:
            cmd.extend(["-c:v", "copy"])
        elif use_gpu:
            cmd.extend([
                "-vf", "scale_vaapi=format=nv12",
                "-c:v", "h264_vaapi",
                "-low_power", "1",
                "-quality", "7",
                "-qp", "28",
                "-async_depth", "4",
                "-b_depth", "1",
            ])
        else:
            cmd.extend([
                "-c:v", "libx264",
                "-preset", self.preset,
                "-crf", "28",
                "-pix_fmt", "yuv420p",
            ])

        if is_audio_ready:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-ac", "2", "-b:a", "128k"])

        cmd.extend(["-movflags", "+faststart", str(dest)])
        return cmd

    async def _run_compatible_optimization(self, cache_key: str, entry: Any, media_path: Path, orig_size: int) -> bool:
        self.logger.info("Starting compatible MKV optimization for %s...", cache_key)
        temp_mkv_path = media_path.with_suffix(".opt.mkv")

        # Phase 1: Fast remux (stream copy) with cues to front
        success = await self._remux_compatible(media_path, temp_mkv_path)
        if not success:
            self.logger.warning("Fast remux failed for %s, attempting audio transcode fallback...", cache_key)
            success = await self._transcode_audio_fallback(media_path, temp_mkv_path)

        if not success:
            self.logger.warning("Audio fallback failed for %s, attempting full video transcode fallback...", cache_key)
            success = await self._transcode_full_fallback(media_path, temp_mkv_path)

        if success and temp_mkv_path.exists() and temp_mkv_path.stat().st_size > 0:
            return await self._finalize_optimized(
                cache_key, entry, media_path, temp_mkv_path, orig_size, "compatible MKV"
            )

        if temp_mkv_path.exists():
            temp_mkv_path.unlink(missing_ok=True)
        return await self._keep_original_or_fail(cache_key, entry, media_path, orig_size)

    async def _remux_compatible(self, src: Path, dest: Path) -> bool:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-map", "0",
            "-c", "copy",
            "-cues_to_front", "true",
            "-f", "matroska",
            str(dest),
        ]
        return await self._run_ffmpeg(cmd)

    async def _transcode_audio_fallback(self, src: Path, dest: Path) -> bool:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-map", "0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-c:s", "copy",
            "-cues_to_front", "true",
            "-f", "matroska",
            str(dest),
        ]
        return await self._run_ffmpeg(cmd)

    async def _transcode_full_fallback(self, src: Path, dest: Path) -> bool:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-map", "0",
            "-c:v", "libx264",
            "-preset", self.preset,
            "-crf", "22",
            "-c:a", "aac",
            "-c:s", "copy",
            "-cues_to_front", "true",
            "-f", "matroska",
            str(dest),
        ]
        return await self._run_ffmpeg(cmd)

    async def _finalize_optimized(
        self,
        cache_key: str,
        entry: Any,
        media_path: Path,
        temp_path: Path,
        orig_size: int,
        label: str,
    ) -> bool:
        if not await self._is_media_healthy(temp_path):
            self.logger.error("Optimized media %s failed integrity validation", cache_key)
            temp_path.unlink(missing_ok=True)
            if await self._is_media_healthy(media_path):
                self.cache_manager.mark_ready(cache_key, orig_size)
                self.logger.error("Kept original media for %s after invalid optimization output", cache_key)
            else:
                self._mark_integrity_failed(cache_key, entry, "optimized output and original")
            return False

        temp_path.replace(media_path)
        try:
            media_path.chmod(0o666)
        except Exception:
            pass
        new_size = media_path.stat().st_size
        self.cache_manager.mark_ready(cache_key, new_size)
        self.logger.info("Media %s successfully optimized to %s (size: %s bytes)", cache_key, label, new_size)
        return True

    async def _keep_original_or_fail(
        self,
        cache_key: str,
        entry: Any,
        media_path: Path,
        orig_size: int,
    ) -> bool:
        if await self._is_media_healthy(media_path):
            self.cache_manager.mark_ready(cache_key, orig_size)
            self.logger.error("Failed to optimize media %s; original file preserved and marked ready", cache_key)
        else:
            self._mark_integrity_failed(cache_key, entry, "original")
        return False

    async def _run_ffmpeg(self, cmd: list[str]) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode == 0:
                return True
            self.logger.debug("FFmpeg exited with %s: %s", proc.returncode, stderr.decode("utf-8", errors="ignore")[-400:])
            return False
        except Exception as e:
            self.logger.exception("Exception running ffmpeg command: %s", e)
            return False


@shared_task(name=OPTIMIZE_MEDIA_TASK, bind=True, max_retries=2)
def optimize_media_task(self, cache_key: str):
    from stremio_http_proxy.container.default_container import DefaultContainer

    container = DefaultContainer.getInstance()
    try:
        task: OptimizeMediaTask = container.get(OptimizeMediaTask)
        return asyncio.run(task.run(cache_key))
    except Exception as exc:
        raise self.retry(exc=exc, countdown=30)

