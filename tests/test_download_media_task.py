import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.model.cache_entry import CacheEntry
from stremio_http_proxy.task.download_media_task import DownloadMediaTask, _should_retry


@pytest.fixture
def fake_logger_factory():
    logger_factory = MagicMock()
    logger = MagicMock()
    logger_factory.get_logger.return_value = logger
    return logger_factory


def test_download_media_task_skips_if_already_ready(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = True

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory)
    result = task.run("hash123:1")

    assert result is True
    assert not torrserver_client.build_download_url.called


def test_download_media_task_skips_if_no_source_link(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    cache_manager.get_entry.return_value = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link=None,
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory)
    result = task.run("hash123:1")

    assert result is False


@pytest.mark.asyncio
async def test_download_media_task_dispatches_hls_ffmpeg(fake_logger_factory, tmp_path):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    cache_manager.get_entry.return_value = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="https://upstream.example/stream.m3u8",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.finalize_download.return_value = 10485760

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory)
    task._download_hls = AsyncMock()
    task._on_download_completed = MagicMock()

    result = await task.execute("hash123:1")

    assert result is True
    task._download_hls.assert_called_once_with("hash123:1", "https://upstream.example/stream.m3u8")
    cache_manager.finalize_download.assert_called_once_with("hash123:1")
    task._on_download_completed.assert_called_once_with("hash123:1", 10485760)


@pytest.mark.asyncio
async def test_download_media_task_download_hls_command(fake_logger_factory, tmp_path):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.prepare_download_dir.return_value = tmp_path
    cache_manager.get_download_size.return_value = 200
    cache_manager.get_min_cache_size.return_value = 100

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory)

    async def fake_wait():
        return 0

    mock_proc = MagicMock()
    mock_proc.pid = 12345
    mock_proc.wait = AsyncMock(side_effect=fake_wait)
    mock_proc.stderr = MagicMock()
    mock_proc.stderr.readline = AsyncMock(return_value=b"")
    mock_proc.returncode = 0

    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)) as mock_exec:
        await task._download_hls("key1:0", "https://upstream.example/live.m3u8")

        mock_exec.assert_called_once()
        cmd = mock_exec.call_args[0]
        assert cmd[0] == "yt-dlp"
        assert "--downloader-args" in cmd
        assert "ffmpeg_i:-allowed_extensions ALL -allowed_segment_extensions ALL -extension_picky 0" in cmd
        assert "--all-formats" in cmd
        assert "--merge-output-format" in cmd
        assert "mkv" in cmd
        assert "-o" in cmd
        out_idx = cmd.index("-o") + 1
        assert cmd[out_idx].endswith("stream.%(ext)s")
        assert cmd[-1] == "https://upstream.example/live.m3u8"


@pytest.mark.asyncio
async def test_download_media_task_download_hls_drains_stderr_and_uses_process_group(fake_logger_factory, tmp_path):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.prepare_download_dir.return_value = tmp_path
    cache_manager.get_download_size.return_value = 200
    cache_manager.get_min_cache_size.return_value = 100

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory)

    async def fake_wait():
        return 0

    mock_proc = MagicMock()
    mock_proc.pid = 12345
    mock_proc.returncode = 0
    mock_proc.wait = AsyncMock(side_effect=fake_wait)
    mock_proc.stderr = MagicMock()
    mock_proc.stderr.readline = AsyncMock(side_effect=[b"line 1\n", b"line 2\n", b""])

    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)) as mock_exec:
        await task._download_hls("key1:0", "https://upstream.example/live.m3u8")

        mock_exec.assert_called_once()
        _, kwargs = mock_exec.call_args
        assert kwargs.get("start_new_session") is True
        assert kwargs.get("stdout") == asyncio.subprocess.DEVNULL
        assert kwargs.get("stderr") == asyncio.subprocess.PIPE



@pytest.mark.asyncio
async def test_download_media_task_torrent_delegates_to_service(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    entry = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash123",
        title="Sample",
        poster=None,
        category="movie",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.get_entry.return_value = entry
    cache_manager.try_mark_downloading.return_value = entry
    service = MagicMock()
    service.submit = AsyncMock(return_value=True)

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory, torrent_download_service=service)
    result = await task.execute("hash123:1")

    assert result is True
    service.submit.assert_awaited_once_with("hash123:1")
    cache_manager.try_mark_downloading.assert_called_once_with("hash123:1", attempt=1)
    cache_manager.finalize_download.assert_not_called()


@pytest.mark.asyncio
async def test_download_media_task_aborts_when_cancelled(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    entry = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash123",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.get_entry.return_value = entry
    cache_manager.try_mark_downloading.return_value = None
    service = MagicMock()
    service.submit = AsyncMock(return_value=True)

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory, torrent_download_service=service)
    result = await task.execute("hash123:1")

    assert result is True
    service.submit.assert_not_awaited()
    cache_manager.finalize_download.assert_not_called()


@pytest.mark.asyncio
async def test_download_media_task_torrent_failure_marks_failed(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    entry = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash123",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.get_entry.return_value = entry
    cache_manager.try_mark_downloading.return_value = entry
    service = MagicMock()
    service.submit = AsyncMock(side_effect=RuntimeError("swarm dead"))

    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory, torrent_download_service=service)
    with pytest.raises(RuntimeError, match="swarm dead"):
        await task.execute("hash123:1")

    cache_manager.try_mark_failed.assert_called_once_with("hash123:1", "swarm dead", attempt=1)


