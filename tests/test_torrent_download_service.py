import logging
import threading
import time

import pytest

from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum
from stremio_http_proxy.helper.file_match_helper import build_file_target
from stremio_http_proxy.model.download_job import DownloadJob
from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent
from stremio_http_proxy.model.torrent_timings import TorrentTimings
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
    await svc.submit(k1)  # first mapped entry of the pack: ours, zero the other file
    assert [c for c in qb.calls if c[0] == "prio" and c[3] == 0] == [("prio", "a" * 40, (2,), 0)]
    assert cm.get_entry(k1).qb_file_index == 1
    # the torrent was stopped for zeroing; simulate qB resuming it
    qb.existing = qb.existing.model_copy(update={"state": QbittorrentStateEnum.DOWNLOADING})
    qb.calls.clear()
    await svc.submit(k2)  # second entry: must NOT zero file 1 again
    assert [c for c in qb.calls if c[0] == "prio" and c[3] == 0] == []
    assert ("prio", "a" * 40, (2,), 1) in qb.calls
    assert cm.get_entry(k2).qb_file_index == 2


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


FUTURAMA_PACK_ROOT = "Futurama.S01E01-09.ITA-ENG.1080p.AMZN.WEB-DL.DD.2.0.H.264-AX"
FUTURAMA_PACK_EPISODES = [
    ("S01E01", 612521803),
    ("S01E02", 934792729),
    ("S01E03", 873906732),
    ("S01E04", 932920934),
    ("S01E05", 1150858503),
    ("S01E06", 1028758935),
    ("S01E07", 755944917),
    ("S01E08", 1051371810),
    ("S01E09", 1186530463),
]


def _futurama_pack_files():
    return [
        QbittorrentFile(
            index=index,
            name=f"{FUTURAMA_PACK_ROOT}/Futurama.{episode}.ITA-ENG.1080p.AMZN.WEB-DL.DD+2.0.H.264-AX.mkv",
            size=size,
            priority=1,
        )
        for index, (episode, size) in enumerate(FUTURAMA_PACK_EPISODES)
    ]


def test_choose_file_uses_shared_file_match_rules():
    files = [
        QbittorrentFile(index=0, name="1.mkv", size=50_000_000, priority=1),
        QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100_000_000, priority=1),
    ]
    assert choose_file(files, build_file_target(filename="S01E01.mkv")).index == 1
    assert choose_file(files, build_file_target(filename="Show/S01E01.mkv")).index == 1
    assert choose_file(files, build_file_target(filename="other.mkv", video_size=50_000_000)).index == 0
    assert choose_file(files, build_file_target(filename="other.mkv", video_size=999_000_000)) is None
    assert choose_file(files, build_file_target()) is None
    assert choose_file([QbittorrentFile(index=0, name="x.mkv", size=1, priority=1)], build_file_target()).index == 0


@pytest.mark.parametrize(
    ("episode", "expected_index"),
    [(1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5), (7, 6), (8, 7), (9, 8)],
)
def test_choose_file_matches_downloaded_futurama_pack_like_torrserver(episode, expected_index):
    files = _futurama_pack_files()
    filename = f"Futurama.S01E{episode:02d}.ITA-ENG.1080p.AMZN.WEB-DL.DD+2.0.H.264-AX.mkv"
    target = build_file_target(
        index=expected_index + 1,
        filename=filename,
        video_size=files[expected_index].size,
        content_id=f"tt0149460:1:{episode}",
        content_type="series",
    )

    chosen = choose_file(files, target)

    assert chosen is not None
    assert chosen.index == expected_index
    assert chosen.name.endswith(f"/{filename}")


@pytest.mark.parametrize(("episode", "expected_index"), [(1, 0), (3, 2), (9, 8)])
def test_choose_file_falls_back_to_episode_match_from_content_id(episode, expected_index):
    files = _futurama_pack_files()
    target = build_file_target(content_id=f"tt0149460:1:{episode}", content_type="series")

    chosen = choose_file(files, target)

    assert chosen is not None
    assert chosen.index == expected_index


