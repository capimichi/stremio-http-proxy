# Download torrent via qBittorrent — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Also write this plan to `docs/slim-superpowers/plans/2026-12-30-qbittorrent-torrent-downloads.md` in `~/workspace/stremio-http-proxy` before starting.

**Goal:** Move torrent cache downloads out of `DownloadMediaTask` (Celery worker streaming TorrServer `/stream`) into qBittorrent, driven by a submit call from the worker and a periodic sync task that imports completed files into the cache, releases finished files, cleans up, and enforces a per-episode race of N candidates.

**Architecture:**
- New `QbittorrentClient` (stateless httpx wrapper around `/api/v2`; a fresh `httpx.AsyncClient` per call, SID cookie kept as a string so it survives `asyncio.run()` loops) and `TorrentDownloadService` (`submit(cache_key)` + `sync()`).
- `DownloadMediaTask` keeps HTTP/HLS branches; its torrent branch calls `TorrentDownloadService.submit()` and returns; a new `QbittorrentSyncTask` (Celery beat every 30 s) calls `sync()`.
- Cache entries gain qBittorrent mapping fields (`qb_file_index`, `qb_rel_path`, `qb_owner`, `qb_raised_priority`, `race_group`, `source_filename`, `source_video_size`) and a new status `CANCELLED`. All state transitions that race (cancel vs mark_downloading/progress/mapping) become conditional SQL `UPDATE ... WHERE status IN (...)`.
- Redis locks (token + Lua release, fresh Redis client per asyncio.run) per infohash in submit/sync and for the sync pass.
- Race applies only to prefetch and season cache (`race_group` set there, never by manual playback); losers are cancelled only when the race group reaches `PREFETCH_TARGET_COMPLETED_PER_EPISODE`.
- **Hardlink-safe worker layout:** the worker keeps the `/app/var` bind **and** mounts the common host ancestor `/mnt/wd` at `/mnt/wd` (one mount covering both the cache dir `/mnt/wd/stremio_http_proxy/var/cache` and downloads `/mnt/wd/downloads`). Two sibling binds (`/app/var` + `/downloads`) give EXDEV on `os.link()` even on the same ext4, so `import_completed_file` resolves its link/replace operations through `CACHE_HARDLINK_BASE=/mnt/wd/stremio_http_proxy/var/cache` (same mount as the source); the `/app/var` view of the same host directory sees the same inode. The copy is done in `asyncio.to_thread`, writes to `.media.import`, cleans it on failure, and the sync lock TTL is `max(interval*4, 600)` (the hardlink path takes seconds; a crash mid-pass freezes sync for at most 10 minutes, and the per-infohash lock is 300 s).
- HLS/HTTP branches and TorrServer playback are unchanged. Infra: qBittorrent is already re-activated in `capimichi-home` (commit `3854159`); only the proxy role needs the shared network, the `/mnt/wd` worker bind and env vars.

**Tech Stack:** Python 3.12, httpx, Celery + Beat, Redis (redis.asyncio), SQLAlchemy 2 + Alembic (MariaDB prod / SQLite tests), injector DI, pytest + pytest-asyncio.

## Global Constraints

- No config classes/files: read all env vars in `stremio_http_proxy/container/default_container.py` and pass values into constructors.
- Managers in `manager/`, services in `service/`, controllers talk to services only; models are Pydantic in `model/`, persistent entities in `entity/`; enums `StrEnum` in `enum/`; every `__init__.py` stays empty.
- Never use raw strings for domain states/options: add `Enum`s (`QbittorrentOwnershipEnum`, `QbittorrentStateEnum`).
- Follow the existing `AbstractPeriodicTask` + `@shared_task` + `DefaultContainer.get()` pattern (see `cleanup_cache_task.py`).
- Do not commit or push unless the user asks. Never commit `.env` or secrets.
- Tests run with `pytest`; use `httpx.MockTransport` for client tests, real SQLite via `CacheManager(tmp_path, DbManager(tmp_path/"cache.sqlite"), 7, 20, LoggerFactory(...))` (pattern in `tests/test_cache_manager.py` `build_manager`).

## Design facts (verified against qBittorrent 5.3.1 in a local probe container)

- Add param to start stopped: `stopped=true`; actions `torrents/start`, `torrents/stop`, `torrents/delete` (`hashes=...&deleteFiles=true`), `torrents/filePrio` (`hash=...&id=0|1|..&priority=0|1`), `torrents/files?hash=`, `torrents/info`, `torrents/add` (multipart for `.torrent`, form `urls=` for magnet), `torrents/createCategory`, `torrents/createTags`/`addTags`/`removeTags`.
- `/api/v2/torrents/add` returns HTTP 200 with body `Fails.` on some errors (and `Ok.` on success): the client must check the body, not only the status.
- Magnet added stopped has no metadata (`torrents/files` empty, `total_size=-1`): it must be started to fetch metadata; once metadata arrives qB starts downloading immediately, so the preparing step must `stop` before touching file priorities, then `start` the selected file only. A `.torrent` added stopped has files immediately.
- `torrents/add` does not accept `filePriorities` until metadata is already cached. File IDs are 0-based in `torrents/files`.
- With `temp_path_enabled=true` (prod `qBittorrent.conf` has `Downloads\TempPathEnabled=true`, `/downloads/incomplete/`) and per-torrent `savepath=/downloads/stremio-proxy` + autoTMM off (verified in probe): while downloading, `content_path=/downloads/incomplete/Sintel`; a torrent whose only selected file completes is moved to `save_path` (`/downloads/stremio-proxy/Sintel/Sintel.mp4`) and becomes `stalledUP`; a torrent with two active files keeps the first completed file in `incomplete/` until the whole torrent completes. Therefore import looks in `save_path` first and falls back to `download_path` whenever the file itself is complete (`file.progress >= 1.0`) and state is not `moving`/`checking*`, even if `torrent.progress < 1` (see the Season packs bullet and the Task 5 completed gate).
- `progress` in `torrents/files` is per file; `torrents/info` also has `has_metadata`, `infohash_v1`, `content_path`, `download_path`, `save_path`, `added_on`, `dlspeed`, `state`, `tags` (comma+space separated). For hybrid v1+v2 torrents `hash` is the v1 hash and `infohash_v1` equals it; for v2-only torrents `infohash_v1` is empty — every qB call after lookup uses `torrent.hash`, never the normalized infohash string.
- **Season packs + `TempPathEnabled`:** a completed selected file stays in `/downloads/incomplete/...` until the whole torrent completes. To avoid an episode waiting for a slow sibling, import reads a file from `download_path` as soon as `file.progress >= 1.0` (bytes verified by libtorrent) and state is not `moving`/`checking*`, even if `torrent.progress < 1`; `save_path` is still checked first because qB moves completed single-file torrents there. Tradeoff: on a multi-file torrent qB may later move/rename its incomplete file after we hardlinked it — the hardlink keeps the imported inode valid, and the torrent-side copy is deleted together with the torrent.
- `qBittorrent 5.3.1` states: `stoppedDL/stoppedUP` (5.x names), `metaDL`, `queuedDL/queuedUP`, `checkingDL/checkingUP/checkingResumeData/allocating`, `downloading/forcedDL`, `stalledDL`, `moving`, `stalledUP/uploading/forcedUP`, older `pausedDL/pausedUP` (map `pausedDL` → STOPPED; `pausedUP` is a legacy seeding-paused name, map to SEEDING).
- Auth: POST `/api/v2/auth/login` form `username,password`, answer `Ok.` + cookie `SID`; header `Referer: <base>/` required on every call; 403 means re-login.
- `TempPathEnabled` + `savepath` + `autoTMM=false` is already confirmed by the probe: no extra toggle needed. `append_extension`/`preallocate_all` are off by default; import is therefore gated on `file.progress >= 1.0` and state checks (Task 5), so a preallocated file can never be imported early.
- TorrServer `file_stats` `id`s are 1-based over files sorted by path; the cache key index is that id. qBittorrent file ids are 0-based libtorrent order.
- qBittorrent is already re-activated in `capimichi-home` (commit `3854159`, healthy on the host). Its WebUI is behind `ip_auth_middleware` on Traefik only; inside the `qbittorrent` docker network `http://qbittorrent:8080` is direct.
- `DbManager.__init__` runs `alembic upgrade head` automatically (serve/worker/beat each construct it), so a container restart applies the migration. Still run the migration explicitly once before scaling/recreating containers (Task 9/10) to avoid 4 containers racing on DDL.

## File structure

- Create `stremio_http_proxy/enum/qbittorrent_ownership_enum.py` — `OWNED="owned"`, `ADOPTED="adopted"`.
- Create `stremio_http_proxy/enum/qbittorrent_state_enum.py` — `QbittorrentStateEnum` with `from_state(cls, raw)` and predicates `is_stopped`, `is_meta_pending`, `is_downloading_activity` (DOWNLOADING/STALLED/UNKNOWN), `is_healthy_waiting` (QUEUED/CHECKING/META), `is_error` (ERROR: qB `error`/`missingFiles`), `is_seeding`, `is_moving`.
- Create `stremio_http_proxy/model/qbittorrent_torrent.py`, `stremio_http_proxy/model/qbittorrent_file.py` (Pydantic).
- Create `stremio_http_proxy/client/qbittorrent_client.py` — `QbittorrentClient`, `QbittorrentError`.
- Create `stremio_http_proxy/service/torrent_download_service.py` — `TorrentDownloadService`, `TorrentDownloadError`.
- Create `stremio_http_proxy/task/qbittorrent_sync_task.py` — periodic task calling `sync()`.
- Modify `stremio_http_proxy/enum/cache_entry_status_enum.py` — add `CANCELLED = "cancelled"`.
- Modify `stremio_http_proxy/model/cache_entry.py` — add `qb_file_index: int | None`, `qb_rel_path: str | None`, `qb_owner: QbittorrentOwnershipEnum | None`, `qb_raised_priority: bool = False`, `race_group: str | None`, `source_filename: str | None`, `source_video_size: int | None`.
- Modify `stremio_http_proxy/model/download_job.py` — add `race_group: str | None = None`, `filename: str | None = None`, `video_size: int | None = None`.
- Modify `stremio_http_proxy/service/next_episode_prefetch_service.py` — note existing fields are `progress_percent` / `expected_bytes` / `downloaded_bytes` / `last_progress_at` on the model class `model.cache_entry.CacheEntry`, imported in `cache_manager.py` as `CacheEntryModel` (DB entity: `entity.cache_entry.CacheEntry`, imported as `CacheEntryRecord`).
- Modify `stremio_http_proxy/entity/cache_entry.py` + create `alembic/versions/009_add_qbittorrent_fields.py` (down_revision `008_fail_legacy_processing`, `batch_alter_table`) — columns `qb_file_index Integer`, `qb_rel_path Text`, `qb_owner String(16)`, `qb_raised_priority Boolean server_default=sa.false() nullable=False`, `race_group String(128)`, `source_filename Text`, `source_video_size BigInteger`, index `ix_cache_entries_race_group(race_group)`.
- Modify `stremio_http_proxy/manager/redis_cache_manager.py` — add `acquire_lock(key, token, ttl_seconds) -> bool`, `release_lock(key, token) -> bool`, `is_locked(key) -> bool`, each creating and closing its own `aioredis.Redis` client (`async with aioredis.from_url(...) as client`) so they work inside fresh `asyncio.run` loops of Celery tasks; Lua release `if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end`; fail-open when disabled (acquire returns True).
- Modify `stremio_http_proxy/manager/cache_manager.py`:
  - `_to_model`/`_update_record` map the 7 new fields.
  - Atomic conditional helpers built on `update(CacheEntryRecord).where(...)` (SQLAlchemy `update`, returns rowcount):
    - `try_mark_downloading(cache_key, attempt) -> CacheEntryModel | None` — allowed: `QUEUED`, `FAILED`, `MISSING`, `DOWNLOADING` (**not** `CANCELLED`, `READY`, `OPTIMIZING`). Returns None if rowcount 0. `mark_downloading` remains for existing callers but `_execute_locked` uses `try_mark_downloading`.
    - `try_mark_cancelled(cache_key, reason, allowed=(QUEUED, DOWNLOADING)) -> bool`.
    - `try_mark_progress(cache_key, downloaded_bytes, expected_bytes, pct, speed, advance_clock: bool) -> bool` — WHERE status = DOWNLOADING; when `advance_clock=False` keeps `last_progress_at`.
    - `try_set_qb_mapping(cache_key, qb_file_index, qb_rel_path, qb_owner, qb_raised_priority, allowed=(QUEUED, DOWNLOADING)) -> bool`.
    - `try_mark_optimizing(cache_key, size_bytes, allowed=(DOWNLOADING,)) -> bool` (keeps `mark_optimizing` for HTTP/HLS).
    - `try_mark_failed(cache_key, error, attempt=None, allowed=(QUEUED, DOWNLOADING)) -> bool`.
  - `import_completed_file(cache_key, src_path, hardlink_base: str | None = None) -> int`: target dir = `hardlink_base/<infohash>` if `hardlink_base` else the media dir; staging file = `<target_dir>/<idx>.media.import`; `os.link(src, staging)`; on `OSError` (incl. EXDEV) `shutil.copy2(src, staging)`; on any exception `staging.unlink(missing_ok=True)` and re-raise; only after the try/except succeeds (never inside `finally`, otherwise a partial file would be renamed too) `staging.replace(<target_dir>/<idx>.media)` (same mount → atomic). Source is never moved/deleted. Synchronous function; `sync()` calls it via `asyncio.to_thread`.
  - `clear_qb_mapping(cache_key) -> bool`: conditional `UPDATE ... SET qb_file_index=NULL, qb_rel_path=NULL, qb_owner=NULL, qb_raised_priority=false WHERE cache_key=... AND status IN (CANCELLED, FAILED)` (used after a release so the sweep never re-processes a row and a future torrent with the same infohash is never touched by stale data).
  - `mark_cancelled` kept as thin wrapper for tests.
  - `get_entries_by_race_group(race_group)`, `list_active_entries_by_infohash(infohash)` (status in QUEUED/DOWNLOADING/OPTIMIZING — used by orphan cleanup), `list_inflight_entries_by_infohash(infohash)` (QUEUED/DOWNLOADING only — used before deleting/detagging a torrent that may feed another episode), `count_ready_or_optimizing_for_race_group(race_group)` (status in OPTIMIZING/READY).
  - `is_candidate_attempted`: `CANCELLED` returns False.
