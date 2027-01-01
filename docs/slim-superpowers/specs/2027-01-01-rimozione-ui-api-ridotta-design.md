# Design: Tappa 1 — Rimozione UI e API ridotta

**Data**: 2027-01-01
**Stato**: approvato (design); spec da tradurre in piano
**Ambito**: `stremio-http-proxy` + `capimichi-home` (ruolo `stremio_http_proxy`)
**Roadmap**: Tappa 1 di `2027-01-01-roadmap-semplificazione-design.md`

## Obiettivo

L'unica interfaccia esterna del proxy diventa Stremio + `/play` + `/health`.
Spariscono dashboard, browser, hub, template, asset statici, auth dashboard,
metadati TMDB e cronologia visione. Le ricerche "l'episodio è già in cache?"
passano da `media_item_id`/`media`/`media_item` a `cache_entries.content_id`
(formato canonico senza prefisso). Le tabelle `media`, `media_item`,
`playback_history` e la colonna `media_item_id` restano nel DB fino alla
Tappa 4, ma nessuno le legge più.

## 1. Superficie HTTP che resta

| Metodo | Rotta | Controller |
|---|---|---|
| GET | `/manifest.json`, `/catalog/{type}/{id}.json`, `/meta/{type}/{id}.json`, `/stream/{type}/{id}.json`, `/subtitles/{type}/{id}.json` | `AddonController` |
| GET, HEAD | `/play` | `PlaybackController` |
| GET | `/health` (`{"status": "ok"}`) | `HealthController` |
| GET, HEAD | `/cache/{infohash}/{index}` (URL firmata) | `CacheController.serve` |

Spariscono:

- rotte `/`, `/dashboard/*`, `/api/browser/*`, `/api/hub/*`, `/downloads`,
  `/media/*`, `/static/*`, `/favicon.ico`;
- `CacheController.downloads` e le sue dipendenze `DashboardService`,
  `BasicAuthService`;
- `HealthController.favicon` (via `FileResponse`);
- il mount `/static`, il mount `/media` e `os.makedirs(media_dir)` in
  `api.py`;
- `Depends(require_auth)` e `BasicAuthService`.

`CORSMiddleware` resta com'è.

## 2. Moduli eliminati

- Controller: `dashboard_controller.py`, `browser_controller.py`,
  `hub_controller.py`.
- Manager: `jinja_manager.py`, `media_asset_manager.py`.
- Service: `dashboard_service.py`, `content_browser_service.py`,
  `hub_service.py`, `media_metadata_service.py`, `basic_auth_service.py`.
- Repository: `media_repository.py`, `media_item_repository.py`,
  `playback_history_repository.py`.
- Client: `tmdb_client.py`.
- Entity: `media.py`, `media_item.py`, `playback_history.py` (le tabelle
  restano nel DB, il drop è in Tappa 4).
- Task: `enrich_media_metadata_task.py`, `fetch_media_task.py` (era
  invocato solo da `HubService`; il prefetch usa `fetch_next_episode_task`).
- Asset: `templates/`, `static/`; `Dockerfile` perde `COPY templates` e
  `COPY static`.
- Env lette in `default_container.py`: `DASHBOARD_BASIC_AUTH_USER`,
  `DASHBOARD_BASIC_AUTH_PASSWORD`, `TMDB_API_KEY`, `MEDIA_DIR`,
  `TEMPLATE_DIR`. `APP_NAME` resta (nome app Celery/FastAPI).

Test: eliminati `test_browser_controller.py`, `test_dashboard_controller.py`,
`test_dashboard_service.py`, `test_hub_controller.py`, `test_hub_service.py`,
`test_jinja_manager.py`, `test_media_asset_manager.py`,
`test_media_repository.py`, `test_basic_auth_service.py`;
`test_cache_controller.py` ridotto a `serve`. Aggiornati
`test_architecture.py`, `test_default_container.py`, `test_cache_manager.py`,
`test_cache_service.py`, `test_playback_controller.py`,
`test_celery_worker_and_beat.py`, `test_tasks.py`, `fakes/job_queue.py`.

## 3. Lookup "per content" su `cache_entries.content_id`

**Formato canonico, senza prefisso**:

- episodio di serie: `tt0149460:1:3` (imdb_id:stagione:episodio)
- film: `tt0111161` (imdb_id)

Normalizzazione in `content_id_helper.py` (accanto a `parse_content_id`):
riusa il parser, toglie i prefissi `series:`/`movie:`, lascia il canonico
invariato. La stessa normalizzazione si applica in scrittura (enqueue) e in
lettura (query).

**Riscritte su `content_id`** (in `CacheManager`):

