import asyncio

from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum
from stremio_http_proxy.helper.file_match_helper import build_file_target
from stremio_http_proxy.logger.logger_factory import LoggerFactory
from stremio_http_proxy.service.file_resolver_service import FileResolverService


class FakeTorrServerClient:
    def __init__(self, responses: list[dict | None], statuses: list[dict | None] | None = None):
        self.responses = list(responses)
        self.statuses = list(statuses or [])
        self.calls = 0

    async def get_torrent_status(self, link: str, timeout: float | None = None) -> dict | None:
        if not self.statuses:
            return None
        return self.statuses.pop(0)

    async def add_and_get_status(self, link: str, timeout: float | None = None) -> dict | None:
        self.calls += 1
        if not self.responses:
            return None
        return self.responses.pop(0)


class FakeRedisCacheManager:
    def __init__(self, lock_available: bool = True):
        self.values: dict = {}
        self.lock_available = lock_available
        self.deleted: list[str] = []

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value, ttl_seconds: int | None = None) -> bool:
        self.values[key] = value
        return True

    async def set_if_absent(self, key: str, value, ttl_seconds: int) -> bool:
        return self.lock_available

    async def delete(self, key: str) -> bool:
        self.deleted.append(key)
        return True


def build_service(
    tmp_path,
    responses: list[dict | None],
    statuses: list[dict | None] | None = None,
    redis_cache_manager=None,
) -> FileResolverService:
    service = FileResolverService(
        FakeTorrServerClient(responses, statuses),
        LoggerFactory(str(tmp_path)),
        redis_cache_manager,
    )
    service.POLL_INTERVAL_SECONDS = 0
    service.WAIT_INTERVAL_SECONDS = 0
    return service


def resolve(tmp_path, responses, **target_kwargs):
    service = build_service(tmp_path, responses)
    target = build_file_target(**target_kwargs)
    return asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))


def test_resolve_matches_series_episode(tmp_path):
    files = [
        {"id": 1, "path": "Season 1/Gotham.S01E01.mkv"},
        {"id": 6, "path": "Season 1/Gotham.S01E06.Lo.Spirito.mkv"},
        {"id": 7, "path": "Season 1/Gotham.S01E06.srt"},
    ]

    resolved = resolve(tmp_path, [{"file_stats": files}], content_id="tt3749900:1:6", content_type="series")

    assert resolved is not None
    assert resolved.file_id == 6
    assert resolved.strategy == FileMatchStrategyEnum.EPISODE


def test_resolve_single_video_file(tmp_path):
    files = [
        {"id": 1, "path": "SingleMovie.mkv"},
        {"id": 2, "path": "Subtitles.srt"},
    ]

    resolved = resolve(tmp_path, [{"file_stats": files}])

    assert resolved is not None
    assert resolved.file_id == 1
    assert resolved.strategy == FileMatchStrategyEnum.SINGLE_VIDEO


def test_resolve_multilingual_pack_with_season_folder(tmp_path):
    files = [
        {"id": 1, "path": "Gotham - Stagioni 1-5 (2014-2019) - ITA/Stagione 1/01 - Le Regole Di Gotham.mkv"},
        {"id": 6, "path": "Gotham - Stagioni 1-5 (2014-2019) - ITA/Stagione 1/06 - Lo Spirito Del Capro.mkv"},
        {"id": 23, "path": "Gotham - Stagioni 1-5 (2014-2019) - ITA/Stagione 2/01 - L'Ascesa Dei Cattivi.mkv"},
        {"id": 24, "path": "Gotham - Stagioni 1-5 (2014-2019) - ITA/Stagione 2/02 - Un Nuovo Giorno.mkv"},
    ]

    resolved_s1e6 = resolve(tmp_path, [{"file_stats": files}], content_id="tt3749900:1:6", content_type="series")
    resolved_s2e2 = resolve(tmp_path, [{"file_stats": files}], content_id="tt3749900:2:2", content_type="series")

    assert resolved_s1e6 is not None and resolved_s1e6.file_id == 6
    assert resolved_s2e2 is not None and resolved_s2e2.file_id == 24


def test_resolve_corrects_non_video_index(tmp_path):
    files = [
        {"id": 21, "path": "Gotham.S01-05/Gotham.1x05.Viper.avi"},
        {"id": 24, "path": "Gotham.S01-05/Gotham.1x05.Viper.srt"},
        {"id": 25, "path": "Gotham.S01-05/Gotham.1x06.Lo.Spirito.Del.Capro.avi"},
        {"id": 26, "path": "Gotham.S01-05/Gotham.1x06.Lo.Spirito.Del.Capro.srt"},
    ]

    resolved = resolve(
        tmp_path,
        [{"file_stats": files}],
        index=24,
        content_id="tt3749900:1:6",
        content_type="series",
    )

    assert resolved is not None
    assert resolved.file_id == 25


def test_resolve_keeps_valid_video_index(tmp_path):
    files = [
        {"id": 6, "path": "Gotham.S01E06.Lo.Spirito.mkv"},
        {"id": 7, "path": "Gotham.S01E06.srt"},
    ]

    resolved = resolve(
        tmp_path,
        [{"file_stats": files}],
        index=6,
        content_id="tt3749900:1:6",
        content_type="series",
    )

    assert resolved is not None
    assert resolved.file_id == 6


def test_resolve_returns_none_on_timeout(tmp_path):
    service = build_service(tmp_path, [{"stat_string": "Torrent getting info"}] * 5)
    service.MAX_ATTEMPTS = 1
    target = build_file_target(
        index=12,
        content_id="tt3749900:1:6",
        content_type="series",
    )

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is None