- Modify `stremio_http_proxy/service/download_queue_service.py` — accept `race_group: str | None = None`, `filename: str | None = None`, `video_size: int | None = None`; **do not default `race_group` to `content_id`**; pass to `DownloadJob`; `CacheManager.enqueue_download`: for an **active** entry (QUEUED/DOWNLOADING/OPTIMIZING) keep the existing `race_group` and all `qb_*` fields untouched (only fill `source_filename`/`source_video_size` if currently None) — a manual `/play` on a prefetched episode must not wipe its race_group or mapping; only when re-enqueueing an **inactive** entry (MISSING/FAILED/CANCELLED/DELETED) copy `race_group=job.race_group`, `source_filename=job.filename`, `source_video_size=job.video_size` and reset `qb_file_index/qb_rel_path/qb_owner` to None and `qb_raised_priority` to False.
- Modify `stremio_http_proxy/service/next_episode_prefetch_service.py` — call `enqueue_download(..., race_group=content_id, filename=candidate.get("filename"), video_size=candidate.get("video_size"))`; ctor param `race_candidates: int = 1`; limit = `max(needed, race_candidates)`; pass `filename`/`video_size` from candidates.
- Modify `stremio_http_proxy/controller/playback_controller.py` — pass `filename` and `video_size` (query params already on `play`) to `_enqueue_downloads_in_background` → `enqueue_download(..., filename=..., video_size=...)`; no `race_group`.
- Modify `stremio_http_proxy/task/download_media_task.py` — torrent branch → `submit()`; use `try_mark_downloading` (abort if None: cancels win); remove `_download_torrent`.
- Modify `stremio_http_proxy/worker.py` (include + route `default`), `stremio_http_proxy/beat.py` (schedule), `stremio_http_proxy/container/default_container.py` (env vars + bindings + registry), `.env.example`.
- Env vars in `default_container.py`: `QBITTORRENT_URL` (default `""`), `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD`, `QBITTORRENT_CATEGORY` (`stremio-proxy`), `QBITTORRENT_SAVE_PATH` (`/downloads/stremio-proxy`, path as seen by qBittorrent), `QBITTORRENT_DOWNLOADS_PATH` (`/downloads`, local mount of qB's `/downloads`; in prod `/mnt/wd/downloads`), `CACHE_HARDLINK_BASE` (default `""`; in prod `/mnt/wd/stremio_http_proxy/var/cache`), `QBITTORRENT_TIMEOUT_SECONDS` (`15`), `QBITTORRENT_SYNC_INTERVAL_SECONDS` (`30`), `QBITTORRENT_STALL_SECONDS` (`600`), `QBITTORRENT_METADATA_TIMEOUT_SECONDS` (`300`), `QBITTORRENT_METADATA_WAIT_SECONDS` (`5`), `QBITTORRENT_ORPHAN_GRACE_SECONDS` (`600`), `TORRENT_RACE_CANDIDATES` (`2`).
- Infra (`~/workspace/capimichi-home`, qBittorrent already active): `roles/stremio_http_proxy/defaults/main.yml`, `templates/.env.j2` (uses `vault_qbittorrent_webui_username` / `vault_qbittorrent_webui_password`), `templates/docker-compose.override.yml.j2`, `tasks/main.yml`.

---

### Task 1: Enums, model/entity fields and migration 009

**Files:**
- Create: `stremio_http_proxy/enum/qbittorrent_ownership_enum.py`, `stremio_http_proxy/enum/qbittorrent_state_enum.py`
- Modify: `stremio_http_proxy/enum/cache_entry_status_enum.py`, `stremio_http_proxy/model/cache_entry.py`, `stremio_http_proxy/entity/cache_entry.py`
- Create: `alembic/versions/009_add_qbittorrent_fields.py`
- Test: `tests/test_cache_manager.py`

**Interfaces:**
- Produces: `QbittorrentOwnershipEnum`, `QbittorrentStateEnum` (`from_state`, predicates), `CacheEntryStatusEnum.CANCELLED`, the 7 new model/entity fields, migration `009_add_qbittorrent_fields`.

- [ ] **Step 1: Write failing tests** in `tests/test_cache_manager.py` (top already imports `CacheEntryStatusEnum`):

```python
def test_qbittorrent_state_enum_mapping():
    from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum as S
    assert S.from_state("stoppedDL").is_stopped()
    assert S.from_state("pausedDL").is_stopped()
    assert S.from_state("pausedUP").is_seeding()       # legacy paused-seeding
    assert S.from_state("stalledUP").is_seeding()
    assert S.from_state("metaDL").is_meta_pending()
    assert S.from_state("queuedDL").is_healthy_waiting()
    assert S.from_state("checkingResumeData").is_healthy_waiting()
    assert S.from_state("moving").is_moving()
    assert S.from_state("stalledDL").is_downloading_activity()
    assert S.from_state("downloading").is_downloading_activity()
    assert S.from_state("weird").is_healthy_waiting() is False
    assert S.from_state("weird").is_downloading_activity() is True   # UNKNOWN counts as download activity -> can stall
    assert S.from_state("error").is_error()
    assert S.from_state("missingFiles").is_error()
    assert S.from_state("stoppedDL").is_healthy_waiting() is False


def test_cache_manager_persists_qbittorrent_mapping_fields(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("abcdef1234567890abcdef1234567890abcdef12", 1)
    manager.mark_downloading(key)
    entry = manager.get_entry(key)
    manager._write_entry(key, entry.model_copy(update={
        "qb_file_index": 3, "qb_rel_path": "Show/S01E01.mkv",
        "qb_owner": QbittorrentOwnershipEnum.OWNED, "qb_raised_priority": True,
        "race_group": "tt123:1:1", "source_filename": "S01E01.mkv", "source_video_size": 123,
    }))
    stored = manager.get_entry(key)
    assert stored.qb_file_index == 3 and stored.qb_rel_path == "Show/S01E01.mkv"
    assert stored.qb_owner == QbittorrentOwnershipEnum.OWNED and stored.qb_raised_priority is True
    assert stored.race_group == "tt123:1:1" and stored.source_filename == "S01E01.mkv"
    assert stored.source_video_size == 123
    assert CacheEntryStatusEnum.CANCELLED == "cancelled"
```

- [ ] **Step 2: Run** `pytest tests/test_cache_manager.py -k "qbittorrent" -v` → FAIL (modules missing).

- [ ] **Step 3: Implement.** `qbittorrent_state_enum.py`:

```python
from enum import StrEnum


class QbittorrentStateEnum(StrEnum):
    STOPPED = "stopped"
    META = "meta"
    QUEUED = "queued"
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    STALLED = "stalled"
    MOVING = "moving"
    SEEDING = "seeding"
    ERROR = "error"
    UNKNOWN = "unknown"

    @classmethod
    def from_state(cls, raw: str | None) -> "QbittorrentStateEnum":
        value = (raw or "").strip()
        mapping = {
            "stoppedDL": cls.STOPPED, "stoppedUP": cls.STOPPED,
            "pausedDL": cls.STOPPED, "pausedUP": cls.SEEDING,
            "metaDL": cls.META,
            "queuedDL": cls.QUEUED, "queuedUP": cls.QUEUED,
            "checkingDL": cls.CHECKING, "checkingUP": cls.CHECKING,
            "checkingResumeData": cls.CHECKING, "allocating": cls.CHECKING,
            "downloading": cls.DOWNLOADING, "forcedDL": cls.DOWNLOADING,
            "stalledDL": cls.STALLED,
            "moving": cls.MOVING,
            "stalledUP": cls.SEEDING, "uploading": cls.SEEDING, "forcedUP": cls.SEEDING,
            "error": cls.ERROR, "missingFiles": cls.ERROR,
        }
        return mapping.get(value, cls.UNKNOWN)

    def is_stopped(self) -> bool: return self == self.STOPPED
    def is_meta_pending(self) -> bool: return self == self.META
    def is_healthy_waiting(self) -> bool: return self in (self.QUEUED, self.CHECKING, self.META)
    def is_downloading_activity(self) -> bool: return self in (self.DOWNLOADING, self.STALLED, self.UNKNOWN)
    def is_error(self) -> bool: return self == self.ERROR
    def is_seeding(self) -> bool: return self == self.SEEDING
    def is_moving(self) -> bool: return self == self.MOVING
```

`qbittorrent_ownership_enum.py`: `OWNED = "owned"`, `ADOPTED = "adopted"`.
Add `CANCELLED = "cancelled"` to `CacheEntryStatusEnum`; add the 7 fields to model (with `QbittorrentOwnershipEnum` import) and entity (`Boolean`/`BigInteger` imports, `server_default=sa.false()` not needed in entity — `default=False, nullable=False` on the mapped column and explicit `server_default=sa.false()` in migration). Add `Index("ix_cache_entries_race_group", "race_group")`.
Migration 009 uses `with op.batch_alter_table("cache_entries") as batch:` adding the columns and index; downgrade drops them (mirror `006_add_media_items_metadata.py` style).

- [ ] **Step 4: Run** `pytest tests/test_cache_manager.py -v` and `alembic upgrade head && alembic downgrade 008_fail_legacy_processing && alembic upgrade head` against a scratch SQLite (`DATABASE_URL=sqlite:////tmp/mig009.sqlite`). Expected: PASS and clean round-trip.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add qBittorrent mapping fields and state enums"`

---

### Task 2: CacheManager atomic helpers, import, race lookups; Redis token locks

**Files:**
- Modify: `stremio_http_proxy/manager/cache_manager.py`, `stremio_http_proxy/manager/redis_cache_manager.py`
- Test: `tests/test_cache_manager.py`, `tests/test_redis_cache_manager.py`

**Interfaces:**
- Produces (CacheManager): `try_mark_downloading(cache_key, attempt) -> CacheEntryModel | None`; `try_mark_cancelled(cache_key, reason, allowed=(QUEUED, DOWNLOADING)) -> bool`; `try_mark_progress(cache_key, downloaded_bytes, expected_bytes, pct, speed, advance_clock: bool) -> bool`; `try_set_qb_mapping(cache_key, qb_file_index, qb_rel_path, qb_owner, qb_raised_priority, allowed=(QUEUED, DOWNLOADING)) -> bool`; `try_mark_optimizing(cache_key, size_bytes, allowed=(DOWNLOADING,)) -> bool`; `try_mark_failed(cache_key, error, attempt=None, allowed=(QUEUED, DOWNLOADING)) -> bool`; `import_completed_file(cache_key, src_path, hardlink_base: str | None = None) -> int`; `clear_qb_mapping(cache_key) -> bool`; `get_entries_by_race_group(race_group) -> list[CacheEntryModel]`; `list_active_entries_by_infohash(infohash) -> list[CacheEntryModel]` (QUEUED/DOWNLOADING/OPTIMIZING); `list_inflight_entries_by_infohash(infohash) -> list[CacheEntryModel]` (QUEUED/DOWNLOADING); `count_ready_or_optimizing_for_race_group(race_group) -> int`. Model type is `CacheEntryModel` (alias of `model.cache_entry.CacheEntry`); `list_entries_by_status(status)` already exists and returns `list[tuple[str, CacheEntryModel]]`.
- Produces (RedisCacheManager): `acquire_lock(key, token, ttl_seconds) -> bool`, `release_lock(key, token) -> bool`, `is_locked(key) -> bool`.

- [ ] **Step 1: Failing tests**:

```python
def test_try_mark_cancelled_is_conditional(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    assert manager.try_mark_cancelled(key, "race_lost") is False   # MISSING not allowed
    manager.mark_downloading(key, attempt=1)
    assert manager.try_mark_cancelled(key, "race_lost") is True
    assert manager.get_entry(key).status == CacheEntryStatusEnum.CANCELLED
    assert manager.try_mark_cancelled(key, "race_lost") is False   # already cancelled
    assert manager.try_mark_downloading(key, attempt=2) is None    # cancelled cannot revive
    assert manager.try_mark_progress(key, 10, 100, 10.0, 1.0, True) is False


def test_try_mark_progress_advance_clock_flag(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("b" * 40, 1)
    manager.mark_downloading(key, attempt=1)
    manager.try_mark_progress(key, 100, 1000, 10.0, 50.0, advance_clock=False)
    first = manager.get_entry(key).last_progress_at
    import time; time.sleep(0.01)
    manager.try_mark_progress(key, 100, 1000, 10.0, 0.0, advance_clock=False)
    assert manager.get_entry(key).last_progress_at == first
    manager.try_mark_progress(key, 200, 1000, 20.0, 50.0, advance_clock=True)
    assert manager.get_entry(key).last_progress_at > first
    assert manager.get_entry(key).downloaded_bytes == 200


def test_try_mark_downloading_only_from_allowed(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("c" * 40, 1)
    assert manager.try_mark_downloading(key, attempt=1) is not None   # MISSING -> DOWNLOADING
    assert manager.try_mark_downloading(key, attempt=2) is not None   # DOWNLOADING re-mark allowed
    manager.mark_ready(key, 20 * 1024 * 1024)
    assert manager.try_mark_downloading(key, attempt=3) is None       # READY not allowed


def test_set_qb_mapping_and_race_group_and_active_by_infohash(tmp_path):
    from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
    manager = build_manager(tmp_path)
    k1 = manager.build_cache_key_from_parts("a" * 40, 1)
    k2 = manager.build_cache_key_from_parts("a" * 40, 2)
    for key in (k1, k2):
        manager.mark_downloading(key)
        manager._write_entry(key, manager.get_entry(key).model_copy(update={"race_group": "tt9:1:1"}))
    assert manager.try_set_qb_mapping(k1, 2, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, True) is True
    e1 = manager.get_entry(k1)
    assert (e1.qb_file_index, e1.qb_rel_path, e1.qb_owner, e1.qb_raised_priority) == (2, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, True)
    assert {e.cache_key for e in manager.get_entries_by_race_group("tt9:1:1")} == {k1, k2}
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1, k2}
    manager.mark_cancelled(k2)
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1}
    assert {e.cache_key for e in manager.list_inflight_entries_by_infohash("a" * 40)} == {k1}
    assert manager.count_ready_or_optimizing_for_race_group("tt9:1:1") == 0
    manager.mark_optimizing(k1, 123)
    assert manager.count_ready_or_optimizing_for_race_group("tt9:1:1") == 1
    assert manager.list_inflight_entries_by_infohash("a" * 40) == []
    assert {e.cache_key for e in manager.list_active_entries_by_infohash("a" * 40)} == {k1}


def test_import_completed_file_hardlinks_without_moving_source(tmp_path):
    manager = build_manager(tmp_path)
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    src = tmp_path / "downloads" / "Sintel" / "Sintel.mp4"
    src.parent.mkdir(parents=True); src.write_bytes(b"video-bytes")
    assert manager.import_completed_file(key, str(src)) == 11
    media = tmp_path / ("a" * 40) / "1.media"
    assert media.read_bytes() == b"video-bytes" and src.exists()
    assert media.stat().st_ino == src.stat().st_ino and src.stat().st_nlink == 2
    media.unlink(); assert src.read_bytes() == b"video-bytes"


def test_import_completed_file_hardlink_base_and_failure_cleanup(tmp_path, monkeypatch):
    manager = build_manager(tmp_path / "appvar")
    base = tmp_path / "mnt" / "var" / "cache"
    key = manager.build_cache_key_from_parts("a" * 40, 1)
    src = tmp_path / "mnt" / "downloads" / "S" / "S.mkv"
    src.parent.mkdir(parents=True); src.write_bytes(b"x" * 5)
    assert manager.import_completed_file(key, str(src), hardlink_base=str(base)) == 5
    imported = base / ("a" * 40) / "1.media"
    assert imported.read_bytes() == b"x" * 5 and imported.stat().st_ino == src.stat().st_ino
    assert not (base / ("a" * 40) / "1.media.import").exists()

    import os, shutil
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("EXDEV")))
    def boom(*a, **k): raise OSError("disk full")
    monkeypatch.setattr(shutil, "copy2", boom)
    with pytest.raises(OSError):
        manager.import_completed_file(key, str(src), hardlink_base=str(tmp_path / "other"))
    assert not list((tmp_path / "other").rglob("*.import"))
```

Redis lock test in `tests/test_redis_cache_manager.py` with a fake `redis_client` (MagicMock with async `set/eval/get`): `set` called with `ex=ttl, nx=True`; `release_lock` calls `eval(LUA, 1, key, token)` and returns bool(result); disabled manager → `acquire_lock` True.

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Atomic helpers update then re-read (`self.get_entry(cache_key)`) returning the model or None/bool. Use `from sqlalchemy import update`. `try_mark_downloading` allowed statuses `{QUEUED, FAILED, MISSING, DOWNLOADING}` (same set in File structure and tests); sets `attempt`, `status=DOWNLOADING`, `claimed_at`, `processing_expires_at`, `last_accessed_at`, clears `last_error`. `try_mark_progress` allowed `{DOWNLOADING}` only. `try_mark_cancelled` sets `CANCELLED`, clears `claimed_at/claimed_by/processing_expires_at`, sets `last_error`, `last_accessed_at`, `last_progress_at=now`. `try_mark_failed(cache_key, error, attempt=None)`: allowed `{QUEUED, DOWNLOADING}`; sets `FAILED`, `last_error`, clears claim fields; sets `attempt = coalesce(attempt passed, current attempt)` **without incrementing** (the caller passes the attempt number it worked on; `DownloadMediaTask` retries own the counter, sync passes `entry.attempt`). `try_mark_optimizing` sets `OPTIMIZING` fields like `mark_optimizing`. `import_completed_file` as in Task description (staging file `<dir>/<idx>.media.import`, hardlink → fallback copy, cleanup on failure, `replace`).
Redis methods create `client = aioredis.from_url(self.redis_url, decode_responses=True, socket_timeout=2.0, socket_connect_timeout=2.0)` inside try and `await client.aclose()` in finally; when `not self.enabled`: acquire True, release False, is_locked False. `LUA_RELEASE_LOCK` module constant.

- [ ] **Step 4: Run** `pytest tests/test_cache_manager.py tests/test_redis_cache_manager.py -v` → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add atomic cache transitions, import helper and Redis token locks"`

---

### Task 3: QbittorrentClient

**Files:**
- Create: `stremio_http_proxy/client/qbittorrent_client.py`, `stremio_http_proxy/model/qbittorrent_torrent.py`, `stremio_http_proxy/model/qbittorrent_file.py`
- Test: `tests/test_qbittorrent_client.py`

**Interfaces:**
```python
class QbittorrentError(RuntimeError): ...

class QbittorrentClient:
    def __init__(self, base_url: str, username: str, password: str, timeout_seconds: int = 15,
                 transport: httpx.AsyncBaseTransport | None = None): ...
    @property
    def configured(self) -> bool: ...          # bool(base_url and username)
    async def add_torrent(self, *, link: str | None = None, torrent_bytes: bytes | None = None,
                          category: str, tags: list[str], save_path: str | None,
                          stopped: bool = True) -> None
    async def ensure_category(self) -> None      # POST torrents/createCategory, ignore 409/500 "already exists"
    async def get_torrents(self, *, hashes: list[str] | None = None, category: str | None = None,
                           tag: str | None = None) -> list[QbittorrentTorrent]
    async def get_torrent(self, torrent_hash: str) -> QbittorrentTorrent | None
    async def get_files(self, torrent_hash: str) -> list[QbittorrentFile]
    async def set_file_priorities(self, torrent_hash: str, file_indexes: list[int], priority: int) -> None
    async def start(self, torrent_hash: str) -> None
    async def stop(self, torrent_hash: str) -> None
    async def delete(self, torrent_hash: str, delete_files: bool = True) -> None
    async def add_tags(self, torrent_hash: str, tags: list[str]) -> None
    async def remove_tags(self, torrent_hash: str, tags: list[str]) -> None
```
`QbittorrentTorrent`: `hash`, `infohash_v1`, `name`, `state: QbittorrentStateEnum`, `progress: float`, `downloaded: int`, `size: int`, `total_size: int`, `dlspeed: int`, `save_path`, `download_path`, `content_path`, `category`, `tags: list[str]` (split `,` then strip), `has_metadata: bool`, `completion_on: int`, `added_on: int`, `last_activity: int`. Class property `match_key -> str` = `(infohash_v1 or hash).lower()`.
`QbittorrentFile`: `index: int`, `name: str`, `size: int`, `progress: float`, `priority: int`.

**Key implementation rules (all reviewer points):**
- **No long-lived AsyncClient**: `@asynccontextmanager async def _session(self)` creates `httpx.AsyncClient(base_url=..., headers={"Referer": base + "/"}, timeout=..., transport=transport, cookies={"SID": self._sid} if self._sid else None)` and closes it at exit. Every public method opens one session. `self._sid: str | None` is a plain string captured from the login response cookies (`response.cookies.get("SID")`), so the instance can be used across multiple `asyncio.run()` loops. `self._login_blocked_until: float = 0.0`. The fresh `AsyncClient` per call also prevents "Event loop is closed" with Celery's `asyncio.run`.
- `_call(client, method, path, **kw)`: if not configured → `QbittorrentError("QBITTORRENT_URL/USER non configurati")`; if `self._sid is None`: if `time.time() < self._login_blocked_until` → raise `QbittorrentError("qBittorrent login in backoff")`; `await self._login(client)`. Send request; on 403 → clear `self._sid`, `_login` once (updates `self._sid`), explicitly `client.cookies.set("SID", self._sid)` before the retry, retry once; a second 403 → set `_login_blocked_until = now + 300` and raise. Status >= 400 → raise `QbittorrentError(f"{method} {path} -> {status}: {text[:200]}")`. For `torrents/add`: also raise when `response.text.strip() == "Fails."`.
- `_login`: POST `/api/v2/auth/login` data username/password; if text != "Ok." or no SID cookie → set `_login_blocked_until = now + 300`, raise `QbittorrentError("login qBittorrent fallito")`.
- `add_torrent`: magnet → `data={"urls": link, "category":..., "tags": ",".join(tags), "savepath": save_path or "", "autoTMM": "false", "stopped": "true"/"false", "contentLayout": "Original"}` as form; `.torrent` → `files={"torrents": ("file.torrent", torrent_bytes, "application/x-bittorrent")}` + same `data`. No `paused` key.
- `get_torrents`: GET `/api/v2/torrents/info` params `hashes` pipe-joined / `category` / `tag`.
- `filePrio`: POST data `hash`, `id="|".join(map(str, sorted(indexes)))`, `priority=str(priority)`; **if `indexes` is empty → return immediately, no HTTP call** (a single-file torrent has no "other" files).
- `delete`: POST `hashes`, `deleteFiles="true"|"false"`. `start`/`stop`: POST `hashes`.
- `add_tags`: POST `createTags` `{"tags": ",".join(tags)}` (ignore error status from it), then `addTags` `{"hashes": h, "tags": ",".join(tags)}`. `remove_tags`: POST `removeTags`.
- `ensure_category`: POST `createCategory` data `{"category": category, "savePath": save_path or ""}`; `QbittorrentError` carries `status_code: int | None` (set from the HTTP response). Treat only HTTP 409 (`exc.status_code == 409`) as success — do not match on the body text, which differs between qBittorrent versions; any other error (network, auth, 5xx) is re-raised.

- [ ] **Step 1: Failing tests** in `tests/test_qbittorrent_client.py` (`_client(handler)` builds `QbittorrentClient("http://qb:8080", "admin", "pw", 5, transport=httpx.MockTransport(handler))`; handler handles `/api/v2/auth/login` → `httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc; path=/"})`):
  - `test_get_torrent_parses_fields_and_tags` (raw dict as in probe; asserts `state.is_downloading_activity()`, tags list, `match_key == infohash_v1`).
  - `test_add_torrent_magnet_form_and_stopped` (assert `stopped=true`, `category=`, `savepath=`, `autoTMM=false`, `contentLayout=Original`, content-type urlencoded).
  - `test_add_torrent_file_multipart_and_fails_body`: multipart; a second client whose add handler returns `200 text="Fails."` → `pytest.raises(QbittorrentError)`.
  - `test_file_prio_joins_ids_sorted` (`id=0%7C2%7C3`).
  - `test_file_prio_empty_list_is_noop`: `set_file_priorities("h", [], 0)` makes no HTTP request.
  - `test_reauthenticates_once_on_403_then_backoff`: first info 403 → login again → 200 []; a client where info always 403 and login `Fails.` → first call raises and sets backoff; a second call raises without calling login again (count login calls == 1). Variant: login succeeds (`Ok.` + new `SID=abc2`) → retried request carries the new cookie (assert handler saw `SID=abc2`).
  - `test_fresh_client_per_call_no_loop_coupling`: run `asyncio.run(client.get_torrents())` twice on the same instance (each in its own loop) → both succeed.
  - `test_configured_false_raises`.
  - `test_ensure_category_ignores_only_already_exists`: createCategory 409 (any body, e.g. `"Conflict"`) → no raise; createCategory 500 body containing `"already exists"` → still raises; createCategory 403 with failed login → raises.

- [ ] **Step 2: Run** `pytest tests/test_qbittorrent_client.py -v` → FAIL.
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add stateless QbittorrentClient WebUI API wrapper"`

---

### Task 4: Source metadata fields through the queue + TorrentDownloadService.submit

**Files:**
- Modify: `stremio_http_proxy/model/download_job.py`, `stremio_http_proxy/service/download_queue_service.py`, `stremio_http_proxy/service/next_episode_prefetch_service.py`, `stremio_http_proxy/controller/playback_controller.py`, `stremio_http_proxy/manager/cache_manager.py` (`enqueue_download`)
- Create: `stremio_http_proxy/service/torrent_download_service.py`
- Test: `tests/test_download_queue_service.py` (create if missing, check existing first), `tests/test_torrent_download_service.py`, `tests/test_playback_controller.py`, `tests/test_next_episode_prefetch_service.py`

**Interfaces:**
- `DownloadJob.race_group`, `.filename`, `.video_size`; `DownloadQueueService.enqueue_download(..., race_group=None, filename=None, video_size=None)`; entry gets `race_group`, `source_filename`, `source_video_size`.
- `TorrentDownloadService.__init__(qbittorrent_client, cache_manager, logger_factory, torrserver_client: TorrServerClient | None = None, redis_cache_manager: RedisCacheManager | None = None, category="stremio-proxy", save_path="/downloads/stremio-proxy", downloads_path="/downloads", hardlink_base: str | None = None, stall_seconds=600, metadata_timeout_seconds=300, metadata_wait_seconds=5, orphan_grace_seconds=600, race_target=1, next_episode_prefetch_service=None)`; properties `tag_owned = f"{category}:owned"`, `tag_adopted = f"{category}:adopted"`, `group_tag_prefix = f"sp-g:{category}:sanitized..."`, e.g. `sp-g:stremio-proxy:<sanitized>-<sha8>`. All tag/group checks derive from `category`; nothing hardcodes `stremio-proxy`.
- `async def submit(self, cache_key: str) -> bool`; `class TorrentDownloadError(RuntimeError)`.
- Helpers: `normalize_name(s)`, `choose_file(files, target_path, video_size) -> QbittorrentFile | None`, `group_tag(race_group) -> str` (method), `group_tags_from(torrent) -> list[str]` (method, filters `t.startswith(f"sp-g:{self.category}:")`), `async def _target_path(self, entry) -> tuple[str | None, int | None]` (async because of the TorrServer fallback), `_infohash_lock(infohash, busy_ok: bool = False)` async context manager (Redis `acquire_lock(f"qb:lock:{infohash}", token, 300)` with a fresh token, `release_lock` in finally only if acquired; if Redis disabled → treat as acquired; yields bool; with `busy_ok=False` raises `TorrentDownloadError("lock infohash occupato, ritentare")` when not acquired).

`group_tag(race_group)`: sanitized = `re.sub(r"[^A-Za-z0-9._:-]+", "_", race_group)` truncated to 64 chars, followed by `-` + `sha1(race_group)[:8]`; result `f"sp-g:{self.category}:{sanitized}-{sha8}"` (no spaces/commas, no truncation collisions, scoped to category).

`submit(cache_key)` — exact flow:
1. `entry = cache_manager.get_entry(cache_key)`. If `cache_manager.is_ready(cache_key)` → False. If entry status not in `{QUEUED, DOWNLOADING}` (e.g. `CANCELLED`) → return False **without touching qB**. `infohash = normalize_infohash(extract_infohash(entry.source_link) or "")` (`extract_infohash` already decodes base32 `btih` to 40-hex; v2-only `btmh` links return None); if `not re.fullmatch("[0-9a-f]{40}", infohash)` → raise `TorrentDownloadError("link torrent senza infohash v1 valido")`.
2. If not `qbittorrent_client.configured` → raise `QbittorrentError`.
3. `async with self._infohash_lock(infohash):` (raises `TorrentDownloadError("lock infohash occupato, ritentare")` if busy, so Celery retries):
   - re-read entry; abort (False) if status not QUEUED/DOWNLOADING.
   - `existing = await qb.get_torrent(infohash)`; if None, `existing = next((t for t in await qb.get_torrents() if t.match_key == infohash), None)` (hybrid/v2 reconciliation). `qhash = existing.hash if existing else infohash`; **all subsequent qB calls use `qhash`**.
   - **Not present** → `await qb.ensure_category()`; determine link kind (a redirect to a magnet is just turned into `magnet_link` and handled inline by the same branch inside the already-held infohash lock — **never recall `submit()` recursively**, the Redis infohash lock is not reentrant):
     - magnet (`source_link.startswith("magnet:")`) → `add_torrent(link=TorrServerClient.enrich_link(link), category, tags=[tag_owned] + group_tags, save_path, stopped=True)`; **immediately** `cache_manager.try_set_qb_mapping(cache_key, None, None, OWNED, False)` (so orphan cleanup sees the entry as active and submit crashes don't leave an untracked torrent); then `start(infohash)`; poll `get_torrent` up to `metadata_wait_seconds` (default 5 s, sleep 0.5 between) until `has_metadata`; after the first `start` the torrent is downloading, so `_prepare` must stop it before touching priorities (see `_prepare`); if metadata arrived → `await self._prepare(infohash, cache_key, entry, owner=OWNED)`; if not arrived → return True (sync finishes preparation when metadata shows up; `_prepare` computes `zero_others` dynamically, see below).
     - http(s) `.torrent` URL or bare 40-hex infohash → `_fetch_torrent_bytes(url)` with `httpx.AsyncClient(follow_redirects=False)` loop max 3 redirects: if a 301/302/303/307/308 `Location` starts with `magnet:` → return `("magnet", location)` so the caller takes the magnet branch inline (same lock, no recursive `submit()`); else follow relative/absolute and finally read bytes (size limit 10 MB). Bare infohash → magnet via `TorrServerClient.enrich_link(infohash)`. For `.torrent` bytes: `add_torrent(torrent_bytes=..., stopped=True)` → `try_set_qb_mapping(..., OWNED, False)` → `_prepare(..., owner=OWNED)`.
   - **Present and ours** (`tag_owned in tags` or `tag_adopted in tags`): owner = OWNED if `tag_owned in tags` else ADOPTED.
     - If `entry.qb_file_index is None` or `entry.qb_owner is None` → `_prepare(qhash, cache_key, entry, owner=owner)` (`_prepare` decides `zero_others` dynamically under the infohash lock: own OWNED torrent is zeroed only if no other QUEUED/DOWNLOADING entry on the same infohash is already mapped).
     - Else (already mapped by a previous submit that crashed/retried): if `owner == OWNED` and state is stopped → `start(qhash)` (our torrent, safe to resume; e.g. previous submit stopped it for `_prepare` and died). If `owner == ADOPTED` → touch nothing (respect the user's state and priorities); sync will import when/if it completes.
   - **Present but foreign** → adopt, **without leaving tags on failure**:
     1. `files = await qb.get_files(qhash)`; if empty → metadata pending: `try_set_qb_mapping(cache_key, None, None, ADOPTED, False)`; return True. No tag is added yet; sync finds the torrent via the `get_torrent(entry.infohash)` fallback for pending ADOPTED entries (`qb_owner == ADOPTED and qb_file_index is None`), calls `_prepare` and, **after** `try_set_qb_mapping` succeeds, `_prepare` itself runs `add_tags(qhash, [tag_adopted] + group_tags)` (see `_prepare`).
     2. `chosen = choose_file(files, *await self._target_path(entry))` — may raise `TorrentDownloadError` (ambiguous/no video); **nothing has been modified on qB yet** (no tags, no priority), entry is failed by the caller.
     3. `raised = chosen.priority == 0`; if `raised` → `set_file_priorities(qhash, [chosen.index], 1)`.
     4. `ok = try_set_qb_mapping(cache_key, chosen.index, chosen.name, ADOPTED, raised)`; if not `ok` (entry cancelled meanwhile): rollback `if raised: set_file_priorities(qhash, [chosen.index], 0)`, return False (no tags were added).
     5. `await qb.add_tags(qhash, [tag_adopted] + group_tags)`.
     6. If `raised` and torrent state is stopped → `start(qhash)`. If not raised → leave state alone (file already wanted by the user).

`_prepare(qhash, cache_key, entry, owner)`:
- `files = await qb.get_files(qhash)`; if empty → return False (metadata not ready yet; sync will retry; for ADOPTED the `qb_owner` mapping was already written in submit).
- `target_path, video_size = await self._target_path(entry)` — uses `entry.source_filename` (preferred) or TorrServer fallback `torrserver_client.get_torrent_status(link)` file_stats entry with `id == entry.cache_index` (read-only call, only when source_filename is None; both values are 1-based TorrServer ids, so the comparison is direct and the chosen qB file index always comes from qB's own 0-based list) — returns `(path, video_size)`; `video_size` = `entry.source_video_size` or the TorrServer `length`.
- `chosen = choose_file(files, target_path, video_size)`: normalize (replace `\xa0`, collapse spaces, casefold, `/`), exact full-name match → basename match → if `target_path` is None and exactly one video file exists pick it → unique size match `size == video_size` (±1%) among video files → otherwise if multiple video files remain → raise `TorrentDownloadError("file target ambiguo")` (never guess; if no video file at all → raise `TorrentDownloadError("nessun file video nel torrent")`).
- **Min-size check before starting any download:** if `chosen.size < cache_manager.get_min_cache_size()` → raise `TorrentDownloadError(f"file troppo piccolo: {chosen.size}")` (sample/fake files are rejected before bytes are fetched; if this is a newly added OWNED torrent, the caller fails the entry and `_release_entry` deletes it).
- **Dynamic `zero_others` (computed here, under the infohash lock):** `zero_others = owner == OWNED and not [e for e in cache_manager.list_inflight_entries_by_infohash(entry.infohash) if e.cache_key != cache_key and e.qb_file_index is not None]`. Rationale: a magnet whose metadata arrives after `metadata_wait_seconds` is prepared later by sync (or a retry) — it must still stop the torrent and zero the other files of a freshly added pack, otherwise qBittorrent downloads the whole season pack. When two episodes of the same pack race: the first to grab the lock maps itself and zeroes the rest; the second sees the first already mapped, does not touch other priorities, selects only its own file and restarts if `state.is_stopped()`.
- **Stop only for OWNED with `zero_others`** (magnet window): `t = await qb.get_torrent(qhash)`; if `owner == OWNED and zero_others` and not `t.state.is_stopped()` and (`t.state.is_downloading_activity()` or `t.state == QUEUED` or `t.state == CHECKING`): `await qb.stop(qhash)`; poll up to 5 s (0.25 s) until stopped; if still not stopped → `return False` (do NOT call `filePrio` while qB is still running — next sync retries). For ADOPTED never stop a torrent; for OWNED without `zero_others` never stop either.
- `if owner == OWNED and zero_others:` `set_file_priorities(qhash, [f.index for f in files if f.index != chosen.index], 0)` (client no-ops on empty list).
- `original_priority = chosen.priority`; `raised = owner == ADOPTED and original_priority == 0`; `set_file_priorities(qhash, [chosen.index], 1)`.
- `try_set_qb_mapping(cache_key, chosen.index, chosen.name, owner, raised)`; if it returns False (entry got cancelled meanwhile) → rollback: release chosen (prio 0 only if owner OWNED or raised), and return False.
- If `owner == ADOPTED` and the torrent does not carry `tag_adopted` yet (pending adoption from submit): after `try_set_qb_mapping` succeeded, `add_tags(qhash, [tag_adopted] + group_tags)` (so sync keeps finding it; adoption is only final once mapping is written, and a failure before this point leaves no tag).
- `await qb.start(qhash)` if `raised`, or if `owner == OWNED and (zero_others or state.is_stopped())` (a mapped hit on a shared OWNED pack that was left stopped must resume; otherwise leave the user's torrent state alone).

- [ ] **Step 1: Failing tests** in `tests/test_torrent_download_service.py`:

```python
import logging, time, pytest
from stremio_http_proxy.enum.cache_entry_status_enum import CacheEntryStatusEnum
from stremio_http_proxy.enum.qbittorrent_ownership_enum import QbittorrentOwnershipEnum
from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum
from stremio_http_proxy.model.download_job import DownloadJob
from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent
from stremio_http_proxy.service.torrent_download_service import TorrentDownloadService, TorrentDownloadError, group_tag
from test_cache_manager import build_manager  # tests/ has no __init__.py; pytest rootdir import


async def noop_sleep(*a, **k):
    return None


class FakeLoggerFactory:
    def get_logger(self, *a, **k):
        return logging.getLogger("t")


def make_torrent(h, tags, state="stoppedDL", has_metadata=True, infohash_v1=None, **kw):
    base = dict(hash=h, infohash_v1=infohash_v1 or h, name="Show", state=QbittorrentStateEnum.from_state(state),
                progress=0.0, downloaded=0, size=100, total_size=100, dlspeed=0, save_path="/downloads/stremio-proxy",
                download_path="/downloads/incomplete", content_path="", category="stremio-proxy", tags=tags,
                has_metadata=has_metadata, completion_on=-1, added_on=1, last_activity=1)
    base.update(kw)
    return QbittorrentTorrent(**base)


class FakeQb:
    configured = True
    def __init__(self, existing=None, files=None):
        self.existing = existing
        self.files = files or []
        self.calls = []
    async def ensure_category(self): self.calls.append(("ensure_category",))
    async def get_torrent(self, h):
        self.calls.append(("get", h))
        return self.existing if self.existing and self.existing.match_key == h else None
    async def get_torrents(self, **kw): return [self.existing] if self.existing else []
    async def get_files(self, h): self.calls.append(("files", h)); return self.files
    async def add_torrent(self, **kw):
        self.calls.append(("add", kw))
        tags = kw["tags"]
        self.existing = make_torrent(kw.get("hash", "a" * 40), tags, state="stoppedDL",
                                     has_metadata=not (kw.get("link") or "").startswith("magnet:"))
    async def start(self, h):
        self.calls.append(("start", h))
        # metadata arrives as soon as a magnet is started
        self.existing = self.existing.model_copy(update={"state": QbittorrentStateEnum.DOWNLOADING, "has_metadata": True})
    async def stop(self, h): self.calls.append(("stop", h)); self.existing = self.existing.model_copy(update={"state": QbittorrentStateEnum.STOPPED})
    async def set_file_priorities(self, h, idxs, p):
        if not idxs: return  # no HTTP call for an empty list (mirrors the real client)
        self.calls.append(("prio", h, tuple(idxs), p))
        for f in self.files:
            if f.index in idxs: f.priority = p
    async def add_tags(self, h, tags): self.calls.append(("add_tags", h, tuple(tags)))
    async def remove_tags(self, h, tags): self.calls.append(("remove_tags", h, tuple(tags)))
    async def delete(self, h, delete_files=True): self.calls.append(("delete", h, delete_files))


class FakeTorr:
    def __init__(self): self.called = False
    async def get_torrent_status(self, link, timeout=None):
        self.called = True
        return {"file_stats": [{"id": 1, "path": "Show/sample.mkv", "length": 1},
                               {"id": 2, "path": "Show/S01E01.mkv", "length": 100}]}


async def enqueue(cm, key, index=2, race_group="tt9:1:1", filename="S01E01.mkv", video_size=100):
    await cm.enqueue_download(DownloadJob(job_id="j", cache_key=key, link="magnet:?xt=urn:btih:" + "a" * 40,
        title="Show S01E01", index=index, race_group=race_group, filename=filename, video_size=video_size,
        enqueued_at=time.time(), available_at=time.time()))


@pytest.mark.asyncio
async def test_submit_new_torrent_file_uses_source_filename_without_torrserver(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2)
    await enqueue(cm, key)
    files = [QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
             QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=1)]
    qb = FakeQb(existing=None, files=files); torr = FakeTorr()
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory(), torrserver_client=torr)
    await svc.submit(key)
    assert torr.called is False  # Source filename from DB: TorrServer not woken
    assert ("ensure_category",) in qb.calls
    add = [c for c in qb.calls if c[0] == "add"][0][1]
    assert add["stopped"] is True and add["category"] == "stremio-proxy"
    assert add["tags"][0] == "stremio-proxy:owned" and group_tag("tt9:1:1") in add["tags"]
    kinds = [c[0] for c in qb.calls]
    assert kinds.index("add") < kinds.index("start")
    assert ("prio", "a" * 40, (0,), 0) in qb.calls and ("prio", "a" * 40, (1,), 1) in qb.calls
    e = cm.get_entry(key)
    assert (e.qb_file_index, e.qb_rel_path, e.qb_owner, e.qb_raised_priority) == (1, "Show/S01E01.mkv", QbittorrentOwnershipEnum.OWNED, False)


@pytest.mark.asyncio
async def test_submit_magnet_stops_before_priorities(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    files = [QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
             QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=1)]
    qb = FakeQb(files=files); qb.existing = None
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    # magnet path: add(stopped) -> mapping OWNED immediately -> start (fetch metadata) -> stop -> prio -> start
    await svc.submit(key)
    seq = [c[0] for c in qb.calls]
    first_stop = seq.index("stop"); first_prio = seq.index("prio")
    assert first_stop < first_prio
    assert seq.index("add") < first_stop < first_prio < seq.index("start", first_prio)
    e = cm.get_entry(key); assert e.qb_owner == QbittorrentOwnershipEnum.OWNED and e.qb_file_index == 1


@pytest.mark.asyncio
async def test_submit_shared_infohash_second_episode_does_not_zero_first(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); k1 = cm.build_cache_key_from_parts("a" * 40, 2); k2 = cm.build_cache_key_from_parts("a" * 40, 3)
    await enqueue(cm, k1, index=2, filename="S01E01.mkv"); await enqueue(cm, k2, index=3, filename="S01E02.mkv")
    qb = FakeQb(files=[QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0.4, priority=1),
                       QbittorrentFile(index=2, name="Show/S01E02.mkv", size=100, progress=0, priority=1)])
    qb.existing = make_torrent("a" * 40, ["stremio-proxy:owned"], state="downloading")
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(k1)  # maps to file 1, does not zero file 2
    await svc.submit(k2)  # maps to file 2, must NOT zero file 1
    zero_calls = [c for c in qb.calls if c[0] == "prio" and c[3] == 0]
    assert zero_calls == []
    assert cm.get_entry(k1).qb_file_index == 1 and cm.get_entry(k2).qb_file_index == 2


@pytest.mark.asyncio
async def test_submit_adopts_foreign_torrent_and_tracks_raised_priority(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    qb = FakeQb(existing=make_torrent("a" * 40, ["user-personal"], state="stoppedDL"),
                files=[QbittorrentFile(index=0, name="Show/sample.mkv", size=1, progress=0, priority=1),
                       QbittorrentFile(index=1, name="Show/S01E01.mkv", size=100, progress=0, priority=0)])
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(key)
    assert ("add_tags", "a" * 40, ("stremio-proxy:adopted", group_tag("tt9:1:1"))) in qb.calls
    assert ("prio", "a" * 40, (1,), 1) in qb.calls and not any(c[0] == "prio" and c[3] == 0 for c in qb.calls)
    e = cm.get_entry(key); assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_raised_priority is True
    assert ("start", "a" * 40) in qb.calls
    # tag order: no add_tags before choose_file succeeded (mapping written before tags)
    kinds = [c[0] for c in qb.calls]
    assert kinds.index("prio") < kinds.index("add_tags")


@pytest.mark.asyncio
async def test_submit_adopted_never_stops_user_torrent(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    qb = FakeQb(existing=make_torrent("a" * 40, ["user-personal"], state="downloading"),
                files=[QbittorrentFile(index=0, name="Show/S01E01.mkv", size=100, progress=0.3, priority=1)])
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    await svc.submit(key)
    assert not any(c[0] == "stop" for c in qb.calls)
    e = cm.get_entry(key); assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_raised_priority is False
    assert not any(c[0] == "prio" for c in qb.calls)  # priority already > 0: untouched


@pytest.mark.asyncio
async def test_submit_adopted_without_metadata_keeps_mapping_and_tags_later(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    qb = FakeQb(existing=make_torrent("a" * 40, ["user-personal"], state="metaDL", has_metadata=False), files=[])
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    assert await svc.submit(key) is True
    e = cm.get_entry(key); assert e.qb_owner == QbittorrentOwnershipEnum.ADOPTED and e.qb_file_index is None
    assert not any(c[0] == "add_tags" for c in qb.calls)


@pytest.mark.asyncio
async def test_submit_rejects_file_below_min_cache_size(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key, video_size=10)
    qb = FakeQb(files=[QbittorrentFile(index=0, name="Show/S01E01.mkv", size=10, progress=0, priority=1)])
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    with pytest.raises(TorrentDownloadError):
        await svc.submit(key)  # 10 bytes < get_min_cache_size()
    # NB: enqueue() uses a magnet, so FakeQb.start() runs once to fetch metadata;
    # assert that no start/prio/stop happens after the min-size check instead
    # (or build the fixture as a present OWNED stoppedDL torrent with has_metadata=True
    # and assert no qB call at all).


def test_tags_are_derived_from_category():
    svc = TorrentDownloadService(FakeQb(), None, FakeLoggerFactory(), category="custom-cat")
    assert svc.tag_owned == "custom-cat:owned" and svc.tag_adopted == "custom-cat:adopted"
    assert svc.group_tag("tt1:1:1").startswith("sp-g:custom-cat:")


@pytest.mark.asyncio
async def test_submit_cancelled_entry_does_nothing(tmp_path):
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    cm.mark_cancelled(key, "race_lost")
    qb = FakeQb()
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    assert await svc.submit(key) is False and qb.calls == []


@pytest.mark.asyncio
async def test_submit_rejects_v2_only_link_and_ambiguous_files(tmp_path, monkeypatch):
    monkeypatch.setattr("stremio_http_proxy.service.torrent_download_service.asyncio.sleep", noop_sleep)
    cm = build_manager(tmp_path); key = cm.build_cache_key_from_parts("a" * 40, 2); await enqueue(cm, key)
    qb = FakeQb(files=[QbittorrentFile(index=0, name="A.mkv", size=5, progress=0, priority=1),
                       QbittorrentFile(index=1, name="B.mkv", size=5, progress=0, priority=1)])
    qb.existing = make_torrent("a" * 40, ["stremio-proxy:owned"], state="downloading")
    svc = TorrentDownloadService(qb, cm, FakeLoggerFactory())
    with pytest.raises(TorrentDownloadError):
        await svc.submit(key)
    assert cm.get_entry(key).qb_file_index is None
    assert ("add_tags", "a" * 40, ("stremio-proxy:adopted", group_tag("tt9:1:1"))) not in qb.calls  # no tags on failure
    # ambiguous on a FOREIGN torrent must not tag either
    foreign = FakeQb(files=[QbittorrentFile(index=0, name="A.mkv", size=5, progress=0, priority=1),
                            QbittorrentFile(index=1, name="B.mkv", size=5, progress=0, priority=1)])
    foreign.existing = make_torrent("a" * 40, ["user-personal"], state="downloading")
    with pytest.raises(TorrentDownloadError):
        await TorrentDownloadService(foreign, cm, FakeLoggerFactory()).submit(key)
    assert not any(c[0] == "add_tags" for c in foreign.calls)

    cm2 = build_manager(tmp_path / "x"); k2 = cm2.build_cache_key_from_parts("b" * 40, 2)
    await cm2.enqueue_download(DownloadJob(job_id="j", cache_key=k2, link="magnet:?xt=urn:btmh:1220" + "ab" * 32,
        enqueued_at=time.time(), available_at=time.time()))
    with pytest.raises(TorrentDownloadError):
        await TorrentDownloadService(FakeQb(), cm2, FakeLoggerFactory()).submit(k2)
```

Also update `tests/test_playback_controller.py` and `tests/test_next_episode_prefetch_service.py` assertions for the new kwargs (`filename`, `video_size`; and prefetch passes `race_group=content_id`, playback does **not** pass `race_group`). Check existing assertions that match `enqueue_download.call_args` dicts and add the new keys.

- [ ] **Step 2: Run** new tests → FAIL.
- [ ] **Step 3: Implement** as specified. `enqueue_download` in `CacheManager`: active entry (QUEUED/DOWNLOADING/OPTIMIZING) → keep `race_group` and all `qb_*` fields; only backfill `source_filename`/`source_video_size` when None. Inactive entry (MISSING/FAILED/CANCELLED/DELETED) → set `race_group=job.race_group`, `source_filename=job.filename`, `source_video_size=job.video_size`, `qb_file_index=None, qb_rel_path=None, qb_owner=None, qb_raised_priority=False`. Add tests: `test_enqueue_play_on_prefetched_active_entry_keeps_race_group_and_mapping` and `test_enqueue_inactive_entry_resets_qb_mapping`.
- [ ] **Step 4: Run** `pytest tests/test_torrent_download_service.py tests/test_playback_controller.py tests/test_next_episode_prefetch_service.py -v` → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add TorrentDownloadService.submit with introhash lock and metadata-free mapping"`

---

### Task 5: TorrentDownloadService.sync — import, release, cleanup, stall, orphans, race

**Files:**
- Modify: `stremio_http_proxy/service/torrent_download_service.py`
- Test: `tests/test_torrent_download_service.py`

**Interfaces:**
- `async def sync(self) -> None`; internals `_process_entry(entry, torrent, by_hash)`, `_release_entry(entry, qhash, by_hash)`, `_maybe_delete_or_detag(qhash, torrent, infohash)`, `_cancel_group_losers(race_group, winner_key)`, `_local_path_for(torrent, file) -> Path | None`, `_fail_and_release(entry, qhash, by_hash, reason)`, module-level `_enqueue_optimize(cache_key)`.
- `sync()` is the only place that imports files; `submit()` only adds/adopts/starts. `_process_entry` handles one entry at a time under the infohash lock and never raises to `sync()` (logged and skipped); `sync()` also wraps the whole pass in try/except so a `httpx.HTTPError` cannot kill the task.
- **Every qB call in sync uses `torrent.hash`** (`qhash = t.hash`), never the normalized infohash (hybrid v1+v2: `infohash_v1` may be empty; `hash` is what `torrents/*` endpoints accept).

Implementation details per branch:
- **Entry lookup:** `inflight = [e for _, e in cache_manager.list_entries_by_status(DOWNLOADING) if e.qb_owner is not None or extract_infohash(e.source_link)]` (list_entries_by_status returns `(cache_key, entry)` pairs). Group by `e.infohash` (the cache key's infohash, same as `extract_infohash(e.source_link)` for torrents). Only DOWNLOADING entries are processed here; QUEUED entries with a `qb_owner` (mid-submit) are covered by orphan protection (step 4) and by `try_mark_downloading` flipping them to DOWNLOADING when the worker picks them up.
- **`_local_path_for(t, file)`:** returns `Path | None`. qB's `save_path`/`download_path`/`content_path` are container paths rooted at `/downloads` (`QB_REMOTE_DOWNLOADS = PurePosixPath("/downloads")`), mapped locally by `self.downloads_path` (prod `/mnt/wd/downloads`; tests `tmp_path/"downloads"`). For a remote path `r`: `rel = PurePosixPath(r).relative_to(QB_REMOTE_DOWNLOADS)` inside try/except `ValueError` (not under `/downloads` → log warning, return None → the entry fails "file fuori da /downloads" only when completed); `local = (Path(self.downloads_path) / rel).resolve()`; require `local.is_relative_to(Path(self.downloads_path).resolve())` else None (anti-traversal). Candidate order: (1) `t.content_path` if non-empty and `PurePosixPath(t.content_path).name == PurePosixPath(file.name).name` (exact basename comparison — no `endswith` false positives like `1.mkv` vs `S01E01.mkv`; covers single-file torrents regardless of layout); (2) `PurePosixPath(t.save_path) / file.name.lstrip("/")` when `t.save_path` is non-empty; (3) `PurePosixPath(t.download_path) / file.name.lstrip("/")` when `t.download_path` is non-empty (guard: `PurePosixPath("")` is `.`, which would make the path relative → skip). Return the first candidate whose `local.is_file()`; else None.
- **Completed gate:** `file.progress >= 1.0` and state not `{MOVING, CHECKING}`; `local = _local_path_for(t, file)`; if `local is None` → wait (next sync); do not fail while downloading. If `local` exists and `local.stat().st_size != file.size` → wait if state is downloading/seeding-move in progress, fail "dimensione file non corrisponde" only when `state.is_seeding()` and `t.progress >= 1.0`. Min size: `file.size < cache_manager.get_min_cache_size()` → fail "file troppo piccolo" + `_release_entry` (belt-and-braces; `_prepare` already rejects before download).
- **`_maybe_delete_or_detag(qhash, torrent, infohash)`:** `infohash` is passed explicitly (from `entry.infohash`; `entry` is not in scope here). Skip when `torrent` is None (already gone); caller already holds the infohash lock. Compute `other_inflight = list_inflight_entries_by_infohash(infohash)` and `files = await qb.get_files(qhash)`; `all_zero = all(f.priority == 0 for f in files)` (qB reports priority 0 for unselected). For OWNED: if `not other_inflight and all_zero` → `delete(qhash, delete_files=True)`; if `delete_files=True` raises (transient/HTPP error) → log and leave the torrent for the next pass (never fall back to `delete_files=False`, which would delete the torrent leaving the files on disk). For ADOPTED: if `not other_inflight` → `remove_tags(qhash, [tag_adopted] + group_tags)`; never delete.
- **`_cancel_group_losers(race_group, winner_key)`:** `race_target` is the service's `race_target` (from `PREFETCH_TARGET_COMPLETED_PER_EPISODE`); if `cache_manager.count_ready_or_optimizing_for_race_group(race_group) < race_target` → return (with `race_target > 1` the remaining candidates keep running). Otherwise, for each other group entry in QUEUED/DOWNLOADING: acquire that entry's infohash lock (if busy, skip — the loser stays DOWNLOADING and the next sync pass will retry, since the winner's group count is now >= target); re-read the entry; `try_mark_cancelled(other_key, "race_lost")`; if True, `_release_entry(other, "race_lost")`. Never cancel entries outside `race_group` (manual playback has `race_group=None`).
- **Step 6 (cancelled sweep):** after processing groups and race cancellation, `for _, entry in list_entries_by_status(CANCELLED.value)` with `entry.qb_owner is not None` (not yet released): acquire its infohash lock (skip if busy), re-read, find the torrent by `get_torrent(entry.infohash)`/fallback `match_key`; call `_release_entry(entry, "cancelled")`; **then `cache_manager.clear_qb_mapping(entry.cache_key)`** (sets `qb_file_index/qb_rel_path/qb_owner=NULL`, `qb_raised_priority=false`) so the row is never revisited and a future torrent with the same infohash cannot be touched by stale mapping. If the torrent is already absent from qB (deleted by hand) → just `clear_qb_mapping`. CANCELLED entries with `qb_owner is None` are skipped (nothing to release; terminal, `is_candidate_attempted` returns False so prefetch may re-enqueue later).
- **Add sync tests:** `test_sync_cancels_queued_loser_via_sweep_when_lock_busy_then_releases_next_pass`, `test_sync_cancelled_entry_with_mapping_gets_released_then_cleared` (CANCELLED + OWNED mapping → prio 0 + delete in the sweep, then `qb_owner is None`; second sync makes no qB calls for it; CANCELLED + ADOPTED raised=True → prio 0 + remove_tags + cleared; CANCELLED + ADOPTED raised=False → no prio call + cleared; torrent already gone → cleared with no qB mutation).
- **New torrent with same infohash after a cleared CANCELLED row:** the cleared row has `qb_owner None`, so submit re-maps via `try_set_qb_mapping`; the old CANCELLED row no longer participates anywhere (`list_active_entries_by_infohash` excludes it).

`sync()` steps:

1. If not `qbittorrent_client.configured` → return. `owned = await get_torrents(tag=self.tag_owned)`, `adopted = await get_torrents(tag=self.tag_adopted)`; merge by `match_key`; on `QbittorrentError`/`httpx.HTTPError` → log and return (do not touch DB while qB is unavailable).
2. `entries = [e for _, e in list_entries_by_status(DOWNLOADING.value) if e.qb_owner is not None or extract_infohash(e.source_link)]`; group by `e.infohash`.
3. For each infohash group: `async with self._infohash_lock(infohash, busy_ok=True) as acquired:` (if not acquired → skip this group, next pass retries); process each entry:
   - **Every failure/stall branch follows the same order as the Error state: `if try_mark_failed(...)` is True → `_release_entry(...)` → `clear_qb_mapping(...)` → `on_download_failed(...)`.** `_release_entry`/`_maybe_delete_or_detag` check `list_inflight_entries_by_infohash`, so the entry MUST already be FAILED (not DOWNLOADING) before releasing; and `clear_qb_mapping` only updates rows in CANCELLED/FAILED. A helper `_fail_and_release(entry, qhash, by_hash, reason)` encapsulates exactly this sequence.
   - `t = by_hash.get(infohash)`; if None → if `entry.qb_owner is not None` → `if try_mark_failed(cache_key, "torrent scomparso da qBittorrent", attempt=entry.attempt): clear_qb_mapping(cache_key); on_download_failed(entry)`; continue.
   - `qhash = t.hash`, `owner = OWNED if self.tag_owned in t.tags else ADOPTED if self.tag_adopted in t.tags else None`; if `owner is None` (tags removed by the user) → treat as missing: `if try_mark_failed(cache_key, "torrent non più gestito (tag mancante)", attempt=entry.attempt): clear_qb_mapping; on_download_failed`; continue.
   - no metadata (`not t.has_metadata`): if `now - (entry.claimed_at or entry.created_at or now) > metadata_timeout_seconds` → `_fail_and_release(entry, qhash, by_hash, "timeout metadati qBittorrent")` (marks FAILED first, then releases and clears mapping, then notifies); continue; else touch healthy wait (`try_mark_progress(cache_key, entry.downloaded_bytes or 0, entry.expected_bytes or 0, entry.progress_percent or 0.0, 0.0, advance_clock=True)`).
   - `entry.qb_file_index is None` → `_prepare(qhash, cache_key, entry, owner=owner)` inside try (dynamic `zero_others`); on `TorrentDownloadError as exc` → `_fail_and_release(entry, qhash, by_hash, str(exc))`; continue. If `_prepare` returns False (still no metadata) → continue. After a successful `_prepare`, re-read the entry and only continue processing if it is still DOWNLOADING with a `qb_file_index`.
   - `files = await qb.get_files(qhash)`; `file = next((f for f in files if f.index == entry.qb_file_index), None)`; if None → `_fail_and_release(entry, qhash, by_hash, "file mancante nel torrent")`; continue.
   - **Completed gate**: see above. When ready to import:
     - Check `file.size >= cache_manager.get_min_cache_size()` (else fail + release) and `local.stat().st_size == file.size` (else wait/fail as above).
     - `size = await asyncio.to_thread(cache_manager.import_completed_file, cache_key, str(local), self.hardlink_base)` (in a thread: a large copy must not block the event loop nor starve the Redis lock). On `OSError` during import → log, leave `try_mark_progress(advance_clock=True)` and retry next pass (transient disk issue) — no state change.
     - `if not cache_manager.try_mark_optimizing(cache_key, size)`: entry was cancelled while copying → remove the imported media file (`cache_manager.get_media_path(cache_key)`, already present in CacheManager; unlink missing_ok), `_release_entry(fresh_cancelled_entry, qhash, by_hash)`, `clear_qb_mapping`, continue.
     - `_dispatch_optimize(cache_key, size)` → `optimize_media_task.apply_async(args=[cache_key], queue="transcode")`, on dispatcher error `mark_ready(cache_key, size)`.
     - Release file: if `file.priority > 0` and (`owner == OWNED` or (`owner == ADOPTED` and `entry.qb_raised_priority`)) → `set_file_priorities(qhash, [file.index], 0)`; else leave priority untouched.
     - `await self._maybe_delete_or_detag(qhash, t)`.
     - Race: if `entry.race_group` and `cache_manager.count_ready_or_optimizing_for_race_group(entry.race_group) >= race_target` → `_cancel_group_losers(entry.race_group, cache_key)`.
   - **In progress**: `downloaded = int(file.size * file.progress)`; `advance = downloaded > entry.downloaded_bytes`; `speed = t.dlspeed`; `pct = file.progress * 100`; if `t.state.is_healthy_waiting()` or `t.state.is_moving()` → `advance = True`; `try_mark_progress(cache_key, downloaded, file.size, pct, speed, advance_clock=advance)`.
   - **Stall**: when `t.state.is_downloading_activity()` (DOWNLOADING/STALLED/UNKNOWN) and `now - (entry.last_progress_at or entry.claimed_at or now) > stall_seconds` → `_fail_and_release(entry, qhash, by_hash, "stallo download qBittorrent")` (try_mark_failed first; release only if it succeeded — never release before checking the UPDATE result, otherwise a concurrent cancel could have already released it).
   - **Stopped torrents:** if `t.state.is_stopped()` and `owner == OWNED` and no lock contention → it was stopped by a crashed submit (we only leave OWNED torrents running): `start(qhash)` and reset the stall clock (`try_mark_progress(..., advance_clock=True)`). ADOPTED stopped torrents are left alone (user paused them) and are not counted as stalls (no `try_mark_progress` advancement, but also no stall failure because `is_stopped` isn't activity; they simply wait until the user restarts them, or metadata timeout applies).
   - **Error state:** `t.state.is_error()` → `failed = try_mark_failed(cache_key, "qBittorrent errore torrent", attempt=entry.attempt)`; if `failed` → `_release_entry` + `clear_qb_mapping` + `on_download_failed`.
4. **Orphans**: for each merged tagged torrent `t` whose `match_key` is not referenced by ANY entry in `cache_manager.list_active_entries_by_infohash(match_key)` (QUEUED/DOWNLOADING/OPTIMIZING — includes DOWNLOADING with `qb_owner None` and QUEUED mid-submit, so a submit that crashed before `try_set_qb_mapping` still protects it) and `now - t.added_on > orphan_grace_seconds` (default 600): if `self.tag_owned in t.tags` → `delete(t.hash, delete_files=True)`; elif `self.tag_adopted in t.tags` → `remove_tags(t.hash, [self.tag_adopted] + self.group_tags_from(t))` (never delete).
5. Wrap every per-entry/per-torrent block in try/except logging; a `QbittorrentError` on one call does not abort the whole pass.

`_release_entry(entry, reason)`: caller holds the infohash lock and has already moved the entry out of DOWNLOADING (FAILED/CANCELLED) or is about to clear mapping. Look up torrent (`by_hash` or `get_torrent(entry.infohash)` fallback), `qhash = t.hash`; `files = await qb.get_files(qhash)`; if `entry.qb_file_index is not None` and file present and priority > 0 and (`entry.qb_owner == OWNED` or `entry.qb_raised_priority`) → `set_file_priorities(qhash, [idx], 0)`; then `_maybe_delete_or_detag(qhash, t)`. Also backed up by the CANCELLED/cleared sweep: rows whose release fails transiently keep `qb_owner` set (not cleared yet) so the next sweep retries. Do **not** call `_release_entry` after a successful import: the entry is already OPTIMIZING, `list_inflight_entries_by_infohash` excludes it and the file-priority check uses live `get_files`.

- [ ] **Step 1: Failing tests** (extend `tests/test_torrent_download_service.py`; use `tmp_path/"downloads"` as `downloads_path`; monkeypatch `stremio_http_proxy.service.torrent_download_service.optimize_media_task`? Better: monkeypatch `_dispatch_optimize` with recorder list, or monkeypatch the shared task import — patch `stremio_http_proxy.service.torrent_download_service._enqueue_optimize` module-level function; define it in the service as `def _enqueue_optimize(cache_key: str) -> bool: from ... import optimize_media_task; ...`):
  - `test_sync_imports_completed_file_releases_and_deletes_single_file_torrent`
  - `test_sync_waits_while_file_progress_below_one` (file in `download_path`, `file.progress = 0.5`, state DOWNLOADING → no import, no delete)
  - `test_sync_imports_completed_sibling_from_temp_while_torrent_incomplete` (season pack: `file.progress == 1`, `t.progress = 0.6`, state DOWNLOADING, file in `download_path` → imported, prio 0 for that file, torrent kept because another file has prio 1 / another inflight entry)
  - `test_sync_imports_from_temp_when_torrent_complete` (`t.progress == 1`, state SEEDING, file in download_path)
  - `test_sync_waits_when_state_moving_or_checking_even_if_progress_one`
  - `test_sync_uses_torrent_hash_for_hybrid_downloads` (`infohash_v1` differs from `hash`; `get_files/prio/delete` called with `t.hash`)
  - `test_sync_content_path_match_uses_exact_basename` (`file.name = "S01E01.mkv"`, `content_path` ending `.../1.mkv` is NOT selected; save_path candidate is used)
  - `test_sync_path_outside_downloads_rejected` (remote path `/other/x.mkv` → no import, entry fails when completed; `..` traversal rejected)
  - `test_sync_does_not_delete_owned_torrent_while_other_entry_active` (second file prio 1 progress 1.0 not yet imported + second entry DOWNLOADING on same infohash → only prio 0 on first, no delete; variant: no other prio>0 file but second entry DOWNLOADING on same infohash → no delete; variant: no second DOWNLOADING entry but second file still prio 1 → no delete; variant: second entry already OPTIMIZING and no other prio>0 file → delete happens)
  - `test_sync_stall_only_in_download_activity_and_ignores_queued_checking_moving` (queuedDL/checkingDL/moving old last_progress_at → still DOWNLOADING; stalledDL old → FAILED, prio 0, delete, on_download_failed called; `error`/`missingFiles` → FAILED + release + on_download_failed; `stoppedDL` on OWNED → restarted via `start`, not stalled; `stoppedDL` on ADOPTED → untouched, neither failed nor started; unknown state old → stalled after stall_seconds)
  - `test_sync_calls_on_download_failed_only_when_try_mark_failed_true`
  - `test_sync_loser_cancelled_only_when_target_reached` (race_target=1 two entries same race_group: winner completes → loser CANCELLED + released/deleted; race_target=2 → loser still DOWNLOADING; second completion → loser cancelled)
  - `test_sync_adopted_release_respects_raised_priority_and_shared_infohash` (ADOPTED, raised=False → no prio call; shared with another active entry → no remove_tags; last one → remove_tags with TAG_ADOPTED and group tags, never delete)
  - `test_sync_metadata_timeout_fails_entry_and_deletes_owned` (and clears mapping)
  - `test_sync_entry_missing_tag_fails_and_notifies`
  - `test_sync_import_runs_in_thread` (monkeypatch `cache_manager.import_completed_file` recording `threading.current_thread()` → not the main thread)
  - `test_sync_delete_failure_leaves_torrent_for_next_pass` (`delete(delete_files=True)` raises → no `delete(..., delete_files=False)` call; entry still optimizes)
  - `test_sync_orphan_owned_deleted_only_after_grace_and_adopted_detagged` (added_on now → untouched; added_on old → delete/detag; active DOWNLOADING entry with qb_owner None on same hash → untouched)
  - `test_sync_noops_when_qbittorrent_unreachable` (`get_torrents` raises `QbittorrentError` → statuses unchanged)
  - `test_sync_skips_when_infohash_lock_busy` (fake redis acquire False → no calls for that hash; other hashes still processed)
  - `test_sync_min_size_rejection` (file smaller than `get_min_cache_size()` → FAILED + release, no import)
  - `test_sync_adopted_shared_infohash_no_remove_tags` and `test_sync_adopted_last_entry_remove_tags_never_delete`
  - `test_sync_pending_adoption_without_tag_is_found_and_mapped` (ADOPTED + `qb_file_index is None`, torrent untagged → found via `get_torrent(infohash)`, `_prepare` selects, writes mapping, adds `tag_adopted`)
  - `test_sync_pending_adoption_ambiguous_file_fails_without_tags` (pending ADOPTED whose `_prepare` raises → FAILED, mapping cleared, no `add_tags`/`delete`/`prio`)
  - `test_sync_prepares_owned_pending_with_zero_others_only_when_first` (two pending OWNED entries on the same pack: exactly one zeroes the other file after `stop`, the second only selects its own file)

- [ ] **Step 2: Run** `pytest tests/test_torrent_download_service.py -v` → new tests FAIL.
- [ ] **Step 3: Implement** `sync()` and helpers as specified; add module-level `_enqueue_optimize(cache_key)` in the service (tests monkeypatch it). `from pathlib import PurePosixPath`. Tests create `tmp_path/"downloads"` as `downloads_path` and pass `hardlink_base=None`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Add TorrentDownloadService.sync with safe release, orphan and race handling"`

---

### Task 6: QbittorrentSyncTask, beat schedule and worker wiring

**Files:**
- Create: `stremio_http_proxy/task/qbittorrent_sync_task.py`
- Modify: `stremio_http_proxy/worker.py`, `stremio_http_proxy/beat.py`, `stremio_http_proxy/container/default_container.py`
- Test: `tests/test_qbittorrent_sync_task.py`, `tests/test_celery_worker_and_beat.py`, `tests/test_default_container.py`

**Interfaces:**
- `QbittorrentSyncTask(AbstractPeriodicTask)`: `name="qbittorrent_sync"`, `task_name="stremio_http_proxy.task.qbittorrent_sync_task"`; `__init__(self, torrent_download_service: TorrentDownloadService, redis_cache_manager: RedisCacheManager | None = None, interval_seconds: int = 30)`; `get_schedule(cls, container)` returns `float(interval_seconds)`; `run()`: if `not service.qbittorrent_client.configured` → log debug and return True; token = `uuid.uuid4().hex`; `ttl = max(interval_seconds * 4, 600)` (normal hardlink import takes seconds; a crash/OOM mid-pass freezes sync for at most 10 minutes instead of 30); a single coroutine `_run_locked()` does `acquire_lock("qbittorrent:sync:lock", token, ttl)` → if not acquired return True → `await service.sync()` (inside the same `asyncio.run`, try/except → return bool) → finally `await redis.release_lock("qbittorrent:sync:lock", token)` (token-conditional Lua, never releases someone else's lock).
- `@shared_task(name=..., bind=True, max_retries=0) def qbittorrent_sync_task(self)` → `DefaultContainer.getInstance().get(QbittorrentSyncTask).run()`.
- `worker.py`: add `"stremio_http_proxy.task.qbittorrent_sync_task"` to `include` and `"stremio_http_proxy.task.qbittorrent_sync_task": {"queue": "default"}` to `task_routes`.
- `beat.py`: `"qbittorrent_sync": {"task": "stremio_http_proxy.task.qbittorrent_sync_task", "schedule": float(os.environ.get("QBITTORRENT_SYNC_INTERVAL_SECONDS") or "30")}` (`import os`) — `or "30"` so an empty value in `.env` doesn't crash beat at startup.
- `default_container.py`: read env vars (list in File structure; `hardlink_base = os.environ.get("CACHE_HARDLINK_BASE") or None`), build `QbittorrentClient`, `TorrentDownloadService` (pass `torrserver_client`, `redis_cache_manager`, `category`, `save_path`, `downloads_path`, `hardlink_base`, `stall_seconds`, `metadata_timeout_seconds`, `metadata_wait_seconds`, `orphan_grace_seconds`, `race_target=self.prefetch_target_completed_per_episode`, `next_episode_prefetch_service`), `QbittorrentSyncTask` (with `interval_seconds=qbittorrent_sync_interval_seconds`); register and bind; pass `race_candidates=self.torrent_race_candidates` to `NextEpisodePrefetchService`; update `.env.example` (all new vars incl. `CACHE_HARDLINK_BASE`).

- [ ] **Step 1: Failing tests**: `test_qbittorrent_sync_task.py` (fake service `sync` async recorder; fake redis with `acquire_lock` True/False and `release_lock` recorder; disabled client → no sync; lock not acquired → no sync, no release; lock acquired → release called with same token; `sync` raising → release still called and run returns False; ttl argument passed ≥ 600); `test_celery_worker_and_beat.py` (route + beat_schedule key present; default schedule 30.0; empty `QBITTORRENT_SYNC_INTERVAL_SECONDS` → 30.0 without crash); `test_default_container.py` (`test_default_container_loads_qbittorrent_env_vars` with env set and defaults check, `hardlink_base` None when unset).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest tests/test_qbittorrent_sync_task.py tests/test_celery_worker_and_beat.py tests/test_default_container.py -v` → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Wire periodic qBittorrent sync task into worker, beat and container"`

---

### Task 7: DownloadMediaTask torrent branch delegates to TorrentDownloadService

**Files:**
- Modify: `stremio_http_proxy/task/download_media_task.py`, `stremio_http_proxy/container/default_container.py`
- Test: `tests/test_download_media_task.py`

**Interfaces:**
- `DownloadMediaTask.__init__(..., torrent_download_service: TorrentDownloadService | None = None, ...)` (keyword after existing params).
- `_execute_locked`: replace `self.cache_manager.mark_downloading(cache_key, attempt=attempt)` with `if self.cache_manager.try_mark_downloading(cache_key, attempt=attempt) is None: self.logger.info("Cache entry %s no longer downloadable (cancelled/ready), skipping", cache_key); return True`. After that: `if ".m3u8" in link: _download_hls` / `elif link.startswith(("http://", "https://")): _download_http` / else: if `torrent_download_service is None` raise RuntimeError; `ok = await self.torrent_download_service.submit(cache_key); return ok` — no `finalize_download`, no `_on_download_completed`. Failure path unchanged (`mark_failed` → switch to `try_mark_failed` first, fallback `mark_failed`), then re-raise for Celery retry. Remove `_download_torrent`; keep `torrserver_client` ctor param for compatibility with existing tests (HTTP/HLS don't use it; can stay).
- Note: existing tests that mock `cache_manager` with MagicMock need `try_mark_downloading.return_value = <CacheEntry>`; update those tests accordingly.

- [ ] **Step 1: Update/add tests**: `test_download_media_task_torrent_delegates_to_service` (fake service AsyncMock submit → True; `finalize_download` not called; `submit.assert_awaited_once_with(key)`); `test_download_media_task_aborts_when_cancelled` (`try_mark_downloading → None`, service not called, returns True); `test_download_media_task_torrent_failure_marks_failed` (submit raises → `try_mark_failed(cache_key, str(exc), attempt=attempt)` called once; `attempt` is not incremented again by `try_mark_failed`; then Celery retry path as today). Patch existing tests so `try_mark_downloading` returns a CacheEntry instead of relying on `mark_downloading`.
- [ ] **Step 2: Run** `pytest tests/test_download_media_task.py -v` → new tests FAIL.
- [ ] **Step 3: Implement**; in `default_container.py` pass `torrent_download_service=torrent_download_service` to `DownloadMediaTask`.
- [ ] **Step 4: Run** `pytest tests/test_download_media_task.py tests/test_default_container.py -v` → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Delegate torrent downloads to TorrentDownloadService and abort cancelled entries"`

---

### Task 8: Race of N candidates (prefetch / season cache only)

**Files:**
- Modify: `stremio_http_proxy/service/download_queue_service.py` (if not already done in Task 4), `stremio_http_proxy/service/next_episode_prefetch_service.py`, `stremio_http_proxy/container/default_container.py`
- Test: `tests/test_next_episode_prefetch_service.py`

**Interfaces:**
- `NextEpisodePrefetchService.__init__(..., race_candidates: int = 1)`; in `_enqueue_candidate_locked`: `limit = max(needed, self.race_candidates)`; loop breaks at `enqueued_count >= limit`; each call passes `race_group=content_id`, `filename=candidate.get("filename")`, `video_size=candidate.get("video_size")`.
- `PlaybackController` never sets `race_group`; prefetch/season-cache entries carry it. When the user plays an episode whose cache entry is already active from prefetch, `CacheManager.enqueue_download` (Task 4 semantics) **keeps** the existing entry's `race_group` and `qb_*` mapping (it does not overwrite them with the play's `None` values) and only backfills `source_filename`/`source_video_size` if missing; a manual play of an uncached episode creates an entry with `race_group=None` (single candidate, no race). Cancel only entries that have the same `race_group` as the winner, so manual playback of the same episode (same cache_key) is the winner itself and unaffected.
- Season cache (`hub_service.cache_season` → `fetch_media_task` → `enqueue_candidate_for_content`) inherits this automatically.
- `count_active_or_ready_for_content` unchanged (CANCELLED not counted); `is_candidate_attempted` returns False for CANCELLED so a lost candidate can be re-enqueued later.

- [ ] **Step 1: Failing tests**: `test_prefetch_races_configured_candidates_and_sets_race_group` (`race_candidates=2`, 4 streams → 2 enqueues, both `race_group="tt123:1:2"` (the `content_id`) and `filename`/`video_size` passed when the stream has `behaviorHints: {"filename": "S01E02.mkv", "videoSize": 123}`); `test_prefetch_race_candidates_never_below_needed` (`target_completed_per_episode=3, race_candidates=2` → 3 enqueues); `test_playback_does_not_pass_race_group` in `test_playback_controller.py` (assert `race_group` not in the kwargs passed by `/play`); and `test_play_on_prefetched_active_entry_keeps_race_group` (CacheManager-level: active entry with race_group + mapping + play job with race_group=None → unchanged).
- [ ] **Step 2: Run** → new tests FAIL.
- [ ] **Step 3: Implement**; pass `race_candidates=self.torrent_race_candidates` in container.
- [ ] **Step 4: Run full suite** `pytest -q` → PASS.
- [ ] **Step 5: Commit** `git add -A && git commit -m "Race N torrent candidates for prefetched episodes"`

**Note on the race and manual playback:** `PlaybackController` (`/play`) does not set `race_group`. If the user plays an episode that prefetch already enqueued, the same `cache_key` is reused (entry keeps its `race_group`); a manual play of an uncached movie/episode is a single-candidate download with no race. Race losers are only cancelled when the winner's `race_group` reaches `race_target` (default from `PREFETCH_TARGET_COMPLETED_PER_EPISODE`, usually 1; `TORRENT_RACE_CANDIDATES=N` only controls how many candidates are started in parallel).

---

### Task 9: Infra Ansible (`~/workspace/capimichi-home`)

**Files:**
- Modify: `roles/stremio_http_proxy/defaults/main.yml`, `templates/.env.j2`, `templates/docker-compose.override.yml.j2`, `tasks/main.yml`

Changes:
- defaults/main.yml:
```yaml
stremio_http_proxy_qbittorrent_url: "http://{{ qbittorrent_container_name | default('qbittorrent') }}:{{ qbittorrent_service_port | default(8080) }}"
stremio_http_proxy_qbittorrent_network: "{{ qbittorrent_network | default('qbittorrent') }}"
# Worker bind: the common host ancestor of the cache (/mnt/wd/stremio_http_proxy/var)
# and of qB's downloads (/mnt/wd/downloads), mounted at the SAME path inside the
# container so os.link() stays on one mount (two sibling binds -> EXDEV).
stremio_http_proxy_cache_common_host_path: "/mnt/wd"
stremio_http_proxy_cache_hardlink_base: "/mnt/wd/stremio_http_proxy/var/cache"
stremio_http_proxy_qbittorrent_downloads_host_path: "{{ qbittorrent_downloads_path | default('/mnt/wd/downloads') }}"
stremio_http_proxy_qbittorrent_downloads_path: "{{ stremio_http_proxy_qbittorrent_downloads_host_path }}"
stremio_http_proxy_qbittorrent_category: "stremio-proxy"
stremio_http_proxy_qbittorrent_save_path: "/downloads/stremio-proxy"
stremio_http_proxy_qbittorrent_sync_interval_seconds: "30"
stremio_http_proxy_qbittorrent_stall_seconds: "600"
stremio_http_proxy_qbittorrent_metadata_timeout_seconds: "300"
stremio_http_proxy_qbittorrent_metadata_wait_seconds: "5"
stremio_http_proxy_qbittorrent_orphan_grace_seconds: "600"
stremio_http_proxy_torrent_race_candidates: "2"
```
(`stremio_http_proxy_qbittorrent_downloads_path` is the **local** path in the worker, i.e. `/mnt/wd/downloads`; qB's own save/temp paths stay `/downloads/...` on the qB side.)
- `.env.j2` additions:
```
QBITTORRENT_URL={{ stremio_http_proxy_qbittorrent_url }}
QBITTORRENT_USERNAME={{ vault_qbittorrent_webui_username }}
QBITTORRENT_PASSWORD={{ vault_qbittorrent_webui_password }}
QBITTORRENT_CATEGORY={{ stremio_http_proxy_qbittorrent_category }}
QBITTORRENT_SAVE_PATH={{ stremio_http_proxy_qbittorrent_save_path }}
QBITTORRENT_DOWNLOADS_PATH={{ stremio_http_proxy_qbittorrent_downloads_path }}
CACHE_HARDLINK_BASE={{ stremio_http_proxy_cache_hardlink_base }}
QBITTORRENT_SYNC_INTERVAL_SECONDS={{ stremio_http_proxy_qbittorrent_sync_interval_seconds }}
QBITTORRENT_STALL_SECONDS={{ stremio_http_proxy_qbittorrent_stall_seconds }}
QBITTORRENT_METADATA_TIMEOUT_SECONDS={{ stremio_http_proxy_qbittorrent_metadata_timeout_seconds }}
QBITTORRENT_METADATA_WAIT_SECONDS={{ stremio_http_proxy_qbittorrent_metadata_wait_seconds }}
QBITTORRENT_ORPHAN_GRACE_SECONDS={{ stremio_http_proxy_qbittorrent_orphan_grace_seconds }}
TORRENT_RACE_CANDIDATES={{ stremio_http_proxy_torrent_race_candidates }}
```
  Compose `env_file` applies `$`-interpolation; the vault password must be free of characters Compose parses (`$`, `#`, spaces, quotes). Add an assert at the top of the role (next to the worker-replicas assert):
```yaml
- name: Validate qBittorrent WebUI credentials are Compose-safe
  ansible.builtin.assert:
    that:
      - vault_qbittorrent_webui_username is string
      - vault_qbittorrent_webui_password is string
      - vault_qbittorrent_webui_username is match('^[A-Za-z0-9._-]+$')
      - vault_qbittorrent_webui_password is match('^[A-Za-z0-9._-]+$')
    fail_msg: >-
      vault_qbittorrent_webui_username/password devono contenere solo
      [A-Za-z0-9._-]: il .env è letto da Docker Compose con interpolazione di $ e #.
  tags:
    - stremio_http_proxy
```
  The regex is stricter than strictly needed (Compose itself only interpolates `$`, comments `#`, splits whitespace and interprets quotes); a password containing e.g. `!` or `@` fails the assert: rotate the qBittorrent WebUI password to a Compose-safe value (update the vault) before deploying.
- `docker-compose.override.yml.j2`: in `stremio-http-proxy-worker`, keep `/app/var` and add ONE bind of the common ancestor at the same path:
```yaml
  stremio-http-proxy-worker:
    volumes:
      - type: bind
        source: {{ stremio_http_proxy_var_path | quote }}
        target: "/app/var"
      - type: bind
        source: {{ stremio_http_proxy_cache_common_host_path | quote }}
        target: {{ stremio_http_proxy_cache_common_host_path | quote }}
    extra_hosts:
      - "host.docker.internal:host-gateway"
    networks:
      - default
      - {{ stremio_http_proxy_traefik_network }}
      - {{ stremio_http_proxy_qbittorrent_network }}
```
and in the bottom `networks:` map add:
```yaml
  {{ stremio_http_proxy_qbittorrent_network }}:
    external: true
```
- `tasks/main.yml`: before the compose task add
```yaml
- name: Ensure qBittorrent docker network exists for stremio http proxy
  community.docker.docker_network:
    name: "{{ stremio_http_proxy_qbittorrent_network }}"
    state: present
  when: not ansible_check_mode
  tags:
    - stremio_http_proxy
```
- Deploy order note: the role's compose task uses `build: always, recreate: always` for the whole stack, so the migration must run as a one-off pre-step (Task 10 Step 1) before that task, not inside Ansible (check mode safe). `vault_qbittorrent_webui_username/password` live in `inventory/group_vars/qbittorrent/secrets.yml` and are in scope because host `home` belongs to both `qbittorrent` and `stremio_http_proxy` groups. The override template currently only declares `stremio-http-proxy` networks `default` + traefik and worker `default` + traefik; add the `qbittorrent` network to **worker** (beat and web app do not call qBittorrent; beat only schedules sync, the task runs in worker; `QbittorrentSyncTask.get_schedule` reads env in beat, so `.env` is loaded by the compose `env_file` for beat too).

- [ ] **Step 1: Edit files**, [ ] **Step 2:** `ansible-playbook playbooks/services/stremio_http_proxy.yml --syntax-check` and `--check --diff --vault-password-file ~/.vault_pass` → review diff output, [ ] **Step 3:** report; real deploy and migration left to the user.

---

### Task 10: Deploy and end-to-end verification (user runs the deploy)

- [ ] **Step 1 (migration before restart):** project dir is `{{ stremio_http_proxy_project_path }}` = `{{ docker_root }}/stremio-http-proxy`; service name `stremio-http-proxy`; `alembic.ini` is in `/app` and the command is `python -m alembic upgrade head`. The role's single compose task syncs the repo AND rebuilds/recreates, so do the migration in two manual steps on the host **after** the new code is in the project dir and **before** the playbook runs: (a) pull the new commit in the host clone (`cd <docker_root>/stremio-http-proxy && git fetch && git checkout <new-commit>` using the existing deploy key clone; or run the playbook once with the git task only via `--tags` is not possible since all tasks share the tag, so use git directly), (b) `docker compose build stremio-http-proxy && docker compose run --rm --no-deps stremio-http-proxy python -m alembic upgrade head` (needs only the existing `.env` with `DATABASE_URL`; the override may not have the new vars yet). Verify `alembic_version` = `009_add_qbittorrent_fields` (e.g. `docker compose exec db mariadb -u root -p"$MARIADB_ROOT_PASSWORD" -e "select * from alembic_version" stremio_http_proxy`).
- [ ] **Step 2:** `ansible-playbook playbooks/services/stremio_http_proxy.yml --vault-password-file ~/.vault_pass` (user). Confirm: `docker ps` qBittorrent healthy + proxy/worker/beat up; worker container (`docker inspect <worker> --format '{{.Mounts}}'`) shows network `qbittorrent`, bind `/mnt/wd -> /mnt/wd` and `/mnt/wd/stremio_http_proxy/var -> /app/var`; `docker exec <worker> printenv CACHE_HARDLINK_BASE QBITTORRENT_DOWNLOADS_PATH` match the defaults.
- [ ] **Step 3:** Play a movie not in cache (Spider-Man tt0145487 as before) → qBittorrent WebUI shows the torrent in category `stremio-proxy` with tags `stremio-proxy:owned` + `sp-g:stremio-proxy:...`, only the target file priority normal; `/downloads` dashboard shows growing bytes; sync log shows no errors.
- [ ] **Step 4:** When complete: entry becomes `ready` (via `optimizing`), `/mnt/wd/stremio_http_proxy/var/cache/<hash>/<idx>.media` exists, torrent removed from qBittorrent. Hardlink check: before qB deletes the source (`stat -c '%i %h %n' <src> <media>` from the host) both show the **same inode** and link count 2; after the torrent is removed the media file keeps link count 1 and the same inode. (An independent inode with the same content would mean the copy fallback ran — investigate EXDEV/bind layout if so.)
- [ ] **Step 5:** Series prefetch: after `PREFETCH_DELAY_SECONDS` up to 2 torrents for next episode appear (when 2 valid candidates exist); first completion cancels/removes the loser; only one cache entry reaches ready.
- [ ] **Step 6:** Stall: there is no "pause" shortcut — `stoppedDL` on an OWNED torrent is treated as a crashed submit and restarted by sync, not stalled. To test: play an obscure uncached movie and block peers (or remove all trackers' peers via a magnet without peers / firewall the qB torrent port) so it sits in `stalledDL`, wait > `QBITTORRENT_STALL_SECONDS` → entry `failed`, torrent removed, fallback enqueued. Verify a queued torrent (`queuedDL` after lowering qB's max active downloads) is NOT killed; verify an ADOPTED torrent paused by the user stays paused and is not failed.
- [ ] **Step 7:** qBittorrent down: `ssh home 'docker stop qbittorrent'` → sync logs error and does not touch entries; restart → resumes. Invalid credentials → login backoff observed (no login spam every 30 s).

---

### Self-review notes

- Reviewer points addressed: per-call AsyncClient (Task 3), magnet stop-before-priorities and per-infohash Redis lock (Task 4), no zeroing on shared infohash (Task 4), delete only when no active DB entry on hash + no other active file + orphan grace period + qb_owner written right after add (Task 4/5), ADOPTED never deleted / priority only released if we raised it / tags removed only when no active entry uses the hash (Task 5), conditional SQL transitions and CANCELLED abort in `_execute_locked` (Tasks 2, 7), stall ignores queued/checking/moving/meta and resets clock in healthy-waiting states (Task 5), MOVING state and import gate on `progress >= 1` (Tasks 1, 5), sync lock TTL `max(4*interval, 600)` with Lua token release (Tasks 2, 6), race cancellation only at `race_target` (Task 5), race_group only from prefetch/season (Tasks 4, 8), `Fails.` body handling + 403 backoff (Task 3), magnet redirect from `.torrent` URL (Task 4), `pausedUP` → SEEDING (Task 1), infohash normalization via `normalize_infohash` + `infohash_v1` (Tasks 4, 5), `createCategory` + sanitized group tag with hash suffix (Tasks 3, 4), TorrServer decoupled via `source_filename`/`source_video_size` columns with fallback (Tasks 1, 4), safe path resolution under `downloads_path` + `content_path` for adopted (Task 5), `int(file.size * file.progress)` and `get_min_cache_size` enforced (Task 5), short metadata wait (5 s) with sync finishing preparation (Tasks 4, 5), explicit migration before restart (Task 10), enum filename `qbittorrent_state_enum.py` consistent, FakeQb updates `existing` after add, YAML indentation fixed, temp path with `savepath` and `contentLayout=Original` verified in probe.
- Check `dashboard_service.py`/`hub_service.py` status label maps for `cancelled` in Task 1; add a label only if an explicit dict exists.

**v2 Plannotator feedback addressed (second round):**
- Hardlink EXDEV: Task 9 worker mounts `/mnt/wd:/mnt/wd` (single mount for cache + downloads) and sets `CACHE_HARDLINK_BASE=/mnt/wd/stremio_http_proxy/var/cache`, `QBITTORRENT_DOWNLOADS_PATH=/mnt/wd/downloads`; Task 2 `import_completed_file` writes `<idx>.media.import`, hardlinks via `hardlink_base`, falls back to `copy2`, unlinks staging on failure before re-raising; Task 5 runs import via `asyncio.to_thread` (sync lock TTL `max(4*interval, 600)`); Task 10 Step 4 stat wording corrected (same inode + link count 2 → 1, copy fallback = independent inode).
- Cancelled sweep loop: Task 2 `clear_qb_mapping` (conditional UPDATE clearing `qb_file_index/qb_rel_path/qb_owner/qb_raised_priority` for CANCELLED/FAILED) called right after `_release_entry` or when the torrent is absent (Task 5 Step 6); rows with `qb_owner None` skipped.
- `enqueue_download` semantics: Task 4 resets `qb_*` and overwrites `race_group`/`source_*` only when re-enqueueing an inactive entry (MISSING/FAILED/CANCELLED/DELETED); active entries (incl. `/play` with `race_group=None`) keep their `race_group` and mapping, backfilling only missing `source_filename`/`source_video_size`; tests added.
- submit/`_prepare` bugs: stop only for `OWNED and zero_others` and return False if not STOPPED within 5 s (never `filePrio` while running); ADOPTED order is get_files → choose_file/`_target_path` (awaited; raises before any mutation) → raise priority if 0 → `try_set_qb_mapping` (rollback prio if False, no tags) → `add_tags` → start if raised and stopped; empty files on ADOPTED writes mapping `ADOPTED` with no tags; `set_file_priorities` no-ops on empty list; `_target_path` awaited in all branches.
- State enum: `UNKNOWN` is downloading activity only (not healthy waiting), `error`/`missingFiles` → `ERROR` (`is_error`), `stoppedDL` not healthy; sync restarts OWNED stopped torrents, leaves ADOPTED stopped alone, never stalls stopped; Task 10 Step 6 simulates real `stalledDL` instead of pausing.
- Hybrid torrents: every qB call in sync (`get_files`, `set_file_priorities`, `start`, `stop`, `delete`, `remove_tags`, orphan cleanup) uses `t.hash`.
- `_local_path_for`: `PurePosixPath` guarded for empty `save_path`/`download_path`, `ValueError` on `relative_to`, `lstrip("/")` on `file.name`, exact basename comparison for `content_path`, `local.is_file()` check; anti-traversal `is_relative_to`.
- No `delete_files=False` fallback in `_maybe_delete_or_detag` (retry next pass).
- TempPathEnabled season packs: import per-file from `download_path` when `file.progress >= 1.0` and state not MOVING/CHECKING, `save_path` first; documented in Design facts.
- Tests: FakeQb.start sets `has_metadata=True` (magnet tests no longer time out), FakeQb.set_file_priorities ignores empty; added adopted-never-stop, adopted-no-metadata mapping, min-size rejection, ambiguous foreign no tags, category-derived tags, hybrid hash, moving/checking, content_path basename, outside-downloads/traversal, stopped/error states, on_download_failed gating, thread import, delete failure, cancelled sweep+clear.
- Client: 403 re-login sets `SID` cookie explicitly before retry; `ensure_category` ignores only "already exists" (409), re-raises network/auth/5xx.
- `min_cache_size` checked in `_prepare` on `chosen.size` before starting.
- Consistency: `tag_owned`/`tag_adopted`/`group_tags_from` derived from `category`; beat uses `float(os.environ.get(...) or "30")`; `try_mark_failed` does not increment `attempt`; `on_download_failed` called only when `try_mark_failed` returns True; File structure/Task 2 aligned on `try_mark_downloading` allowed set, `try_mark_failed` signature and `CacheEntryModel`; Task 5 entry lookup stated with `(cache_key, entry)` tuples; Task 9 `.env.j2` asserts Compose-safe vault credentials; Task 10 Step 1 uses `python -m alembic upgrade head` after syncing the new code to the host (manual git pull, then build + one-off run before the playbook), Step 2 verifies `/mnt/wd -> /mnt/wd` bind and env vars.
