import pytest

from stremio_http_proxy.task.qbittorrent_sync_task import QbittorrentSyncTask


class FakeClient:
    def __init__(self, configured=True):
        self.configured = configured


class FakeService:
    def __init__(self, configured=True, raise_exc=False):
        self.qbittorrent_client = FakeClient(configured)
        self.sync_calls = 0
        self.raise_exc = raise_exc

    async def sync(self):
        self.sync_calls += 1
        if self.raise_exc:
            raise RuntimeError("boom")


class FakeRedis:
    def __init__(self, acquire=True):
        self.acquire = acquire
        self.acquired = []
        self.released = []

    async def acquire_lock(self, key, token, ttl):
        self.acquired.append((key, token, ttl))
        return self.acquire

    async def release_lock(self, key, token):
        self.released.append((key, token))
        return True


def test_disabled_client_skips_sync():
    svc = FakeService(configured=False)
    redis = FakeRedis()
    assert QbittorrentSyncTask(svc, redis).run() is True
    assert svc.sync_calls == 0 and redis.acquired == []


def test_lock_not_acquired_skips_sync_and_no_release():
    svc = FakeService()
    redis = FakeRedis(acquire=False)
    assert QbittorrentSyncTask(svc, redis).run() is True
    assert svc.sync_calls == 0 and redis.released == []


def test_lock_acquired_runs_sync_and_releases_same_token():
    svc = FakeService()
    redis = FakeRedis()
    assert QbittorrentSyncTask(svc, redis, interval_seconds=30).run() is True
    assert svc.sync_calls == 1
    assert redis.acquired[0][0] == "qbittorrent:sync:lock"
    assert redis.acquired[0][2] >= 1800
    assert redis.released == [(redis.acquired[0][0], redis.acquired[0][1])]


def test_sync_exception_still_releases_and_returns_false():
    svc = FakeService(raise_exc=True)
    redis = FakeRedis()
    assert QbittorrentSyncTask(svc, redis).run() is False
    assert len(redis.released) == 1


def test_no_redis_runs_sync():
    svc = FakeService()
    assert QbittorrentSyncTask(svc, None).run() is True
    assert svc.sync_calls == 1
