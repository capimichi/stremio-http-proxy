import logging
import threading
import time

import pytest

from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum
from stremio_http_proxy.model.download_job import DownloadJob
from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent
from stremio_http_proxy.service.torrent_download_service import (
    TorrentDownloadError,
    TorrentDownloadService,
    choose_file,
    group_tag,
)
from test_cache_manager import build_manager  # tests/ has no __init__.py; pytest pythonpath "."


async def noop_sleep(*a, **k):
    return None


class FakeLoggerFactory:
    def get_logger(self, *a, **k):
        return logging.getLogger("t")


def make_torrent(h, tags, state="stoppedDL", has_metadata=True, infohash_v1=None, **kw):
    base = dict(
        hash=h, infohash_v1=infohash_v1 or h, name="Show", state=QbittorrentStateEnum.from_state(state),
        progress=0.0, downloaded=0, size=100, total_size=100, dlspeed=0, save_path="/downloads/stremio-proxy",
        download_path="/downloads/incomplete", content_path="", category="stremio-proxy", tags=tags,
        has_metadata=has_metadata, completion_on=-1, added_on=1, last_activity=1,
    )
    base.update(kw)
    return QbittorrentTorrent(**base)


class FakeQb:
    configured = True

    def __init__(self, existing=None, files=None):
        self.existing = existing
        self.files = files or []
        self.calls = []

    async def ensure_category(self, category, save_path=None):
        self.calls.append(("ensure_category", category, save_path))

    async def get_torrent(self, h):
        self.calls.append(("get", h))
        return self.existing if self.existing and self.existing.match_key == h else None

    async def get_torrents(self, **kw):
        return [self.existing] if self.existing else []

    async def get_files(self, h):
        self.calls.append(("files", h))
        return self.files

    async def add_torrent(self, **kw):
        self.calls.append(("add", kw))
        tags = kw["tags"]
        self.existing = make_torrent(
            kw.get("hash", "a" * 40), tags, state="stoppedDL",
            has_metadata=not (kw.get("link") or "").startswith("magnet:"),
        )

    async def start(self, h):
        self.calls.append(("start", h))
        if self.existing is not None:
            self.existing = self.existing.model_copy(
                update={"state": QbittorrentStateEnum.DOWNLOADING, "has_metadata": True}
            )

    async def stop(self, h):
        self.calls.append(("stop", h))
        if self.existing is not None:
            self.existing = self.existing.model_copy(update={"state": QbittorrentStateEnum.STOPPED})

    async def set_file_priorities(self, h, idxs, p):
        if not idxs:
            return
        self.calls.append(("prio", h, tuple(idxs), p))
        for f in self.files:
            if f.index in idxs:
                f.priority = p

    async def add_tags(self, h, tags):
        self.calls.append(("add_tags", h, tuple(tags)))

    async def remove_tags(self, h, tags):
        self.calls.append(("remove_tags", h, tuple(tags)))

    async def delete(self, h, delete_files=True):
        self.calls.append(("delete", h, delete_files))


class FakeTorr:
    def __init__(self):
        self.called = False

    async def get_torrent_status(self, link, timeout=None):
        self.called = True
        return {"file_stats": [
            {"id": 1, "path": "Show/sample.mkv", "length": 1},
            {"id": 2, "path": "Show/S01E01.mkv", "length": 100},
        ]}


async def enqueue(cm, key, index=2, race_group="tt9:1:1", filename="S01E01.mkv", video_size=100):
    await cm.enqueue_download(DownloadJob(
        job_id="j", cache_key=key, link="magnet:?xt=urn:btih:" + "a" * 40,
        title="Show S01E01", index=index, race_group=race_group, filename=filename, video_size=video_size,
        enqueued_at=time.time(), available_at=time.time(),
    ))


@pytest.fixture(autouse=True)
def small_min_cache_size(monkeypatch):
    monkeypatch.setattr(
        "stremio_http_proxy.manager.cache_manager.CacheManager.get_min_cache_size",
        lambda self: 50,
    )