- `get_ready_entry_by_content(infohash, content_id)` — resta con infohash:
  "in questo torrent quell'episodio è già pronto?"
- `get_ready_entries_by_content(content_id)` — per "[Cache Locale]" anche con
  torrent diversi
- `count_ready_for_content(content_id)`
- `count_active_or_ready_for_content(content_id)` — prefetch

**Eliminate** (solo UI): `get_entries_for_content`,
`get_entries_for_content_prefix`, `summarize_entries_by_media`,
`_resolve_content_id`. `_to_model` legge `record.content_id` diretto.
`is_content_ready` resta (delega).

**Altri punti**:

- `DownloadQueueService`: niente `MediaMetadataService`, niente
  `media_item_id`; `DownloadJob` perde `media_item_id`.
- `PlaybackController`: `_record_playback` sostituito da un log
  (`logger.info` con link, content_id, index); via `PlaybackHistoryRepository`
  e `MediaMetadataService`.
- `model/cache_entry.py`: via `media_item_id` (la colonna DB resta nullable
  e non scritta fino alla Tappa 4).
- `enqueue_download` in `CacheManager`: continua a scrivere `content_id`
  (normalizzato) e non `media_item_id`.

## 4. Backfill delle entry esistenti

Una tantum, prima che le tabelle diventino inutilizzate:

- per ogni riga `cache_entries` con `content_id` NULL e `media_item_id`
  valorizzato: ricava il canonico da `media_item` join `media`
  (`imdb_id:stagione:episodio` per gli episodi, `imdb_id` per i film);
- normalizza le righe che hanno `content_id` con prefisso `series:`/`movie:`
  al canonico.

Va fatta come migrazione Alembic (le tabelle `media`/`media_item` esistono
ancora; il drop è in Tappa 4) oppure come script applicativo idempotente,
scelto nel piano.

## 5. Task, coda, composition root

- `task_names.py`: via `FETCH_MEDIA_TASK`, `ENRICH_MEDIA_METADATA_TASK` e le
  voci in `TASK_QUEUE`.
- `job_queue_manager.py`: via `enqueue_fetch_media`,
  `enqueue_enrich_media_metadata`.
- `default_container.py`: via binding e costruzione di `TMDBClient`,
  `MediaMetadataService`, `MediaAssetManager`, `ContentBrowserService`,
  `HubService`, `JinjaManager`, `DashboardService`,
  `PlaybackHistoryRepository`, `MediaRepository`, `MediaItemRepository`,
  `BasicAuthService`, `EnrichMediaMetadataTask`, `FetchMediaTask`; via
  parametri `template_dir`, `media_dir`, `tmdb_api_key`,
  `dashboard_basic_auth_*`; aggiornati `task_registry` e
  `CELERY_TASK_MODULES`.
- `api.py`: via include dei tre controller UI, mount `/static`, `/media`,
  `os.makedirs(media_dir)`.

## 6. Ansible (`capimichi-home`)

- `roles/stremio_http_proxy/templates/.env.j2`: via
  `DASHBOARD_BASIC_AUTH_USER`, `DASHBOARD_BASIC_AUTH_PASSWORD`,
  `TMDB_API_KEY`.
- `roles/stremio_http_proxy/defaults/main.yml`: via
  `stremio_http_proxy_dashboard_basic_auth_user`, la password
  corrispondente (in defaults o vault) e
  `stremio_http_proxy_tmdb_api_key`.
- Nessuna modifica a compose, volumi, rete o altri ruoli.

## 7. Criteri di chiusura

- `make check` verde; `baseline.md` aggiornata al ribasso; whitelist
  architecture/boundary ristrette (via le voci dei moduli eliminati).
- Nessun riferimento nel codice a `jinja`, `template`, `static/`, `TMDB`,
  `MediaMetadata`, `PlaybackHistory`, `media_item_id`.
- Deploy su `home` e verifica:
  - `/health` → `{"status": "ok"}`;
  - `/manifest.json` → payload dell'addon;
  - `/stream/series/tt0149460:1:3.json` → stream riscritti, `[Cache Locale]`
    per le entry pronte;
  - `/play` di un episodio pronto → 307 a `/cache/...` e file servito;
    di un episodio non in cache → 307 a TorrServer e coda popolata;
  - `/dashboard`, `/api/hub/*`, `/api/browser/*`, `/static/*` → 404;
  - dopo il backfill: entry `READY` in prod con `content_id` valorizzato.

## 8. Punti lasciati al piano

- Traduzione esatta del backfill (migrazione Alembic con `batch_alter_table`
  o script idempotente) e della normalizzazione `content_id` (nome funzione,
  posizione).
- CORS: confermare che resti (nessun costo).
- `APP_NAME`: confermato che resta (usato da Celery/FastAPI).