def test_resolve_uses_filename_over_scrambled_native_index(tmp_path):
    # Real case: AIOStreams fileIdx 0 is S06E05, but TorrServer sorts files
    # alphabetically so id 1 is S06E01 and id 5 is S06E05.
    files = [
        {"id": 1, "path": "Rick and Morty S06/Rick.and.Morty.S06E01.1080p.WEB.h264-NTb.mkv", "length": 1_548_050_199},
        {"id": 2, "path": "Rick and Morty S06/Rick.and.Morty.S06E02.1080p.WEB.h264-NTb.mkv", "length": 1_505_900_000},
        {"id": 3, "path": "Rick and Morty S06/Rick.and.Morty.S06E03.1080p.WEB.h264-NTb.mkv", "length": 1_498_700_000},
        {"id": 4, "path": "Rick and Morty S06/Rick.and.Morty.S06E04.1080p.WEB.h264-NTb.mkv", "length": 1_520_300_000},
        {"id": 5, "path": "Rick and Morty S06/Rick.and.Morty.S06E05.1080p.WEB.h264-NTb.mkv", "length": 1_563_521_487},
        {"id": 6, "path": "Rick and Morty S06/Rick.and.Morty.S06E06.1080p.WEB.h264-NTb.mkv", "length": 1_511_200_000},
    ]

    resolved = resolve(
        tmp_path,
        [{"file_stats": files}],
        index=1,
        filename="Rick.and.Morty.S06E05.1080p.WEB.h264-NTb.mkv",
        video_size=1_563_521_487,
        content_id="tt2861424:6:5",
        content_type="series",
    )

    assert resolved is not None
    assert resolved.file_id == 5
    assert resolved.strategy == FileMatchStrategyEnum.FILENAME_EXACT


def test_resolve_falls_back_to_episode_when_filename_differs(tmp_path):
    files = [
        {"id": 1, "path": "Season 6/Rick.and.Morty.S06E01.1080p.WEB.h264-NTb.mkv"},
        {"id": 5, "path": "Season 6/Rick.and.Morty.S06E05.1080p.WEB.h264-NTb.mkv"},
    ]

    resolved = resolve(
        tmp_path,
        [{"file_stats": files}],
        filename="Rick.and.Morty.S06E05.1080p.WEB-DL.DDP5.1.x264.mkv",
        content_id="tt2861424:6:5",
        content_type="series",
    )

    assert resolved is not None
    assert resolved.file_id == 5
    assert resolved.strategy == FileMatchStrategyEnum.EPISODE


def test_resolve_polls_until_metadata_is_available(tmp_path):
    files = [{"id": 3, "path": "Show.S01E03.mkv"}, {"id": 4, "path": "Show.S01E04.mkv"}]
    service = build_service(
        tmp_path,
        [
            {"stat_string": "Torrent getting info"},
            {"file_stats": files},
        ],
    )
    target = build_file_target(
        content_id="tt3749900:1:3",
        content_type="series",
    )

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is not None
    assert resolved.file_id == 3
    assert service.torrserver_client.calls == 2


def test_resolve_uses_existing_torrent_status_without_add(tmp_path):
    files = [{"id": 3, "path": "Show.S01E03.mkv"}, {"id": 4, "path": "Show.S01E04.mkv"}]
    service = build_service(tmp_path, [], statuses=[{"file_stats": files}])
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is not None and resolved.file_id == 3
    assert service.torrserver_client.calls == 0


def test_resolve_waits_for_concurrent_add_without_adding(tmp_path):
    files = [{"id": 3, "path": "Show.S01E03.mkv"}, {"id": 4, "path": "Show.S01E04.mkv"}]
    redis = FakeRedisCacheManager(lock_available=False)
    service = build_service(
        tmp_path, [], statuses=[None, {"file_stats": files}], redis_cache_manager=redis
    )
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is not None and resolved.file_id == 3
    assert service.torrserver_client.calls == 0
    assert redis.deleted == []


def test_resolve_adds_once_when_lock_is_acquired(tmp_path):
    files = [{"id": 3, "path": "Show.S01E03.mkv"}, {"id": 4, "path": "Show.S01E04.mkv"}]
    redis = FakeRedisCacheManager(lock_available=True)
    service = build_service(
        tmp_path, [{"file_stats": files}], statuses=[None], redis_cache_manager=redis
    )
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is not None and resolved.file_id == 3
    assert service.torrserver_client.calls == 1
    assert redis.deleted == ["torrserver:add:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]


def test_resolve_returns_none_when_waiter_times_out(tmp_path):
    redis = FakeRedisCacheManager(lock_available=False)
    service = build_service(tmp_path, [], statuses=[None] * 20, redis_cache_manager=redis)
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is None
    assert service.torrserver_client.calls == 0


def test_resolve_uses_cached_resolution_without_touching_torrserver(tmp_path):
    files = [{"id": 3, "path": "Show.S01E03.mkv"}, {"id": 4, "path": "Show.S01E04.mkv"}]
    redis = FakeRedisCacheManager()
    service = build_service(
        tmp_path, [], statuses=[{"file_stats": files}], redis_cache_manager=redis
    )
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    first = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    class ExplodingClient:
        async def get_torrent_status(self, link, timeout=None):
            raise AssertionError("status must not be called on cache hit")

        async def add_and_get_status(self, link, timeout=None):
            raise AssertionError("add must not be called on cache hit")

    service.torrserver_client = ExplodingClient()
    second = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert second == first


def test_resolve_does_not_cache_unresolved_result(tmp_path):
    redis = FakeRedisCacheManager()
    service = build_service(tmp_path, [None], statuses=[None], redis_cache_manager=redis)
    service.MAX_ATTEMPTS = 1
    target = build_file_target(content_id="tt3749900:1:3", content_type="series")

    resolved = asyncio.run(service.resolve("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target))

    assert resolved is None
    assert redis.values == {}