@pytest.mark.asyncio
async def test_download_media_task_cascades_on_prefetch_failure(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    entry = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash123",
        title="Sample",
        content_id="tt123:1:2",
        content_type="series",
        category="tv",
        trigger="next_episode_prefetch",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.get_entry.return_value = entry
    mock_prefetch_service = AsyncMock()

    service = MagicMock()
    service.submit = AsyncMock(side_effect=RuntimeError("swarm dead"))
    task = DownloadMediaTask(
        torrserver_client,
        cache_manager,
        fake_logger_factory,
        next_episode_prefetch_service=mock_prefetch_service,
        torrent_download_service=service,
    )

    with pytest.raises(RuntimeError):
        await task.execute("hash123:1")

    cache_manager.try_mark_failed.assert_called_once()
    mock_prefetch_service.on_download_failed.assert_awaited_once_with("series", "tt123:1:2", "tv")


@pytest.mark.asyncio
async def test_download_media_task_cascades_on_playback_failure(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    entry = CacheEntry(
        cache_key="hash456:1",
        infohash="hash456",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash456",
        title="Sample Playback",
        content_id="tt456:2:1",
        content_type="series",
        category="tv",
        trigger="playback",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    cache_manager.get_entry.return_value = entry
    mock_prefetch_service = AsyncMock()

    service = MagicMock()
    service.submit = AsyncMock(side_effect=RuntimeError("timeout reading torrent"))
    task = DownloadMediaTask(
        torrserver_client,
        cache_manager,
        fake_logger_factory,
        next_episode_prefetch_service=mock_prefetch_service,
        torrent_download_service=service,
    )

    with pytest.raises(RuntimeError):
        await task.execute("hash456:1")

    cache_manager.try_mark_failed.assert_called_once()
    mock_prefetch_service.on_download_failed.assert_awaited_once_with("series", "tt456:2:1", "tv")


def test_should_retry_honours_entry_max_attempts():
    assert _should_retry(SimpleNamespace(attempt=1, max_attempts=3)) is True
    assert _should_retry(SimpleNamespace(attempt=2, max_attempts=3)) is True
    assert _should_retry(SimpleNamespace(attempt=3, max_attempts=3)) is False


def test_should_retry_falls_back_to_default_when_entry_has_no_max_attempts():
    assert _should_retry(SimpleNamespace(attempt=1, max_attempts=None), 2) is True
    assert _should_retry(SimpleNamespace(attempt=2, max_attempts=None), 2) is False


def test_should_retry_skips_when_entry_is_missing():
    assert _should_retry(None) is False


class FakeRedisLock:
    def __init__(self, acquired: bool):
        self.acquired = acquired
        self.deleted: list[str] = []

    async def set_if_absent(self, key: str, value, ttl_seconds: int) -> bool:
        return self.acquired

    async def delete(self, key: str) -> bool:
        self.deleted.append(key)
        return True


@pytest.mark.asyncio
async def test_download_media_task_skips_duplicate_when_lock_already_held(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    cache_manager.get_entry.return_value = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        source_link="magnet:?xt=urn:btih:hash123",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    service = MagicMock()
    service.submit = AsyncMock()
    task = DownloadMediaTask(
        torrserver_client,
        cache_manager,
        fake_logger_factory,
        redis_cache_manager=FakeRedisLock(acquired=False),
        torrent_download_service=service,
    )

    result = await task.execute("hash123:1")

    assert result is True
    service.submit.assert_not_awaited()
    cache_manager.try_mark_downloading.assert_not_called()


@pytest.mark.asyncio
async def test_download_media_task_skips_when_entry_is_optimizing(fake_logger_factory):
    torrserver_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.is_ready.return_value = False
    cache_manager.get_entry.return_value = CacheEntry(
        cache_key="hash123:1",
        infohash="hash123",
        cache_index=1,
        status=CacheEntryStatusEnum.OPTIMIZING,
        source_link="magnet:?xt=urn:btih:hash123",
        file_path="/tmp/test",
        tmp_path="/tmp/test.tmp",
    )
    service = MagicMock()
    service.submit = AsyncMock()
    task = DownloadMediaTask(torrserver_client, cache_manager, fake_logger_factory, torrent_download_service=service)

    result = await task.execute("hash123:1")

    assert result is True
    service.submit.assert_not_awaited()
    cache_manager.try_mark_downloading.assert_not_called()


@pytest.mark.asyncio
async def test_download_http_rejects_incomplete_response(fake_logger_factory, tmp_path):
    cache_manager = MagicMock()
    cache_manager.prepare_download_path.return_value = tmp_path / "1.part"
    cache_manager.get_min_cache_size.return_value = 0
    task = DownloadMediaTask(MagicMock(), cache_manager, fake_logger_factory)

    response = MagicMock()
    response.headers = {"content-length": "1000"}
    response.raise_for_status = MagicMock()

    async def aiter_bytes():
        yield b"partial data"

    response.aiter_bytes = aiter_bytes

    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=response)
    stream_cm.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.stream.return_value = stream_cm
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=client)
    client_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("stremio_http_proxy.task.download_media_task.httpx.AsyncClient", return_value=client_cm):
        with pytest.raises(RuntimeError, match="incompleto"):
            await task._download_http("hash123:1", "http://upstream.example/video")