def test_choose_file_rejects_ambiguous_episode_files():
    files = [
        QbittorrentFile(index=0, name="Show.S01E05.1080p.mkv", size=2_000_000_000, priority=1),
        QbittorrentFile(index=1, name="Show.S01E05.720p.mkv", size=1_500_000_000, priority=1),
    ]
    target = build_file_target(content_id="tt123:1:5", content_type="series")

    assert choose_file(files, target) is None


# ---------------------------------------------------------------------------
# sync() tests
# ---------------------------------------------------------------------------

class SyncQb(FakeQb):
    def __init__(self, torrents=None, files=None):
        super().__init__()
        self.torrents: dict[str, QbittorrentTorrent] = dict(torrents or {})
        self.files_by_hash: dict[str, list[QbittorrentFile]] = dict(files or {})
        self.fail_delete = False
        self.raise_get_torrents: Exception | None = None

    async def get_torrent(self, h):
        self.calls.append(("get", h))
        t = self.torrents.get(h)
        if t is None:
            for torrent in self.torrents.values():
                if torrent.match_key == h:
                    return torrent
        return t

    async def get_torrents(self, *, hashes=None, category=None, tag=None):
        self.calls.append(("torrents", tag))
        if self.raise_get_torrents is not None:
            raise self.raise_get_torrents
        result = []
        for t in self.torrents.values():
            if tag and tag not in t.tags:
                continue
            if hashes and t.hash not in hashes:
                continue
            result.append(t)
        return result

    async def get_files(self, h):
        self.calls.append(("files", h))
        return self.files_by_hash.get(h, [])

    async def set_file_priorities(self, h, idxs, p):
        if not idxs:
            return
        self.calls.append(("prio", h, tuple(idxs), p))
        for f in self.files_by_hash.get(h, []):
            if f.index in idxs:
                f.priority = p

    async def start(self, h):
        self.calls.append(("start", h))
        self._set_state(h, QbittorrentStateEnum.DOWNLOADING)

    async def stop(self, h):
        self.calls.append(("stop", h))
        self._set_state(h, QbittorrentStateEnum.STOPPED)

    async def delete(self, h, delete_files=True):
        self.calls.append(("delete", h, delete_files))
        if self.fail_delete:
            raise TorrentDownloadError("delete failed")
        self.torrents.pop(h, None)
        self.files_by_hash.pop(h, None)

    async def add_tags(self, h, tags):
        self.calls.append(("add_tags", h, tuple(tags)))
        t = self.torrents.get(h)
        if t is not None:
            self.torrents[h] = t.model_copy(update={"tags": sorted(set(t.tags) | set(tags))})

    async def remove_tags(self, h, tags):
        self.calls.append(("remove_tags", h, tuple(tags)))
        t = self.torrents.get(h)
        if t is not None:
            self.torrents[h] = t.model_copy(update={"tags": [x for x in t.tags if x not in tags]})

    def _set_state(self, h, state):
        t = self.torrents.get(h)
        if t is not None:
            self.torrents[h] = t.model_copy(update={"state": state})



class Env:
    """Shared fixtures for sync tests."""

    def __init__(self, tmp_path, qb, **svc_kw):
        self.cm = build_manager(tmp_path / "cache")
        self.downloads = tmp_path / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.qb = qb
        self.optimized: list[str] = []
        self.notified: list[tuple] = []
        self.logs = []
        svc = TorrentDownloadService(
            qb, self.cm, FakeLoggerFactory(), downloads_path=str(self.downloads), **svc_kw
        )
        orig_warning = svc.logger.warning
        orig_exception = svc.logger.exception
        def warning(msg, *a, **k):
            self.logs.append(("warn", msg % a if a else msg))
            orig_warning(msg, *a, **k)
        def exception(msg, *a, **k):
            import traceback
            self.logs.append(("exc", msg + " " + traceback.format_exc()))
            orig_exception(msg, *a, **k)
        svc.logger.warning = warning
        svc.logger.exception = exception
        self.svc = svc

    async def add_entry(self, h, idx, filename="S01E01.mkv", race_group=None, video_size=100, owner="owned", raised=False, file_index=0):
        key = self.cm.build_cache_key_from_parts(h, idx)
        await enqueue(self.cm, key, index=idx, race_group=race_group, filename=filename, video_size=video_size)
        self.cm.try_mark_downloading(key, attempt=1)
        self.cm.try_set_qb_mapping(
            key, file_index, f"Show/{filename}", QbittorrentOwnershipEnum(owner), raised
        )
        return key

    def dir_for(self, h: str, idx: int, filename: str) -> str:
        # matches qB file.name "Show/<filename>" under the default save_path
        return f"stremio-proxy/Show/{filename}"

    def write_for(self, h: str, idx: int, filename: str, content: bytes = b"x" * 100):
        return self.write_file(self.dir_for(h, idx, filename), content)

    def write_file(self, rel_path: str, content: bytes = b"x" * 100):
        path = self.downloads / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    def _build(qb, **kw):
        from tests.fakes.job_queue import FakeJobQueue

        queue = FakeJobQueue()
        env = Env(tmp_path, qb, job_queue=queue, **kw)
        env.optimized = queue.optimized
        return env
    return _build


