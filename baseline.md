# Code standards — baseline (stremio-http-proxy)

Measured 2027-01-01 on `master` @ `75680fc`. These are the values the ratchet
thresholds are set on: the gate passes on today's code and fails on any new
regression. Lower each limit toward the target when the code improves; never
raise it.

Standard: `~/.local/share/code-standards/`.

## Measurements

| Measure | Tool / command | Today | Threshold (ratchet) | Target |
|---|---|---|---|---|
| Tests | `python3 -m pytest -q` | 383 passed (379 unit + 4 architecture, ~9 s) | must pass | — |
| Lint debt (E4/E7/E9/F) | `ruff check .` | 36 findings in 14 files (F401 14, F841 10, E702 6, E402 2, E701 2, E401 1, F541 1) — whitelisted per file | 0 new | 0 |
| Complexity (CCN) | `ruff C901` | worst 31 `_process_entry` (torrent_download_service.py:524), 30 `get_recent_media`, 28 `rank_torrent_files`; 18 over 12 | max-complexity 31 | 12 |
| Branches | `ruff PLR0912` | worst 33; 10 over 12 | max-branches 33 | 12 |
| Statements | `ruff PLR0915` | worst 88; 8 over 60 | max-statements 88 | 60 |
| Params | `ruff PLR0913` | worst 16 (`TorrentDownloadService.__init__`); 28 over 5 | max-args 16 | 5 |
| Function length | `lizard -L` | worst 218 lines `_init_bindings` (default_container.py:148) | 218 | 60 |
| Function CCN (lizard) | `lizard -C` | worst 55 `rank_torrent_files` (file_match_helper.py:87) | 55 | 12 |
| Dead code | `vulture stremio_http_proxy --min-confidence 80` | 4 findings (2 click callback args in `worker_command.py:11`, 2 unused imports in `torrent_download_service.py:9`) — whitelisted | 0 new | 0 |
| Duplication | `jscpd . --config .jscpd.json` (70 tokens / 6 lines) | 15 clones, 207 lines, 1.3 % (mostly tests) | 3 % | 3 % |
| File length (info) | `wc -l` | largest `manager/cache_manager.py` 1233, `service/torrent_download_service.py` 851 | info only (not gated) | 300 |

At the target thresholds lizard alone flags 78 functions (CCN > 12, length > 60,
params > 5) and ruff C901/PLR flags 53 more findings: the debt is concentrated
in `torrent_download_service.py`, `hub_service.py`, `file_match_helper.py`,
`default_container.py`, `cache_manager.py`.

## Layering debt (architecture test + boundary script whitelists)

Known violations, listed in `tests/architecture/test_architecture.py`
(`ALLOWED_*`) and `scripts/check_boundaries.py` (`ALLOWED_BELOW`). New ones
fail the check.

### Forbidden layer imports (1)

- `client/upstream_cached_client.py` → `manager/redis_cache_manager.py`
  (client depends on a manager).

Fixed: `service/hub_service.py` no longer imports the Celery app from
`worker.py`; it asks the injected `JobQueueManager.inspect_tasks()`.
Services no longer import `task/` modules either: they queue work through the
injected `JobQueueManager` (`manager/job_queue_manager.py`), which publishes
by task name (`send_task`) without importing task modules.

### Entry points importing repository / client / manager (13)

- Controllers: `browser_controller.py` (JinjaManager, MediaRepository,
  MediaItemRepository), `dashboard_controller.py` (JinjaManager),
  `playback_controller.py` (TorrServerClient, PlaybackHistoryRepository).
- Tasks: `cleanup_cache_task.py` (CacheManager), `download_media_task.py`
  (TorrServerClient, CacheManager, RedisCacheManager),
  `optimize_media_task.py` (CacheManager, RedisCacheManager),
  `qbittorrent_sync_task.py` (RedisCacheManager).

### Env reads outside container/ (3 files)

- `command/worker_command.py` (4), `manager/db_manager.py` (1),
  `task/download_media_task.py` (1). Fixed: `worker.py` and `beat.py` obtain
  the Celery app (configured from `CELERY_*` env vars in the container) via
  `DefaultContainer.getInstance().get(Celery)`.

### HTTP outside client/ (3 files)

- `manager/media_asset_manager.py:55`, `service/torrent_download_service.py:306`,
  `task/download_media_task.py:297,303` — raw `httpx.AsyncClient` calls.

## Rules that pass today (not whitelisted)

- No import cycles between services (graph is acyclic).
- No `service → controller/command/task` back-calls.
- No `task → task` calls: a task never enqueues or invokes another task
  (`download_media_task` delegates optimization to
  `TorrentDownloadService.request_optimization`).
- `celery`/`kombu` imported only in `task/`, `manager/`, `container/`,
  `worker.py`, `beat.py`; never in `service/`.
- `task/__init__.py` empty (importing `task_names` never loads task code).
- Task contract: every name in `task_names.TASK_QUEUE` is registered in the
  Celery app; `task_routes` match the contract; the worker consumes every
  queue in it (`default`, `downloads`, `transcode`).
- The Celery app is built once in the container and set as default in every
  process; the API process publishes on the configured app (regression test
  `test_api_process_has_configured_default_celery_app`).
- Repositories import only `entity/`, `manager/` (DbManager), `helper/`.
- Helpers import nothing from repository/client/manager.
- Commit/rollback only in `manager/db_manager.py` (DatabaseManager).

## How to check

```bash
make check        # full local run (no hosted CI)
make check-fast   # staged-file hooks only
```

Secrets: `scripts/scan_secrets.sh` (staged diff), `scripts/scan_secrets.sh --all`
(history). Historical findings filtered in `betterleaks.toml`
(`test_tmdb*.py` dummy keys, `docs/plans` example passwords, test fixtures).