@pytest.mark.asyncio
async def test_submit_new_torrent_file_uses_source_filename_without_torrserver(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    files = [
        QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=1),
    ]
    qb = FakeQb(existing=None, files=files)
    torr = FakeTorr()
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory(), torrserver_client=torr)
    await svc.submit(key)
    assert torr.called is False  # Source filename from DB: TorrServer not woken
    assert ("ensure_category", "stremio-proxy", "/downloads/stremio-proxy") in qb.calls
    add = [c for c in qb.calls if c[0] == "add"][0][1]
    assert add["stopped"] is True and add["category"] == "stremio-proxy"
    assert add["tags"][0] == "stremio-proxy:owned" and group_tag("tt9:1:1") in add["tags"]
    kinds = [c[0] for c in qb.calls]
    assert kinds.index("add") < kinds.index("start")
    assert ("prio", "a" * 40, (0,), 0) in qb.calls and ("prio", "a" * 40, (1,), 1) in qb.calls
    e = cm.get_entry(key)
    assert (e.qb_file_index, e.qb_rel_path, e.qb_owner, e.qb_raised_priority) == (
        1, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, False,
    )


@pytest.mark.asyncio
async def test_submit_magnet_stops_before_priorities(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    files = [
        QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=1),
    ]
    qb = FakeQb(files=files)
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(key)
    seq = [c[0] for c in qb.calls]
    first_stop = seq.index("stop")
    first_prio = seq.index("prio")
    assert first_stop < first_prio
    assert seq.index("add") < first_stop < first_prio < seq.index("start", first_prio)
    e = cm.get_entry(key)
    assert e.qb_owner == QbittorrentOwnershipEnum.OWNED and e.qb_file_index == 1


@pytest.mark.asyncio
async def test_submit_shared_infohash_second_episode_does_not_zero_first(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    k1 = cm.build_cache_key_from_parts("a" * 40, 2)
    k2 = cm.build_cache_key_from_parts("a" * 40, 3)
    await enqueue(cm, k1, index=2, filename="S01E01.mkv")
    await enqueue(cm, k2, index=3, filename="S01E02.mkv")
    qb = FakeQb(files=[
        QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0.4, priority=1),
        QbittorrentFile(index=2, name="Show/S01E02.mkv", size=100, progress=0, priority=1),
    ])
    qb.existing = make_torrent("a" * 40, ["stremio-proxy:owned"], state="downloading")
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(k1)
    await svc.submit(k2)
    zero_calls = [c for c in qb.calls if c[0] == "prio" and c[3] == 0]
    assert zero_calls == []
    assert cm.get_entry(k1).qb_file_index == 1 and cm.get_entry(k2).qb_file_index == 2


@pytest.mark.asyncio
async def test_submit_adopts_foreign_torrent_and_tracks_raised_priority(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    qb = FakeQb(
        existing=make_torrent("a" * 40, ["user-personal"], state="stoppedDL"),
        files=[
            QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
            QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=0),
        ],
    )
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(key)
    assert ("add_tags", "a" * 40, ("stremio-proxy:adopted", group_tag("tt9:1:1"))) in qb.calls
    assert ("prio", "a" * 40, (1,), 1) in qb.calls and not any(c[0] == "prio" and c[3] == 0 for c in qb.calls)
    e = cm.get_entry(key)
    assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_raised_priority is True
    assert ("start", "a" * 40) in qb.calls
    kinds = [c[0] for c in qb.calls]
    assert kinds.index("prio") < kinds.index("add_tags")


@pytest.mark.asyncio
async def test_submit_adopted_never_stops_user_torrent(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    qb = FakeQb(
        existing=make_torrent("a" * 40, ["user-personal"], state="downloading"),
        files=[QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.3, priority=1)],
    )
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(key)
    assert not any(c[0] == "stop" for c in qb.calls)
    e = cm.get_entry(key)
    assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_raised_priority is False
    assert not any(c[0] == "prio" for c in qb.calls)
    assert not any(c[0] == "start" for c in qb.calls)