def _owned_torrent(h="a" * 40, state="downloading", **kw):
    kw.setdefault("save_path", "/downloads/stremio-proxy")
    return make_torrent(h, ["stremio-proxy:owned"], state=state, **kw)


def _adopted_torrent(h="a" * 40, state="downloading", **kw):
    return make_torrent(h, ["user-personal", "stremio-proxy:adopted"], state=state, **kw)


def _files(*files):
    return list(files)


@pytest.mark.asyncio
async def test_sync_imports_completed_file_releases_and_deletes_single_file_torrent(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(progress=1.0, state="stalledUP", content_path="/downloads/" + env.dir_for("a" * 40, 1, "S01E01.mkv"))
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()

    e = env.cm.get_entry(key)
    assert e.status == CacheEntryStatusEnum.OPTIMIZING and e.size_bytes == 100
    assert (env.cm.base_dir / ("a" * 40) / "1.media").exists()
    assert env.optimized == [key]
    assert ("prio", "a" * 40, (0,), 0) in qb.calls
    assert ("delete", "a" * 40, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_waits_while_file_progress_below_one(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_file("incomplete/S/Show/S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", download_path="/downloads/incomplete/S", progress=0.5)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.5, priority=1)]

    await env.svc.sync()

    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.DOWNLOADING
    assert not any(c[0] in ("delete", "prio") for c in qb.calls)
    assert env.cm.get_entry(key).downloaded_bytes == 50


@pytest.mark.asyncio
async def test_sync_imports_completed_sibling_from_temp_while_torrent_incomplete(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1, file_index=0)
    env.write_file("incomplete/S/Show/S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", download_path="/downloads/incomplete/S", progress=0.6)
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E02.mkv", size=100, progress=0.2, priority=1),
    ]

    await env.svc.sync()

    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.OPTIMIZING
    assert ("prio", "a" * 40, (0,), 0) in qb.calls
    assert not any(c[0] == "delete" for c in qb.calls)


