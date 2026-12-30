import asyncio

import httpx
import pytest

from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum
from stremio_http_proxy.model.resolved_file import ResolvedFile
from stremio_http_proxy.service.next_episode_prefetch_service import NextEpisodePrefetchService
from stremio_http_proxy.service.stream_rewrite_service import StreamRewriteService


class FakeCacheManager:
    def build_cache_key(self, link: str, index: int | None = None) -> str:
        return f"{link}:{index or 0}"

    def is_ready(self, cache_key: str) -> bool:
        return False

    def count_active_or_ready_for_content(self, content_id: str | int) -> int:
        return 0

    def is_candidate_attempted(self, cache_key: str) -> bool:
        return False


class FakeUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        if path == "/stream/series/tt123:1:2.json":
            return {
                "streams": [
                    {"title": "one", "magnet": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"},
                    {"title": "two", "magnet": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"},
                    {"title": "three", "magnet": "magnet:?xt=urn:btih:3333333333333333333333333333333333333333"},
                    {"title": "four", "magnet": "magnet:?xt=urn:btih:4444444444444444444444444444444444444444"},
                ]
            }
        if path == "/stream/series/tt123:2:1.json":
            return {"streams": []}
        raise AssertionError(path)


class FakeDownloadQueueService:
    def __init__(self):
        self.calls = []

    async def enqueue_download(self, **kwargs):
        self.calls.append(kwargs)
        return True


def test_next_episode_prefetch_enqueues_first_three_streams():
    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        FakeUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        target_completed_per_episode=3,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert len(queue.calls) == 3
    assert [call["title"] for call in queue.calls] == ["one", "two", "three"]
    assert all(call["trigger"] == "next_episode_prefetch" for call in queue.calls)


def test_next_episode_prefetch_skips_when_id_is_not_episode_like():
    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        FakeUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        3,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123", "tv"))

    assert queue.calls == []


class FallbackUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        if path == "/stream/series/tt123:1:2.json":
            request = httpx.Request("GET", "https://example.com" + path)
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError("not found", request=request, response=response)
        if path == "/stream/series/tt123:2:1.json":
            return {
                "streams": [
                    {"title": "season 2", "magnet": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
                ]
            }
        raise AssertionError(path)


def test_next_episode_prefetch_tries_next_season_after_404():
    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        FallbackUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        enabled=True,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert len(queue.calls) == 1
    assert queue.calls[0]["content_id"] == "tt123:2:1"


class FakeDetailedCacheManager:
    def __init__(self, ready_counts=None, attempted_keys=None):
        self.ready_counts = ready_counts or {}
        self.attempted_keys = attempted_keys or set()

    def build_cache_key(self, link: str, index: int | None = None) -> str:
        return f"{link}:{index or 0}"

    def count_active_or_ready_for_content(self, content_id: str) -> int:
        return self.ready_counts.get(content_id, 0)

    def is_candidate_attempted(self, cache_key: str) -> bool:
        return cache_key in self.attempted_keys


class SeederUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        return {
            "streams": [
                {
                    "title": "zero seeds",
                    "description": "📄 file0.mkv\n💾 1GB\n🌍 🇮🇹 | 👤 0 | ⏰",
                    "infoHash": "0" * 40,
                },
                {
                    "title": "15 seeds",
                    "description": "📄 file1.mkv\n💾 1GB\n🌍 🇮🇹 | 👤 15 | ⏰",
                    "infoHash": "1" * 40,
                },
                {
                    "title": "5 seeds",
                    "description": "📄 file2.mkv\n💾 1GB\n🌍 🇮🇹 | 👤 5 | ⏰",
                    "infoHash": "2" * 40,
                },
            ]
        }


def test_prefetch_picks_first_upstream_candidate():
    queue = FakeDownloadQueueService()
    cache_mgr = FakeDetailedCacheManager()
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=cache_mgr,
        enabled=True,
        target_completed_per_episode=1,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    # Must only enqueue ONE candidate (target_completed_per_episode=1)
    assert len(queue.calls) == 1
    # Must have chosen the first candidate ("0" * 40)
    assert queue.calls[0]["link"] == "0" * 40
    assert queue.calls[0]["title"].startswith("zero seeds")


def test_prefetch_on_download_failed_cascades_to_next_candidate():
    queue = FakeDownloadQueueService()
    # Candidate 1 ("1" * 40) was already attempted and failed
    cache_mgr = FakeDetailedCacheManager(attempted_keys={f"{'1' * 40}:0"})
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=cache_mgr,
        enabled=True,
        target_completed_per_episode=1,
    )

    asyncio.run(service.on_download_failed("series", "tt123:1:2", "tv"))

    # Must enqueue the next best candidate (which is now the first one since it's not filtered out: "0" * 40)
    assert len(queue.calls) == 1
    assert queue.calls[0]["link"] == "0" * 40
    assert queue.calls[0]["title"].startswith("zero seeds")


def test_prefetch_skips_if_target_completed_already_reached():
    queue = FakeDownloadQueueService()
    # Target=1 and we already have 1 active/ready
    cache_mgr = FakeDetailedCacheManager(ready_counts={"tt123:1:2": 1})
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=cache_mgr,
        enabled=True,
        target_completed_per_episode=1,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert len(queue.calls) == 0


def test_schedule_prefetch_validates_and_delegates():
    from unittest.mock import patch

    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=FakeCacheManager(),
        enabled=True,
        delay_seconds=120,
    )

    # 1. Non-series is rejected
    assert service.schedule_prefetch("movie", "tt12345", "movie") is False

    # 2. Non-episode ID is rejected
    assert service.schedule_prefetch("series", "tt12345", "tv") is False

    # 3. Valid series episode is scheduled via Celery
    with patch("stremio_http_proxy.task.fetch_next_episode_task.fetch_next_episode_task.apply_async") as mock_celery:
        assert service.schedule_prefetch("series", "tt123:1:1", "tv") is True
        mock_celery.assert_called_once_with(
            kwargs={"content_type": "series", "content_id": "tt123:1:1", "category": "tv"},
            countdown=120,
            queue="default",
        )

    # 4. When Celery dispatch fails, scheduling fails cleanly
    with patch(
        "stremio_http_proxy.task.fetch_next_episode_task.fetch_next_episode_task.apply_async",
        side_effect=Exception("celery down"),
    ):
        assert service.schedule_prefetch("series", "tt123:1:1", "tv") is False


def test_prefetch_preserves_exact_upstream_order_and_allows_zero_seeders():
    class UpstreamWithMixedSeeders:
        async def get_json(self, path: str, query_params=None) -> dict:
            return {
                "streams": [
                    {
                        "title": "Italian Low Seeders",
                        "description": "📄 file1.mkv\n💾 1GB\n🌍 🇮🇹 | 👤 2 | ⏰",
                        "infoHash": "a" * 40,
                    },
                    {
                        "title": "English High Seeders",
                        "description": "📄 file2.mkv\n💾 1GB\n🌍  | 👤 50 | ⏰",
                        "infoHash": "b" * 40,
                    },
                    {
                        "title": "Italian Zero Seeders",
                        "description": "📄 file3.mkv\n💾 1GB\n🌍 🇮🇹 | 👤 0 | ⏰",
                        "infoHash": "c" * 40,
                    },
                ]
            }

    queue = FakeDownloadQueueService()
    cache_mgr = FakeDetailedCacheManager()
    service = NextEpisodePrefetchService(
        UpstreamWithMixedSeeders(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=cache_mgr,
        enabled=True,
        target_completed_per_episode=1,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    # Must preserve upstream order and select stream 0 ("a" * 40) even though stream 1 has 50 seeders!
    assert len(queue.calls) == 1
    assert queue.calls[0]["link"] == "a" * 40
    assert queue.calls[0]["title"].startswith("Italian Low Seeders")



class FakeFileResolverService:
    def __init__(self, resolved_by_link: dict[str, int | None]):
        self.resolved_by_link = resolved_by_link
        self.targets = []

    async def resolve(self, link: str, target) -> ResolvedFile | None:
        self.targets.append((link, target))
        file_id = self.resolved_by_link.get(link)
        if file_id is None:
            return None
        return ResolvedFile(
            file_id=file_id,
            path="resolved.mkv",
            length=None,
            score=100,
            strategy=FileMatchStrategyEnum.FILENAME_EXACT,
        )


def test_prefetch_enqueues_resolved_indices():
    queue = FakeDownloadQueueService()
    resolver = FakeFileResolverService(
        {
            "0" * 40: 4,
            "1" * 40: 5,
            "2" * 40: 7,
        }
    )
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=FakeDetailedCacheManager(),
        enabled=True,
        target_completed_per_episode=2,
        file_resolver_service=resolver,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert [call["link"] for call in queue.calls] == ["0" * 40, "1" * 40]
    assert [call["index"] for call in queue.calls] == [4, 5]
    assert resolver.targets[0][1].content_id == "tt123:1:2"


def test_prefetch_skips_unresolved_candidates():
    queue = FakeDownloadQueueService()
    resolver = FakeFileResolverService(
        {
            "0" * 40: None,
            "1" * 40: 5,
            "2" * 40: 7,
        }
    )
    service = NextEpisodePrefetchService(
        SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=FakeDetailedCacheManager(),
        enabled=True,
        target_completed_per_episode=2,
        file_resolver_service=resolver,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert [call["link"] for call in queue.calls] == ["1" * 40, "2" * 40]
    assert [call["index"] for call in queue.calls] == [5, 7]


class FakeLockRedisCacheManager:
    def __init__(self, grants=None):
        self.grants = list(grants or [])
        self.held = False
        self.deleted = []

    async def set_if_absent(self, key: str, value, ttl_seconds: int) -> bool:
        if self.grants:
            return self.grants.pop(0)
        if self.held:
            return False
        self.held = True
        return True

    async def delete(self, key: str) -> bool:
        self.deleted.append(key)
        self.held = False
        return True


class ExplodingUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        raise AssertionError(f"upstream must not be called: {path}")


class FailingUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        raise RuntimeError("boom")


def build_lock_service(queue, locks, upstream=None):
    return NextEpisodePrefetchService(
        upstream or SeederUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        cache_manager=FakeDetailedCacheManager(),
        enabled=True,
        target_completed_per_episode=1,
        redis_cache_manager=locks,
    )


def test_prefetch_lock_prevents_duplicate_enqueue_for_same_episode():
    queue = FakeDownloadQueueService()
    locks = FakeLockRedisCacheManager(grants=[True, False])
    service = build_lock_service(queue, locks)

    first = asyncio.run(service.enqueue_candidate_for_content("series", "tt123:1:2", "tv"))
    second = asyncio.run(service.enqueue_candidate_for_content("series", "tt123:1:2", "tv"))

    assert first is True
    assert second is False
    assert len(queue.calls) == 1
    assert locks.deleted == ["prefetch:lock:tt123:1:2"]


def test_prefetch_skips_upstream_when_lock_is_busy():
    queue = FakeDownloadQueueService()
    locks = FakeLockRedisCacheManager(grants=[False])
    service = build_lock_service(queue, locks, upstream=ExplodingUpstreamClient())

    assert asyncio.run(service.enqueue_candidate_for_content("series", "tt123:1:2", "tv")) is False
    assert queue.calls == []


def test_prefetch_releases_lock_on_error():
    queue = FakeDownloadQueueService()
    locks = FakeLockRedisCacheManager()
    service = build_lock_service(queue, locks, upstream=FailingUpstreamClient())

    with pytest.raises(RuntimeError):
        asyncio.run(service.enqueue_candidate_for_content("series", "tt123:1:2", "tv"))

    assert locks.deleted == ["prefetch:lock:tt123:1:2"]


class HintedStreamsUpstreamClient:
    async def get_json(self, path: str, query_params=None) -> dict:
        assert path == "/stream/series/tt123:1:2.json"
        return {
            "streams": [
                {
                    "title": "hint one",
                    "magnet": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111",
                    "behaviorHints": {"filename": "S01E02.mkv", "videoSize": 123},
                },
                {"title": "plain two", "magnet": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"},
                {"title": "plain three", "magnet": "magnet:?xt=urn:btih:3333333333333333333333333333333333333333"},
                {"title": "plain four", "magnet": "magnet:?xt=urn:btih:4444444444444444444444444444444444444444"},
            ]
        }


def test_prefetch_races_configured_candidates_and_sets_race_group():
    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        HintedStreamsUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        target_completed_per_episode=1,
        race_candidates=2,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert len(queue.calls) == 2
    assert all(call["race_group"] == "tt123:1:2" for call in queue.calls)
    assert queue.calls[0]["filename"] == "S01E02.mkv"
    assert queue.calls[0]["video_size"] == 123
    assert queue.calls[1]["filename"] is None and queue.calls[1]["video_size"] is None


def test_prefetch_race_candidates_never_below_needed():
    queue = FakeDownloadQueueService()
    service = NextEpisodePrefetchService(
        HintedStreamsUpstreamClient(),
        StreamRewriteService("http://localhost:8691", FakeCacheManager()),
        queue,
        target_completed_per_episode=3,
        race_candidates=2,
    )

    asyncio.run(service.enqueue_next_episode("series", "tt123:1:1", "tv"))

    assert len(queue.calls) == 3