@pytest.mark.asyncio
async def test_submit_adopted_without_metadata_keeps_mapping_and_tags_later(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    qb = FakeQb(existing=make_torrent("a" * 40, ["user-personal"], state="metaDL", has_metadata=False), files=[])
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    assert await svc.submit(key) is True
    e = cm.get_entry(key)
    assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_file_index is None
    assert not any(c[0] == "add_tags" for c in qb.calls)


@pytest.mark.asyncio
async def test_submit_rejects_file_below_min_cache_size(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key, video_size=10)
    qb = FakeQb(
        existing=make_torrent("a" * 40, ["stremio-proxy:owned"], state="downloading"),
        files=[QbittorrentFile(index=0, name="Show/S01E01.mkv", size=10, progress=0, priority=1)],
    )
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    with pytest.raises(TorrentDownloadError):
        await svc.submit(key)
    assert not any(c[0] in ("start", "prio", "stop") for c in qb.calls)

    # a newly added magnet is started once only to fetch metadata, then the
    # small file is rejected before any priority change
    fresh = FakeQb(files=[QbittorrentFile(index=0, name="Show/S01E01.mkv", size=10, progress=0, priority=1)])
    with pytest.raises(TorrentDownloadError):
        await TorrentDownloadService(fresh, cm, FakeLoggerFactory()).submit(key)
    assert not any(c[0] == "prio" for c in fresh.calls)


def test_tags_are_derived_from_category():
    svc = TorrentDownloadService(FakeQb(), None, FakeLoggerFactory(), category="custom-cat")
    assert svc.tag_owned == "custom-cat:owned" and svc.tag_adopted == "custom-cat:adopted"
    assert svc.group_tag("tt1:1:1").startswith("sp-g:custom-cat:")


@pytest.mark.asyncio
async def test_submit_cancelled_entry_does_nothing(tmp_path):
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    cm.try_mark_cancelled(key, "race_lost", allowed=(CacheEntryStatusEnum.QUEUED,))
    qb = FakeQb()
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    assert await svc.submit(key) is False and qb.calls == []


@pytest.mark.asyncio
async def test_submit_rejects_v2_only_link_and_ambiguous_files(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path)
    key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    qb = FakeQb(files=[
        QbittorrentFile(index=0, name="A.mkv", size=5, progress=0, priority=1),
        QbittorrentFile(index=1, name="B.mkv", size=5, progress=0, priority=1),
    ])
    qb.existing = make_torrent("a" * 40, ["stremio-proxy:owned"], state="downloading")
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    with pytest.raises(TorrentDownloadError):
        await svc.submit(key)
    assert cm.get_entry(key).qb_file_index is None

    foreign = FakeQb(files=[
        QbittorrentFile(index=0, name="A.mkv", size=5, progress=0, priority=1),
        QbittorrentFile(index=1, name="B.mkv", size=5, progress=0, priority=1),
    ])
    foreign.existing = make_torrent("a" * 40, ["user-personal"], state="downloading")
    with pytest.raises(TorrentDownloadError):
        await TorrentDownloadService(foreign, cm, FakeLoggerFactory()).submit(key)
    assert not any(c[0] == "add_tags" for c in foreign.calls)

    cm2 = build_manager(tmp_path / "x")
    k2 = cm2.build_cache_key_from_parts("b" * 40, 2)
    await cm2.enqueue_download(DownloadJob(
        job_id="j", cache_key=k2, link="magnet:?xt=urn:btmh:1220" + "ab" * 32,
        enqueued_at=time.time(), available_at=time.time(),
    ))
    with pytest.raises(TorrentDownloadError):
        await TorrentDownloadService(FakeQb(), cm2, FakeLoggerFactory()).submit(k2)


def test_choose_file_basename_and_size_rules():
    files = [
        QbittorrentFile(index=0, name="1.mkv", size=50, priority=1),
        QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, priority=1),
    ]
    assert choose_file(files, "S01E01.mkv", None).index == 1
    assert choose_file(files, "Show/S01E01.mkv", None).index == 1
    assert choose_file(files, "other.mkv", 50).index == 0
    with pytest.raises(TorrentDownloadError):
        choose_file(files, "other.mkv", 999)
    with pytest.raises(TorrentDownloadError):
        choose_file(files, None, None)
    assert choose_file([QbittorrentFile(index=0, name="x.mkv", size=1, priority=1)], None, None).index == 0