@pytest.mark.asyncio
async def test_sync_imports_from_temp_when_torrent_complete(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0, download_path="/downloads/incomplete")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()

    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.OPTIMIZING
    assert ("delete", "a" * 40, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_waits_when_state_moving_or_checking_even_if_progress_one(sync_env):
    for state in ("moving", "checkingUP"):
        qb = SyncQb()
        env = sync_env(qb)
        key = await env.add_entry("a" * 40, 1)
        env.write_for("a" * 40, 1, "S01E01.mkv")
        qb.torrents["a" * 40] = make_torrent("a" * 40, ["stremio-proxy:owned"], state=state, progress=1.0)
        qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
        await env.svc.sync()
        assert env.cm.get_entry(key).status == CacheEntryStatusEnum.DOWNLOADING
        assert not env.optimized


@pytest.mark.asyncio
async def test_sync_uses_torrent_hash_for_hybrid_downloads(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    v1 = "a" * 40
    hybrid_hash = "b" * 40
    key = await env.add_entry(v1, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents[hybrid_hash] = make_torrent(hybrid_hash, ["stremio-proxy:owned"], state="stalledUP", progress=1.0, infohash_v1=v1)
    qb.files_by_hash[hybrid_hash] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()

    assert ("prio", hybrid_hash, (0,), 0) in qb.calls
    assert ("delete", hybrid_hash, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_content_path_match_uses_exact_basename(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    # file.name S01E01.mkv => local "S01E01.mkv" only (save_path fallback)
    env.write_file("stremio-proxy/S/S01E01.mkv")
    env.write_file("stremio-proxy/S/1.mkv", b"y" * 100)
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0, content_path="/downloads/stremio-proxy/S/1.mkv", save_path="/downloads/stremio-proxy/S")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()

    media = env.cm.base_dir / ("a" * 40) / "1.media"
    assert media.read_bytes() == b"x" * 100  # not the 1.mkv content


@pytest.mark.asyncio
async def test_sync_path_outside_downloads_rejected(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0, save_path="/other/path")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    await env.svc.sync()
    # SAFE_FILE_NAMES=False: qBittorrent flattens file names at save_path root
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0, save_path="/other/path")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()

    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.FAILED
    assert not env.optimized

    # traversal rejected
    qb2 = SyncQb()
    env2 = sync_env(qb2)
    key2 = await env2.add_entry("a" * 40, 1)
    (env2.downloads.parent / "secret.mkv").write_bytes(b"z" * 100)
    qb2.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0, save_path="/downloads/../")
    qb2.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="secret.mkv", size=100, progress=1.0, priority=1)]
    await env2.svc.sync()
    assert not any("secret" in str(p) for p in env2.cm.base_dir.rglob("*.media"))


@pytest.mark.asyncio
async def test_sync_does_not_delete_owned_torrent_while_other_entry_active(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    k1 = await env.add_entry("a" * 40, 1, file_index=0)
    k2 = await env.add_entry("a" * 40, 2, filename="S01E02.mkv", file_index=1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", progress=0.7)
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E02.mkv", size=100, progress=0.2, priority=1),
    ]

    await env.svc.sync()

    assert ("prio", "a" * 40, (0,), 0) in qb.calls
    assert not any(c[0] == "delete" for c in qb.calls)


@pytest.mark.asyncio
async def test_sync_deletes_when_last_entry_done_and_other_files_zero(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    k1 = await env.add_entry("a" * 40, 1, file_index=0)
    k2 = await env.add_entry("a" * 40, 2, filename="S01E02.mkv", file_index=1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", progress=0.7)
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E02.mkv", size=100, progress=0.0, priority=0),
    ]

    await env.svc.sync()

    # k2 still DOWNLOADING with prio 0 -> in-flight entry keeps the torrent
    assert not any(c[0] == "delete" for c in qb.calls)

    env.cm.try_mark_cancelled(k2, "x")
    qb.calls.clear()
    await env.svc.sync()
    # release of cancelled k2? k2 has qb_owner -> sweep will release and clear.
    # After sweep k1 is OPTIMIZING (not inflight), files all zero -> delete.
    assert any(c[0] == "delete" for c in qb.calls)
    assert env.cm.get_entry(k2).qb_owner is None


@pytest.mark.asyncio
async def test_sync_stall_only_in_download_activity_and_ignores_queued_checking_moving(sync_env):
    for state, should_fail in [("queuedDL", False), ("checkingDL", False), ("moving", False), ("stalledDL", True), ("weird", True)]:
        qb = SyncQb()
        env = sync_env(qb)
        key = await env.add_entry("a" * 40, 1)
        env.cm.try_mark_progress(key, 0, 100, 0.0, 0.0, advance_clock=False)
        env.cm._write_entry(key, env.cm.get_entry(key).model_copy(update={"last_progress_at": time.time() - 3600}))
        qb.torrents["a" * 40] = _owned_torrent(state=state, progress=0.1, has_metadata=True)
        qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]

        await env.svc.sync()

        e = env.cm.get_entry(key)
        assert (e.status == CacheEntryStatusEnum.FAILED) is should_fail, state
        if should_fail:
            assert ("prio", "a" * 40, (0,), 0) in qb.calls and ("delete", "a" * 40, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_stall_uses_subsecond_last_progress_precision(sync_env):
    """Regression: on MariaDB FLOAT timestamps at epoch ~1.8e9 rounded by up to 64 s,
    failing a download that had just made progress. DOUBLE storage must preserve
    the sub-second timestamp the stall check compares against."""
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    progress_at = time.time() - 560  # inside the 600 s stall window
    env.cm._write_entry(key, env.cm.get_entry(key).model_copy(update={"last_progress_at": progress_at}))
    assert env.cm.get_entry(key).last_progress_at == pytest.approx(progress_at, abs=1e-6)
    qb.torrents["a" * 40] = _owned_torrent(state="stalledDL", progress=0.1, has_metadata=True)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]

    await env.svc.sync()

    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.DOWNLOADING


@pytest.mark.asyncio
async def test_sync_error_states_fail_and_release(sync_env):
    for state in ("error", "missingFiles"):
        qb = SyncQb()
        env = sync_env(qb)
        key = await env.add_entry("a" * 40, 1)
        qb.torrents["a" * 40] = _owned_torrent(state=state)
        qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
        await env.svc.sync()
        e = env.cm.get_entry(key)
        assert e.status == CacheEntryStatusEnum.FAILED
        assert e.qb_owner is None
        assert ("delete", "a" * 40, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_stopped_owned_restarted_and_adopted_left_alone(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    k_owned = await env.add_entry("a" * 40, 1)
    qb.torrents["a" * 40] = _owned_torrent(state="stoppedDL")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
    await env.svc.sync()
    assert ("start", "a" * 40) in qb.calls
    assert env.cm.get_entry(k_owned).status == CacheEntryStatusEnum.DOWNLOADING

    qb2 = SyncQb()
    env2 = sync_env(qb2)
    k_adopted = await env2.add_entry("b" * 40, 1, owner="adopted")
    qb2.torrents["b" * 40] = make_torrent("b" * 40, ["stremio-proxy:adopted"], state="stoppedDL")
    qb2.files_by_hash["b" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
    await env2.svc.sync()
    assert not any(c[0] == "start" for c in qb2.calls)
    assert env2.cm.get_entry(k_adopted).status == CacheEntryStatusEnum.DOWNLOADING


@pytest.mark.asyncio
async def test_sync_on_download_failed_only_when_try_mark_failed_true(sync_env, monkeypatch):
    qb = SyncQb()
    env = sync_env(qb)
    notified = []

    class Prefetch:
        async def on_download_failed(self, content_type, content_id, category):
            notified.append((content_type, content_id))

    env.svc.next_episode_prefetch_service = Prefetch()
    key = await env.add_entry("a" * 40, 1)
    env.cm._write_entry(key, env.cm.get_entry(key).model_copy(update={"content_id": "tt1:1:1", "content_type": "series"}))
    qb.torrents["a" * 40] = _owned_torrent(state="error")
    await env.svc.sync()
    assert notified == [("series", "tt1:1:1")]
    # already failed -> second pass does nothing, no second notification
    await env.svc.sync()
    assert notified == [("series", "tt1:1:1")]


@pytest.mark.asyncio
async def test_sync_loser_cancelled_only_when_target_reached(sync_env):
    qb = SyncQb()
    env = sync_env(qb, timings=TorrentTimings(race_target=2))
    k1 = await env.add_entry("a" * 40, 1, race_group="tt9:1:1")
    k2 = await env.add_entry("b" * 40, 1, race_group="tt9:1:1")
    for h, key in (("a" * 40, k1), ("b" * 40, k2)):
        qb.torrents[h] = _owned_torrent(h, state="downloading", progress=0.5)
        qb.files_by_hash[h] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.5, priority=1)]
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent("a" * 40, state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]

    await env.svc.sync()
    assert env.cm.get_entry(k2).status == CacheEntryStatusEnum.DOWNLOADING  # target 2 not reached

    env.cm.mark_optimizing(k2, 50)
    qb.torrents["b" * 40] = make_torrent("b" * 40, ["stremio-proxy:owned"], state="stalledUP", progress=1.0)
    qb.files_by_hash["b" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    # k1 is OPTIMIZING, k2 not yet counted -> target reached after k2 ready check via mark_optimizing done above
    env.cm.mark_optimizing(k1, 50)
    await env.svc.sync()
    # nothing to cancel anymore (both optimizing)


@pytest.mark.asyncio
async def test_sync_cancels_loser_when_winner_completes(sync_env):
    qb = SyncQb()
    env = sync_env(qb, timings=TorrentTimings(race_target=1))
    k1 = await env.add_entry("a" * 40, 1, race_group="tt9:1:1")
    k2 = await env.add_entry("b" * 40, 1, race_group="tt9:1:1")
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent("a" * 40, state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    qb.torrents["b" * 40] = _owned_torrent("b" * 40, state="downloading", progress=0.2)
    qb.files_by_hash["b" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.2, priority=1)]

    await env.svc.sync()

    assert env.cm.get_entry(k1).status == CacheEntryStatusEnum.OPTIMIZING
    assert env.cm.get_entry(k2).status == CacheEntryStatusEnum.CANCELLED
    assert ("prio", "b" * 40, (0,), 0) in qb.calls
    # loser torrent still has no other inflight entry (only k1 OPTIMIZING) and all files zero -> deleted
    assert ("delete", "b" * 40, True) in qb.calls


@pytest.mark.asyncio
async def test_sync_adopted_release_respects_raised_priority_and_shared_infohash(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    h = "a" * 40
    k1 = await env.add_entry(h, 1, owner="adopted", raised=False)
    k2 = await env.add_entry(h, 2, filename="S01E02.mkv", owner="adopted", raised=False, file_index=1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents[h] = make_torrent(h, ["user-personal", "stremio-proxy:adopted"], state="downloading", progress=0.5)
    qb.files_by_hash[h] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1),
        QbittorrentFile(index=1, name="Show/S01E02.mkv", size=100, progress=0.2, priority=1),
    ]
    await env.svc.sync()
    assert not any(c[0] == "prio" for c in qb.calls)  # raised=False -> user priority untouched
    assert not any(c[0] == "remove_tags" for c in qb.calls)  # k2 still in flight

    # last entry: remove tags but never delete
    env.cm.try_mark_cancelled(k2, "x")
    qb.calls.clear()
    await env.svc.sync()
    assert not any(c[0] == "delete" for c in qb.calls)
    remove = [c for c in qb.calls if c[0] == "remove_tags"]
    assert remove and "stremio-proxy:adopted" in remove[0][2]


@pytest.mark.asyncio
async def test_sync_adopted_raised_priority_released_on_failure(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    k1 = await env.add_entry("a" * 40, 1, owner="adopted", raised=True)
    qb.torrents["a" * 40] = make_torrent("a" * 40, ["user-personal", "stremio-proxy:adopted"], state="error")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
    await env.svc.sync()
    assert ("prio", "a" * 40, (0,), 0) in qb.calls
    assert any(c[0] == "remove_tags" for c in qb.calls)
    assert not any(c[0] == "delete" for c in qb.calls)
    assert env.cm.get_entry(k1).qb_owner is None


@pytest.mark.asyncio
async def test_sync_metadata_timeout_fails_entry_and_deletes_owned(sync_env):
    qb = SyncQb()
    env = sync_env(qb, timings=TorrentTimings(metadata_timeout_seconds=10))
    key = await env.add_entry("a" * 40, 1)
    env.cm._write_entry(key, env.cm.get_entry(key).model_copy(update={"claimed_at": time.time() - 100}))
    qb.torrents["a" * 40] = _owned_torrent(state="metaDL", has_metadata=False)
    qb.files_by_hash["a" * 40] = []
    await env.svc.sync()
    e = env.cm.get_entry(key)
    assert e.status == CacheEntryStatusEnum.FAILED
    assert ("delete", "a" * 40, True) in qb.calls
    assert e.qb_owner is None


@pytest.mark.asyncio
async def test_sync_missing_tag_fails_and_notifies(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    qb.torrents["a" * 40] = make_torrent("a" * 40, ["user-removed-tags"], state="downloading")
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
    await env.svc.sync()
    e = env.cm.get_entry(key)
    assert e.status == CacheEntryStatusEnum.FAILED and e.qb_owner is None
    assert e.last_error == "torrent scomparso da qBittorrent"


@pytest.mark.asyncio
async def test_sync_import_runs_in_thread(sync_env, monkeypatch):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    threads = []
    original = env.cm.import_completed_file

    def spy(*a, **k):
        threads.append(threading.current_thread())
        return original(*a, **k)

    monkeypatch.setattr(env.cm, "import_completed_file", spy)
    await env.svc.sync()
    assert threads and threads[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_sync_delete_failure_leaves_torrent_for_next_pass(sync_env):
    qb = SyncQb()
    qb.fail_delete = True
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    await env.svc.sync()
    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.OPTIMIZING
    assert not any(c[0] == "delete" and c[2] is False for c in qb.calls)


@pytest.mark.asyncio
async def test_sync_orphan_owned_deleted_only_after_grace_and_adopted_detagged(sync_env):
    qb = SyncQb()
    env = sync_env(qb, timings=TorrentTimings(orphan_grace_seconds=600))
    now = int(time.time())
    qb.torrents["c" * 40] = make_torrent("c" * 40, ["stremio-proxy:owned"], state="stoppedDL", added_on=now)
    qb.torrents["d" * 40] = make_torrent("d" * 40, ["stremio-proxy:owned"], state="stoppedDL", added_on=now - 3600)
    qb.torrents["e" * 40] = make_torrent("e" * 40, ["user", "stremio-proxy:adopted", "sp-g:stremio-proxy:x"], state="stoppedDL", added_on=now - 3600)
    await env.svc.sync()
    assert not any(c[0] == "delete" and c[1] == "c" * 40 for c in qb.calls)
    assert ("delete", "d" * 40, True) in qb.calls
    assert not any(c[0] == "delete" and c[1] == "e" * 40 for c in qb.calls)
    remove = [c for c in qb.calls if c[0] == "remove_tags" and c[1] == "e" * 40]
    assert remove and "stremio-proxy:adopted" in remove[0][2]


@pytest.mark.asyncio
async def test_sync_noops_when_qbittorrent_unreachable(sync_env):
    qb = SyncQb()
    qb.raise_get_torrents = RuntimeError("unreachable")
    # QbittorrentError/HTTPError are caught inside sync and log only
    from stremio_http_proxy.client.qbittorrent_client import QbittorrentError
    qb.raise_get_torrents = QbittorrentError("down")
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    await env.svc.sync()
    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.DOWNLOADING


@pytest.mark.asyncio
async def test_sync_skips_when_infohash_lock_busy(sync_env):
    class BusyRedis:
        async def acquire_lock(self, key, token, ttl):
            return False
        async def release_lock(self, key, token):
            return False

    qb = SyncQb()
    env = sync_env(qb, redis_cache_manager=BusyRedis())
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv")
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=1.0, priority=1)]
    await env.svc.sync()
    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.DOWNLOADING


@pytest.mark.asyncio
async def test_sync_min_size_rejection(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.write_for("a" * 40, 1, "S01E01.mkv", b"x" * 10)
    qb.torrents["a" * 40] = _owned_torrent(state="stalledUP", progress=1.0)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=10, progress=1.0, priority=1)]
    await env.svc.sync()
    assert env.cm.get_entry(key).status == CacheEntryStatusEnum.FAILED
    assert not env.optimized


@pytest.mark.asyncio
async def test_sync_cancelled_entry_with_mapping_gets_released_then_cleared(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", progress=0.1)
    qb.files_by_hash["a" * 40] = [QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1)]
    env.cm.try_mark_cancelled(key, "race_lost")
    await env.svc.sync()
    assert ("prio", "a" * 40, (0,), 0) in qb.calls
    assert ("delete", "a" * 40, True) in qb.calls
    e = env.cm.get_entry(key)
    assert e.qb_owner is None and e.qb_file_index is None
    qb.calls.clear()
    await env.svc.sync()
    assert not any(c[0] in ("prio", "delete", "get", "files", "remove_tags") for c in qb.calls)


@pytest.mark.asyncio
async def test_sync_cancelled_entry_torrent_gone_just_clears_mapping(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = await env.add_entry("a" * 40, 1)
    env.cm.try_mark_cancelled(key, "race_lost")
    await env.svc.sync()
    assert env.cm.get_entry(key).qb_owner is None
    assert not any(c[0] in ("prio", "delete") for c in qb.calls)


@pytest.mark.asyncio
async def test_sync_pending_adoption_without_tag_is_found_and_mapped(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = env.cm.build_cache_key_from_parts("a" * 40, 1)
    await enqueue(env.cm, key, index=1, filename="S01E01.mkv", video_size=100)
    env.cm.try_mark_downloading(key, attempt=1)
    # submit() ran before metadata: owner stored, no tag yet
    env.cm.try_set_qb_mapping(key, None, None, QbittorrentOwnershipEnum.ADOPTED, False)
    qb.torrents["a" * 40] = make_torrent("a" * 40, ["user-personal"], state="downloading")
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.2, priority=0),
    ]

    await env.svc.sync()

    e = env.cm.get_entry(key)
    assert e.status == CacheEntryStatusEnum.DOWNLOADING
    assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_file_index == 0
    assert e.qb_raised_priority is True
    assert ("prio", "a" * 40, (0,), 1) in qb.calls
    add = [c for c in qb.calls if c[0] == "add_tags"]
    assert add and add[0][2][0] == "stremio-proxy:adopted"
    assert "stremio-proxy:adopted" in qb.torrents["a" * 40].tags


@pytest.mark.asyncio
async def test_sync_prepares_owned_pending_with_zero_others_only_when_first(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    k1 = env.cm.build_cache_key_from_parts("a" * 40, 1)
    k2 = env.cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(env.cm, k1, index=1, filename="S01E01.mkv"); await enqueue(env.cm, k2, index=2, filename="S01E02.mkv")
    env.cm.try_mark_downloading(k1, attempt=1); env.cm.try_mark_downloading(k2, attempt=1)
    env.cm.try_set_qb_mapping(k1, None, None, QbittorrentOwnershipEnum.OWNED, False)
    env.cm.try_set_qb_mapping(k2, None, None, QbittorrentOwnershipEnum.OWNED, False)
    qb.torrents["a" * 40] = _owned_torrent(state="downloading", progress=0.1)
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.1, priority=1),
        QbittorrentFile(index=1, name="Show/S01E02.mkv", size=100, progress=0.1, priority=1),
    ]

    await env.svc.sync()

    # exactly one entry (the first processed) zeroes the other file after stopping
    seq = [c[0] for c in qb.calls]
    assert seq.count("stop") == 1 and seq.index("stop") < seq.index("prio")
    zeros = [c for c in qb.calls if c[0] == "prio" and c[3] == 0]
    assert len(zeros) == 1
    assert env.cm.get_entry(k1).qb_file_index == 0
    assert env.cm.get_entry(k2).qb_file_index == 1
    assert ("prio", "a" * 40, (0,), 1) in qb.calls
    assert ("prio", "a" * 40, (1,), 1) in qb.calls


@pytest.mark.asyncio
async def test_sync_pending_adoption_ambiguous_file_fails_without_tags(sync_env):
    qb = SyncQb()
    env = sync_env(qb)
    key = env.cm.build_cache_key_from_parts("a" * 40, 1)
    await enqueue(env.cm, key, index=1, filename="other.mkv", video_size=None)
    env.cm.try_mark_downloading(key, attempt=1)
    env.cm.try_set_qb_mapping(key, None, None, QbittorrentOwnershipEnum.ADOPTED, False)
    qb.torrents["a" * 40] = make_torrent("a" * 40, ["user-personal"], state="downloading")
    qb.files_by_hash["a" * 40] = [
        QbittorrentFile(index=0, name="A.mkv", size=100, progress=0.1, priority=1),
        QbittorrentFile(index=1, name="B.mkv", size=100, progress=0.1, priority=1),
    ]

    await env.svc.sync()

    e = env.cm.get_entry(key)
    assert e.status == CacheEntryStatusEnum.FAILED and e.qb_owner is None
    assert not any(c[0] in ("add_tags", "delete", "prio") for c in qb.calls)
