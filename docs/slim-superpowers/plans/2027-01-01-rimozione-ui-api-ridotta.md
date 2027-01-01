# Tappa 1 — Rimozione UI e API ridotta: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminare dashboard/browser/hub/TMDB/playback-history, tenere solo le rotte Stremio + `/play` + `/health` + `/cache/...`, e spostare i lookup "è in cache?" da `media_item_id` a `cache_entries.content_id` (canonico senza prefisso), con backfill delle righe esistenti.

**Architecture:** `CacheManager` interroga `cache_entries.content_id == normalize_content_id(content_id)`; `_to_model` legge `record.content_id`, `enqueue_download` scrive il canonico. Moduli UI/dominio eliminati; il composition root (`default_container.py`) e `api.py` perdono binding, router e mount. Una migrazione Alembic dati (`011_backfill_content_id`) riempie/normalizza `content_id` prima che le tabelle `media`/`media_items` diventino inutilizzate (il drop è in Tappa 4). Il ruolo Ansible smette di iniettare le env rimosse.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy + Alembic (MariaDB in prod, SQLite nei test), injector, Celery, pytest, Ansible.

Spec di riferimento: `docs/slim-superpowers/specs/2027-01-01-rimozione-ui-api-ridotta-design.md`.

## Global Constraints

- Env vars solo in `stremio_http_proxy/container/default_container.py`. `__init__.py` sempre vuoti. Niente `dataclass`; model in `model/`, entity in `entity/`, `StrEnum` in `enum/`, manager in `manager/`, service in `service/`; i controller parlano solo con i service.
- Niente stringhe grezze per stati/opzioni di dominio (es. `"series:"`/`"movie:"` restano costanti private in `content_id_helper.py`).
- Le liste whitelist (`ALLOWED_*`, `ALLOWED_BELOW`, `per-file-ignores`, `vulture_whitelist.py`) solo si accorciano: rimuovere le voci dei moduli eliminati, mai aggiungerne.
- `make check` deve restare verde; `baseline.md` aggiornata al ribasso (misure e whitelist).
- Commit solo dei file toccati (niente `git add -A`, mai `.env`/secret). Footer: `Co-Authored-By: Claude Code <noreply@anthropic.com>`.
- `capimichi-home` ha già `M SECURITY_PROBLEMS.md` e `master` ahead 1: non toccarli, committare solo i file di questo piano. Un `git push origin master` spedirebbe anche quel commit preesistente: prima di pushare ispezionarlo con `git log origin/master..master` e chiedere conferma all'utente (Task 8).
- Non modificare dotfile gestiti da chezmoi. Deploy prod solo nell'ultima task, dopo `make check` verde e push su `master`.
- Formato canonico `content_id`: episodio `tt0149460:1:3`, film `tt0111161` (nessun prefisso `series:`/`movie:`).

## File structure

- `stremio_http_proxy/helper/content_id_helper.py` — aggiunge `normalize_content_id`.
- `stremio_http_proxy/manager/cache_manager.py` — lookup su `content_id`, niente `media_item_id`, rimozione funzioni UI.
- `stremio_http_proxy/model/cache_entry.py`, `model/download_job.py` — via `media_item_id` (e il `content_id` duplicato nel model).
- `stremio_http_proxy/service/download_queue_service.py`, `controller/playback_controller.py` — via metadata/history.
- `alembic/versions/011_backfill_content_id.py` — backfill + normalizzazione (nuovo).
- `stremio_http_proxy/api.py`, `controller/cache_controller.py`, `controller/health_controller.py`, `container/default_container.py`, `task_names.py`, `manager/job_queue_manager.py`, `manager/db_manager.py`, `alembic/env.py`, `Dockerfile`, `pyproject.toml` — rimozione UI e wiring.
- Eliminati: controller `dashboard_controller.py`, `browser_controller.py`, `hub_controller.py`; manager `jinja_manager.py`, `media_asset_manager.py`; service `dashboard_service.py`, `content_browser_service.py`, `hub_service.py`, `media_metadata_service.py`, `basic_auth_service.py`; repository `media_repository.py`, `media_item_repository.py`, `playback_history_repository.py`; client `tmdb_client.py`; entity `media.py`, `media_item.py`, `playback_history.py`; task `enrich_media_metadata_task.py`, `fetch_media_task.py`; model `download_status.py` (orfano della dashboard); directory `templates/`, `static/`.
- Test: eliminati i 9 file UI (`test_browser_controller.py`, `test_dashboard_controller.py`, `test_dashboard_service.py`, `test_hub_controller.py`, `test_hub_service.py`, `test_jinja_manager.py`, `test_media_asset_manager.py`, `test_media_repository.py`, `test_basic_auth_service.py`); adattati `test_cache_manager.py`, `test_cache_service.py`, `test_cache_controller.py`, `test_default_container.py`, `test_celery_worker_and_beat.py`, `test_tasks.py`, `fakes/job_queue.py`, `tests/architecture/test_architecture.py`, `scripts/check_boundaries.py`; nuovi `tests/test_content_id_helper.py`, `tests/test_backfill_content_id_migration.py`.
- Ansible (`~/workspace/capimichi-home`): `roles/stremio_http_proxy/templates/.env.j2`, `roles/stremio_http_proxy/defaults/main.yml`, `roles/stremio_http_proxy/tasks/main.yml`, `inventory/group_vars/stremio_http_proxy/vars.yml`, `inventory/group_vars/stremio_http_proxy/secrets.yml` (vault).

---

### Task 1: `normalize_content_id` in `content_id_helper.py`

**Files:**
- Modify: `stremio_http_proxy/helper/content_id_helper.py`
- Test: `tests/test_content_id_helper.py` (create)

**Interfaces:**
- Produces: `normalize_content_id(content_id: str | None) -> str | None` — `None`/blank → `None`; toglie `series:`/`movie:`; `tt0149460:1:3` resta `tt0149460:1:3`; `tt0111161` resta `tt0111161`; id non canonico (`tt123:5`) torna senza prefisso com'è.

- [ ] **Step 1: Write the failing test** `tests/test_content_id_helper.py`:

```python
import pytest

from stremio_http_proxy.helper.content_id_helper import normalize_content_id


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("tt0149460:1:3", "tt0149460:1:3"),
        ("series:tt0149460:1:3", "tt0149460:1:3"),
        ("tt0111161", "tt0111161"),
        ("movie:tt0111161", "tt0111161"),
        ("  series:tt0149460:1:3  ", "tt0149460:1:3"),
        ("tt123:5", "tt123:5"),
        ("series:tt123:5", "tt123:5"),
        (None, None),
        ("", None),
        ("   ", None),
        ("series:", None),
    ],
)
def test_normalize_content_id(raw, expected):
    assert normalize_content_id(raw) == expected
```

- [ ] **Step 2: Run test to verify it fails**: `pytest tests/test_content_id_helper.py -q` → `ImportError: cannot import name 'normalize_content_id'`.

- [ ] **Step 3: Implement** in `stremio_http_proxy/helper/content_id_helper.py` (sotto `parse_content_id`, senza toccarlo):

```python
_CONTENT_ID_PREFIXES = ("series:", "movie:")


def normalize_content_id(content_id: str | None) -> str | None:
    """Canonical content id: episode ``tt0149460:1:3``, movie ``tt0111161``."""
    if not isinstance(content_id, str):
        return None
    value = content_id.strip()
    if not value:
        return None
    media_id, _, season, episode, _ = parse_content_id(value)
    if season is not None and episode is not None:
        return f"{media_id}:{season}:{episode}"
    for prefix in _CONTENT_ID_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value or None
```

- [ ] **Step 4: Run test to verify it passes**: `pytest tests/test_content_id_helper.py -q` → all pass.
- [ ] **Step 5: Commit** only the two files: `git add stremio_http_proxy/helper/content_id_helper.py tests/test_content_id_helper.py && git commit -m "Add normalize_content_id helper"` (with attribution footer).

---

### Task 2: `CacheManager` lookups on `cache_entries.content_id`

**Files:**
- Modify: `stremio_http_proxy/manager/cache_manager.py` (imports, `count_ready_for_content`, `count_active_or_ready_for_content`, `enqueue_download`, `_write_entry`, `_to_model`, `_update_record`, `get_ready_entry_by_content`, `get_ready_entries_by_content`; delete `get_entries_for_content`, `get_entries_for_content_prefix`, `summarize_entries_by_media`, `_resolve_content_id`, `is_foreign_key_violation`)
- Modify: `stremio_http_proxy/model/cache_entry.py`, `stremio_http_proxy/model/download_job.py`
- Test: `tests/test_cache_manager.py`, `tests/test_cache_service.py`

**Interfaces:**
- Consumes: `normalize_content_id` (Task 1).
- Produces: `CacheManager.get_ready_entry_by_content(infohash: str, content_id: str | None) -> CacheEntryModel | None`, `get_ready_entries_by_content(content_id: str | None) -> list[CacheEntryModel]`, `count_ready_for_content(content_id: str | None) -> int`, `count_active_or_ready_for_content(content_id: str | None) -> int`, `is_content_ready(infohash, content_id) -> bool` (invariati di firma salvo niente più `int`). `CacheEntry` e `DownloadJob` senza campo `media_item_id`. `enqueue_download(job)` scrive `content_id` normalizzato.

- [ ] **Step 1: Update tests first**

In `tests/test_cache_manager.py`:
- `test_count_and_candidate_attempted` (righe ~63–100): via gli import di `MediaRepository`/`MediaItemRepository` e l'upsert; `content_id = "tt12345:1:2"`; le entry si creano con `update={"status": ..., "content_id": content_id}` (nessun `media_item_id`); aggiungi in coda `assert manager.count_ready_for_content("series:tt12345:1:2") == 1` (normalizzazione in lettura).
- `test_get_ready_entries_by_content_series_and_movie` (~179–214): via repo; `entry1` con `"content_id": "tt0903747:1:1"`; asserzioni `get_ready_entries_by_content("tt0903747:1:1")` len 1, `("series:tt0903747:1:1")` len 1, `("tt0903747:1:2")` len 0.
- `test_get_ready_entries_excludes_missing_file_or_non_ready` (~216–255): via repo; entrambe le entry con `"content_id": "tt0111161"`.
- Elimina `test_get_entries_for_content_prefix` (~102), `test_write_entry_fallback_on_invalid_media_item_id` (~141), `test_write_entry_retries_only_on_foreign_key_violation` (~461), `test_summarize_entries_by_media` (~502).
- Aggiungi in coda al file:

```python
@pytest.mark.asyncio
async def test_enqueue_download_normalizes_content_id(tmp_path):
    from stremio_http_proxy.model.download_job import DownloadJob

    manager = build_manager(tmp_path)
    key = "5555555555555555555555555555555555555555:0"
    now = 1.0
    job = DownloadJob(
        job_id="j1",
        cache_key=key,
        link="magnet:?xt=urn:btih:5555555555555555555555555555555555555555",
        content_type="series",
        content_id="series:tt12345:1:2",
        enqueued_at=now,
        available_at=now,
    )
    assert await manager.enqueue_download(job) is True
    entry = manager.get_entry(key)
    assert entry.content_id == "tt12345:1:2"
    assert manager.count_active_or_ready_for_content("tt12345:1:2") == 1
```

In `tests/test_cache_service.py::test_cache_service_returns_cached_route_by_content_id_fallback` (~58–88): via import/uso di `MediaRepository`/`MediaItemRepository`; sostituisci `ready_entry.model_copy(update={"media_item_id": item.id})` con `ready_entry.model_copy(update={"content_id": "tt3749900:1:2"})`.

`tests/test_cache_manager.py` righe 208–255 e `test_cache_service.py` citano altri test con `media_item_id` solo in questi punti (verifica con `grep -n media_item_id tests/test_cache_manager.py tests/test_cache_service.py`).

Run: `pytest tests/test_cache_manager.py tests/test_cache_service.py -q` → i test riscritti falliscono (lookup ancora su `media_item_id`/join) e l'import di `MediaRepository` fallisce ancora solo dove non rimosso.

- [ ] **Step 2: Implement `CacheManager`**

Imports in `stremio_http_proxy/manager/cache_manager.py`:
- via `from sqlalchemy.exc import IntegrityError`, `from stremio_http_proxy.entity.media import Media`, `from stremio_http_proxy.entity.media_item import MediaItem`, `parse_content_id`;
- aggiungi `from stremio_http_proxy.helper.content_id_helper import normalize_content_id`.
- Cancella `def is_foreign_key_violation(...)` (righe 33–38).
- Se dopo le cancellazioni `ACTIVE_CACHE_STATUSES` o `DOWNLOADS_IN_PROGRESS_STATUSES` restano senza uso, rimuovi le costanti orfane (lo conferma `vulture` al passo 4; `DOWNLOADS_IN_PROGRESS_STATUSES` serve ancora a `mark_*`).

Sostituisci `count_ready_for_content` (da `def count_ready_for_content` a `def is_candidate_attempted` esclusi `count_active_or_ready_for_content`):
```python
    def count_ready_for_content(self, content_id: str | None) -> int:
        normalized = normalize_content_id(content_id)
        if normalized is None:
            return 0
        with self.db_manager.session() as session:
            query = select(func.count()).select_from(CacheEntryRecord).where(
                CacheEntryRecord.content_id == normalized,
                CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
            )
            return int(session.scalar(query) or 0)

    def count_active_or_ready_for_content(self, content_id: str | None) -> int:
        normalized = normalize_content_id(content_id)
        if normalized is None:
            return 0
        active_statuses = [
            CacheEntryStatusEnum.READY.value,
            CacheEntryStatusEnum.DOWNLOADING.value,
            CacheEntryStatusEnum.QUEUED.value,
            CacheEntryStatusEnum.OPTIMIZING.value,
        ]
        with self.db_manager.session() as session:
            query = select(func.count()).select_from(CacheEntryRecord).where(
                CacheEntryRecord.content_id == normalized,
                CacheEntryRecord.status.in_(active_statuses),
            )
            return int(session.scalar(query) or 0)
```
Elimina `get_entries_for_content` e `get_entries_for_content_prefix` (righe ~320–361).
In `enqueue_download` (dentro `entry.model_copy(update={...})`): `"content_id": job.content_id,` → `"content_id": normalize_content_id(job.content_id),` e rimuovi la riga `"media_item_id": job.media_item_id,`.
Sostituisci `_write_entry` (righe ~889–908):
```python
    def _write_entry(self, cache_key: str, entry: CacheEntryModel) -> None:
        infohash, index = self.parse_cache_key(cache_key)
        self._save_entry(cache_key, infohash, index, entry)
```
Elimina `summarize_entries_by_media` e `_resolve_content_id` (righe ~1024–1064).
In `_to_model`: `content_id = self._resolve_content_id(record.media_item_id) or getattr(record, "content_id", None)` → `content_id = record.content_id`; rimuovi `media_item_id=record.media_item_id,`.
In `_update_record`: `if hasattr(entry, "content_id"):\n            record.content_id = entry.content_id` → `record.content_id = entry.content_id`; rimuovi `record.media_item_id = entry.media_item_id`.
Sostituisci `get_ready_entry_by_content`, `is_content_ready`, `get_ready_entries_by_content` con:
```python
    def get_ready_entry_by_content(self, infohash: str, content_id: str | None) -> CacheEntryModel | None:
        normalized_content = normalize_content_id(content_id)
        normalized_infohash = normalize_infohash(infohash)
        if normalized_content is None or not normalized_infohash:
            return None
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord).where(
                    CacheEntryRecord.infohash == normalized_infohash,
                    CacheEntryRecord.content_id == normalized_content,
                    CacheEntryRecord.status == CacheEntryStatusEnum.READY,
                )
            ).all()
        for r in records:
            if Path(r.file_path).exists():
                return self._to_model(r)
        return None

    def is_content_ready(self, infohash: str, content_id: str | None) -> bool:
        return self.get_ready_entry_by_content(infohash, content_id) is not None

    def get_ready_entries_by_content(self, content_id: str | None) -> list[CacheEntryModel]:
        normalized = normalize_content_id(content_id)
        if normalized is None:
            return []
        with self.db_manager.session() as session:
            records = session.scalars(
                select(CacheEntryRecord)
                .where(
                    CacheEntryRecord.content_id == normalized,
                    CacheEntryRecord.status == CacheEntryStatusEnum.READY.value,
                )
                .order_by(
                    CacheEntryRecord.last_accessed_at.desc(),
                    CacheEntryRecord.completed_at.desc(),
                    CacheEntryRecord.created_at.desc(),
                )
            ).all()
        return [self._to_model(r) for r in records if Path(r.file_path).exists()]
```
(In `_to_model` la colonna DB `media_item_id` resta nel modello SQLAlchemy `entity/cache_entry.py`, non più letta/scritta dal manager: il drop è Tappa 4.)

- [ ] **Step 3: Models**

`stremio_http_proxy/model/cache_entry.py`: rimuovi `media_item_id: int | None = None` e la riga duplicata `content_id: str | None = None` (ne resta una sola, dopo `content_type`).
`stremio_http_proxy/model/download_job.py`: rimuovi `media_item_id: int | None = None`.

Nota: la colonna `content_id` ha `String(64)`; il canonico `tt0149460:1:3` ci sta ampiamente.

- [ ] **Step 4: Verify**: `pytest tests/test_cache_manager.py tests/test_cache_service.py tests/test_next_episode_prefetch_service.py tests/test_stream_rewrite_service.py -q` → all pass. `ruff check stremio_http_proxy/manager/cache_manager.py stremio_http_proxy/model` pulito.
- [ ] **Step 5: Commit** `stremio_http_proxy/helper/content_id_helper.py` non serve più qui; solo i file di questa task: `git add stremio_http_proxy/manager/cache_manager.py stremio_http_proxy/model/cache_entry.py stremio_http_proxy/model/download_job.py tests/test_cache_manager.py tests/test_cache_service.py && git commit -m "Look up cached content by cache_entries.content_id"`.

---

### Task 3: `DownloadQueueService` e `PlaybackController` senza metadata/history

**Files:**
- Modify: `stremio_http_proxy/service/download_queue_service.py`, `stremio_http_proxy/controller/playback_controller.py`
- Test: `tests/test_playback_controller.py` (deve restare verde senza modifiche di build_controller)

**Interfaces:**
- `DownloadQueueService.__init__(cache_manager, max_attempts, cache_enabled=True, job_queue=None)`; `enqueue_download(...)` passa `content_id=normalize_content_id(content_id)` al `DownloadJob`.
- `PlaybackController.__init__(torrserver_client, file_resolver_service, cache_service, download_queue_service, next_episode_prefetch_service, logger_factory)`; `_record_playback(...)` sostituito da `_log_playback(link, index, content_id)`.

- [ ] **Step 1: DownloadQueueService**

In `stremio_http_proxy/service/download_queue_service.py`:
- import: via `from stremio_http_proxy.service.media_metadata_service import MediaMetadataService`; aggiungi `from stremio_http_proxy.helper.content_id_helper import normalize_content_id`.
- `__init__`: rimuovi parametro `media_metadata_service` e `self.media_metadata_service`:
```python
    @inject
    def __init__(
        self,
        cache_manager: CacheManager,
        max_attempts: int,
        cache_enabled: bool = True,
        job_queue: JobQueueManager | None = None,
    ):
        self.cache_manager = cache_manager
        self.max_attempts = max_attempts
        self.cache_enabled = cache_enabled
        self.job_queue = job_queue
```
- in `enqueue_download`: cancella il blocco `media_item_id = None ... except Exception: media_item_id = None`; nel `DownloadJob(...)` `content_id=normalize_content_id(content_id),` e via `media_item_id=media_item_id,`.

- [ ] **Step 2: PlaybackController**

In `stremio_http_proxy/controller/playback_controller.py`:
- rimuovi import `extract_infohash` (usato solo da `_record_playback`), `PlaybackHistoryRepository`, `MediaMetadataService`; `asyncio` resta.
- `__init__`: rimuovi `playback_history_repository` e `media_metadata_service` (parametri e attributi).
- Sostituisci le due chiamate `self._record_playback(link, title, poster, category, index, content_type, content_id)` (ramo fast-route, riga ~65) e `self._record_playback(link, title, poster, category, effective_index, content_type, content_id)` (riga ~81) con:
  - fast-route: `self._log_playback(link, index, content_id)`
  - secondo: `self._log_playback(link, effective_index, content_id)`
- Sostituisci l'intero metodo `_record_playback` con:
```python
    def _log_playback(
        self,
        link: str,
        index: int | None,
        content_id: str | None,
    ) -> None:
        self.logger.info("Playback link=%s content_id=%s index=%s", link, content_id, index)
```
(`title`, `poster`, `category`, `content_type` restano parametri di `play` usati da TorrServer/download/prefetch.)

- [ ] **Step 3: Verify**: `pytest tests/test_playback_controller.py -q` → all pass (`build_controller` passa già 6 argomenti posizionali). `ruff check stremio_http_proxy/service/download_queue_service.py stremio_http_proxy/controller/playback_controller.py` pulito (nota: `default_container.py` passa ancora `media_metadata_service=...` a `DownloadQueueService`: verrà sistemato in Task 5; non lanciare ancora l'intera suite).
- [ ] **Step 4: Commit** `stremio_http_proxy/service/download_queue_service.py stremio_http_proxy/controller/playback_controller.py` — `git commit -m "Drop media metadata and playback history from queue and play"`.

---

### Task 4: Migrazione di backfill `011_backfill_content_id`

**Files:**
- Create: `alembic/versions/011_backfill_content_id.py`
- Modify: `stremio_http_proxy/entity/cache_entry.py` (indice su `content_id`)
- Test: `tests/test_backfill_content_id_migration.py` (create)

**Interfaces:**
- `revision = "011_backfill_content_id"`, `down_revision = "010_widen_timestamps_double"`.
- **Auto-contenuta**: niente import da `stremio_http_proxy.*` (la 011 deve girare anche se l'helper cambia/sparisce); la normalizzazione (10 righe) è inlinata nella migrazione con un commento che rimanda a `helper/content_id_helper.normalize_content_id`, e lo stesso vale per il test (nessun import dall'applicazione per costruire i dati attesi).
- Legge `cache_entries LEFT JOIN media_items ON media_items.id = cache_entries.media_item_id LEFT JOIN media ON media.id = media_items.media_id`; per ogni riga: normalizza `content_id` (toglie `series:`/`movie:`, trim); se vuoto e `imdb_id` presente → `f"{imdb_id}:{season}:{episode}"` se `season` e `episode` non NULL, altrimenti `imdb_id`; aggiorna solo se diverso. Idempotente, portabile SQLite/MariaDB (usare `op.get_bind()` + `sa.text` con parametri, niente `CONCAT`/`||`).
- **Indice**: la colonna `content_id` (aggiunta in 009) non ha indice e i lookup caldi (`count_ready_for_content`, `count_active_or_ready_for_content`, `get_ready_entries_by_content`, `get_ready_entry_by_content`) filtrano su `content_id` (+ `status`): la stessa 011 crea `ix_cache_entries_content_id` su `(content_id, status)` (dopo il backfill), e lo stesso `Index` va aggiunto a `CacheEntry.__table_args__` in `entity/cache_entry.py` per parità con `create_all`. Downgrade: `drop_index`.
- **Lock/timeout**: il loop è un `UPDATE` per riga con `cache_key` (PK) nella stessa transazione Alembic. Per una tabella `cache_entries` di casa (ordine di grandezza: decine/centinaia/migliaia di righe) la transazione resta sotto il secondo; nessuna chunking. Se in prod il conteggio supera ~50k righe, fermarsi e riportarlo (in quel caso conviene un `UPDATE ... CASE` per blocchi).

- [ ] **Step 1: Write the failing test** `tests/test_backfill_content_id_migration.py`:

```python
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def test_backfill_populates_and_normalizes_content_id(tmp_path):
    db_path = tmp_path / "backfill.sqlite"
    cfg = _alembic_config(db_path)
    command.upgrade(cfg, "010_widen_timestamps_double")

    engine = sa.create_engine(f"sqlite:///{db_path}")
    now = 1.0
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO media (id, imdb_id, type, title, created_at, last_accessed_at) VALUES "
            "(1, 'tt0903747', 'series', 'BB', :now, :now), "
            "(2, 'tt0111161', 'movie', 'Shawshank', :now, :now), "
            "(3, NULL, 'movie', 'NoImdb', :now, :now)"
        ), {"now": now})
        conn.execute(sa.text(
            "INSERT INTO media_items (id, media_id, season, episode, created_at, last_accessed_at) VALUES "
            "(10, 1, 1, 1, :now, :now), (11, 2, NULL, NULL, :now, :now), (12, 3, NULL, NULL, :now, :now)"
        ), {"now": now})
        conn.execute(sa.text(
            "INSERT INTO cache_entries (cache_key, infohash, cache_index, status, file_path, tmp_path, "
            "size_bytes, downloaded_bytes, attempt, created_at, last_accessed_at, qb_raised_priority, "
            "media_item_id, content_id) VALUES "
            "('k1', 'a', 0, 'ready', '/f1', '/t1', 0, 0, 0, :now, :now, 0, 10, NULL), "
            "('k2', 'b', 0, 'ready', '/f2', '/t2', 0, 0, 0, :now, :now, 0, 11, NULL), "
            "('k3', 'c', 0, 'ready', '/f3', '/t3', 0, 0, 0, :now, :now, 0, NULL, 'series:tt0149460:1:3'), "
            "('k4', 'd', 0, 'ready', '/f4', '/t4', 0, 0, 0, :now, :now, 0, NULL, 'movie:tt0133093'), "
            "('k5', 'e', 0, 'ready', '/f5', '/t5', 0, 0, 0, :now, :now, 0, 12, NULL), "
            "('k6', 'f', 0, 'ready', '/f6', '/t6', 0, 0, 0, :now, :now, 0, NULL, NULL)"
        ), {"now": now})

    command.upgrade(cfg, "head")

    with engine.connect() as conn:
        rows = dict(conn.execute(sa.text("SELECT cache_key, content_id FROM cache_entries")).fetchall())
    assert rows == {
        "k1": "tt0903747:1:1",
        "k2": "tt0111161",
        "k3": "tt0149460:1:3",
        "k4": "tt0133093",
        "k5": None,
        "k6": None,
    }
```

Se le colonne obbligatorie di `media`/`media_items`/`cache_entries` differiscono dagli INSERT (migrazioni 001–010), adegua l'INSERT alle colonne `nullable=False` senza default della 003/001/002 (le righe di riferimento sono `entity/media.py`, `entity/media_item.py`, `alembic/versions/003_create_cache_entries_table.py`); l'asserzione resta la stessa.

Run: `pytest tests/test_backfill_content_id_migration.py -q` → FAIL (`Can't locate revision identified by 'head'` oltre 010 / valori NULL).

- [ ] **Step 2: Implement** `alembic/versions/011_backfill_content_id.py` (auto-contenuta, niente import da `stremio_http_proxy`):

```python
"""Backfill cache_entries.content_id from media_items/media and strip prefixes

Revision ID: 011_backfill_content_id
Revises: 010_widen_timestamps_double
Create Date: 2027-01-01 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011_backfill_content_id"
down_revision: Union[str, None] = "010_widen_timestamps_double"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PREFIXES = ("series:", "movie:")


def _canonical(value: str | None) -> str | None:
    """Inline copy of helper/content_id_helper.normalize_content_id.

    Migrations must stay self-contained: do not import app code here.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    for prefix in _PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return value or None


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT ce.cache_key, ce.content_id, m.imdb_id, mi.season, mi.episode "
            "FROM cache_entries ce "
            "LEFT JOIN media_items mi ON mi.id = ce.media_item_id "
            "LEFT JOIN media m ON m.id = mi.media_id"
        )
    ).fetchall()
    for cache_key, content_id, imdb_id, season, episode in rows:
        canonical = _canonical(content_id)
        if canonical is None and imdb_id:
            canonical = f"{imdb_id}:{season}:{episode}" if season is not None and episode is not None else imdb_id
        if canonical is not None and canonical != content_id:
            conn.execute(
                sa.text("UPDATE cache_entries SET content_id = :cid WHERE cache_key = :key"),
                {"cid": canonical, "key": cache_key},
            )
    op.create_index("ix_cache_entries_content_id", "cache_entries", ["content_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_cache_entries_content_id", table_name="cache_entries")
```
Nota: `_canonical` inline copre i formati presenti in DB (prefisso o canonico); tutti i `content_id` scritti dall'app vengono già da `normalize_content_id` (Task 1). In `stremio_http_proxy/entity/cache_entry.py` aggiungi in `__table_args__`:
```python
        Index("ix_cache_entries_content_id", "content_id", "status"),
```
(parità con `create_all`; i nomi degli indici sono già nel formato `ix_cache_entries_*`). La migrazione gira sia via `DbManager` (SQLite) sia in produzione su MariaDB; su DB creato da zero le tabelle esistono già dalle migrazioni 001–004.

- [ ] **Step 3: Verify**: `pytest tests/test_backfill_content_id_migration.py tests/test_cache_manager.py -q` → all pass; nel test aggiungi `assert "ix_cache_entries_content_id" in indices` leggendo `sa.inspect(engine).get_indexes("cache_entries")` (nomi degli indici) dopo `upgrade` a head. Una seconda `command.upgrade(cfg, "head")` è no-op via `alembic_version`; la logica del backfill è idempotente per costruzione.
- [ ] **Step 4: Commit** `alembic/versions/011_backfill_content_id.py stremio_http_proxy/entity/cache_entry.py tests/test_backfill_content_id_migration.py` — `git commit -m "Backfill cache_entries.content_id and index it"`.

---

### Task 5: Rimozione UI, wiring e whitelist

**Files:** vedi "File structure". Questa task è un unico deliverable: dopo si lancia l'intera suite.

- [ ] **Step 1: Delete modules and assets** (un solo comando esplicito, niente `git add -A`):

```bash
rm stremio_http_proxy/controller/{dashboard_controller,browser_controller,hub_controller}.py \
   stremio_http_proxy/manager/{jinja_manager,media_asset_manager}.py \
   stremio_http_proxy/service/{dashboard_service,content_browser_service,hub_service,media_metadata_service,basic_auth_service}.py \
   stremio_http_proxy/repository/{media_repository,media_item_repository,playback_history_repository}.py \
   stremio_http_proxy/client/tmdb_client.py \
   stremio_http_proxy/entity/{media,media_item,playback_history}.py \
   stremio_http_proxy/task/{enrich_media_metadata_task,fetch_media_task}.py \
   stremio_http_proxy/model/download_status.py \
   tests/{test_browser_controller,test_dashboard_controller,test_dashboard_service,test_hub_controller,test_hub_service,test_jinja_manager,test_media_asset_manager,test_media_repository,test_basic_auth_service}.py
rm -r templates static
```

- [ ] **Step 2: `api.py`** — riscrivi così (via `import os`, `StaticFiles`, i tre controller UI, mount `/static`, `/media`, `os.makedirs`):

```python
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from stremio_http_proxy.container.default_container import DefaultContainer
from stremio_http_proxy.controller.addon_controller import AddonController
from stremio_http_proxy.controller.cache_controller import CacheController
from stremio_http_proxy.controller.health_controller import HealthController
from stremio_http_proxy.controller.playback_controller import PlaybackController


default_container = DefaultContainer.getInstance()
app = FastAPI(
    title=default_container.app_name,
    description="Stremio addon proxy backed by TorrServer",
    version="0.1.0",
)

app.include_router(default_container.get(AddonController).router)
app.include_router(default_container.get(CacheController).router)
app.include_router(default_container.get(PlaybackController).router)
app.include_router(default_container.get(HealthController).router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
if __name__ == "__main__":
    uvicorn.run(
        "stremio_http_proxy.api:app",
        host=default_container.api_host,
        port=default_container.api_port,
        reload=False,
    )
```

- [ ] **Step 3: Controllers**

`controller/health_controller.py`: rimuovi `from fastapi.responses import FileResponse`, la rotta `/favicon.ico`, il metodo `favicon`, `include_in_schema`; resta solo `/health`.

`controller/cache_controller.py`: constructor `def __init__(self, cache_service: CacheService, cache_token_service: CacheTokenService)`; import solo `re`, `APIRouter`, `HTTPException`, `Query`, `FileResponse`, `inject`, `detect_media_type`, `CacheService`, `CacheTokenService`. In `_register_routes` solo:
```python
    def _register_routes(self) -> None:
        self.router.add_api_route("/cache/{infohash}/{index}", self.serve, methods=["GET", "HEAD"])
```
via `Depends`, `security`, `require_auth`, `/downloads` e il metodo `downloads`.

- [ ] **Step 4: Task contract**

`stremio_http_proxy/task_names.py`: via `FETCH_MEDIA_TASK`, `ENRICH_MEDIA_METADATA_TASK` e le loro voci in `TASK_QUEUE`.
`stremio_http_proxy/manager/job_queue_manager.py`: via gli import `ENRICH_MEDIA_METADATA_TASK`, `FETCH_MEDIA_TASK` e i metodi `enqueue_fetch_media`, `enqueue_enrich_media_metadata` (`inspect_tasks` resta per la Tappa 2).
`stremio_http_proxy/manager/db_manager.py` e `alembic/env.py`: rimuovi gli import `# noqa: F401` di `Media`, `MediaItem`, `PlaybackHistory` (resta `CacheEntry`).

- [ ] **Step 5: `default_container.py`**

- Import via: `TMDBClient`, `JinjaManager`, `MediaAssetManager`, `entity.playback_history`, `MediaRepository`, `MediaItemRepository`, `PlaybackHistoryRepository`, `HubService`, `MediaMetadataService`, `EnrichMediaMetadataTask`, `FetchMediaTask`, `BasicAuthService`, `DashboardService`, `ContentBrowserService` (e `HubController` se importato altrove lì).
- `_init_variables`: rimuovi `dashboard_basic_auth_user`, `dashboard_basic_auth_password`, `media_dir`, `template_dir`, `tmdb_api_key` (env `DASHBOARD_BASIC_AUTH_USER/PASSWORD`, `MEDIA_DIR`, `TEMPLATE_DIR`, `TMDB_API_KEY`). `app_name` resta.
- `CELERY_TASK_MODULES`: via `task.fetch_media_task`, `task.enrich_media_metadata_task` (restano download_media, optimize_media, fetch_next_episode, cleanup_cache, qbittorrent_sync).
- `_init_bindings`: costruzione e variabili di `basic_auth_service`, `tmdb_client`, `media_repository`, `media_item_repository`, `media_metadata_service`, `media_asset_manager`, `content_browser_service`, `enrich_media_metadata_task`, `fetch_media_task`, `jinja_manager`, `dashboard_service`, `playback_history_repository`, `hub_service`, `hub_controller`; `task_registry.register(fetch_media_task|enrich_media_metadata_task)`.
- `download_queue_service = DownloadQueueService(cache_manager, self.download_max_attempts, self.cache_enabled, job_queue=self.job_queue_manager)`.
- `playback_controller = PlaybackController(torrserver_client, file_resolver_service, cache_service, download_queue_service, next_episode_prefetch_service, logger_factory)`.
- `BINDINGS`: rimuovi `(BasicAuthService, ...)`, `(DashboardService, ...)`, `(PlaybackHistoryRepository, ...)`, `(MediaRepository, ...)`, `(MediaItemRepository, ...)`, `(MediaMetadataService, ...)`, `(HubService, ...)`, `(HubController, ...)`, `(MediaAssetManager, ...)`, `(TMDBClient, ...)`, `(ContentBrowserService, ...)`, `(FetchMediaTask, ...)`, `(EnrichMediaMetadataTask, ...)`, `(JinjaManager, ...)`. Verifica che `HubController` non sia importato altrove nel file; se sì rimuovi l'import.

- [ ] **Step 6: `Dockerfile`, `pyproject.toml`**

`Dockerfile`: rimuovi `COPY templates ./templates` e `COPY static ./static`.
`pyproject.toml`: via `"jinja2>=3.1.4",` dalle dependencies; in `[tool.ruff.lint.per-file-ignores]` rimuovi le righe per i file eliminati (`browser_controller.py`, `hub_service.py`, `media_metadata_service.py`, `test_browser_controller.py`, `test_dashboard_controller.py`, `test_hub_service.py`) e `"stremio_http_proxy/api.py" = ["E402"]` (non più necessario). Le altre restano finché `ruff check .` non segnala voci inutili (in quel caso rimuovi solo quelle).

- [ ] **Step 7: Adapt tests and whitelists**

- `tests/test_cache_controller.py`: elimina classi `FakeDashboardService`, `FakeBasicAuthService` e gli argomenti `dashboard_service=...`, `basic_auth_service=...` in tutte le costruzioni di `CacheController` (4 siti). Nel `TestClient`, aggiungi asserzione `assert client.get("/downloads").status_code == 404`.
- `tests/test_default_container.py`: elimina `test_default_container_injects_media_metadata_service_into_download_queue_service`; aggiungi:
```python
def test_default_container_download_queue_has_no_media_metadata_service(monkeypatch):
    from stremio_http_proxy.service.download_queue_service import DownloadQueueService

    DefaultContainer.instance = None
    monkeypatch.setattr("stremio_http_proxy.container.default_container.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("APP_SECRET", "test-secret")
    container = DefaultContainer()
    dqs = container.get(DownloadQueueService)
    assert not hasattr(dqs, "media_metadata_service")
```
- `tests/test_celery_worker_and_beat.py`: via gli import `ENRICH_MEDIA_METADATA_TASK`, `FETCH_MEDIA_TASK`; in `test_celery_app_configuration` via `assert routes[FETCH_MEDIA_TASK]["queue"] == "default"`; in `test_manager_sends_by_name_on_contract_queue_without_retry` via `job_id = manager.enqueue_fetch_media(...)` e `manager.enqueue_enrich_media_metadata(...)`, via `assert job_id == "job-42"`, via le due tuple attese corrispondenti, e `fetch_next = app.sent[2][1]` → `app.sent[1][1]`.
- `tests/fakes/job_queue.py`: via `enqueue_fetch_media` e `enqueue_enrich_media_metadata`.
- `tests/test_tasks.py`: via import `FetchMediaTask` e `test_fetch_media_task_delegates` (resta `test_fetch_next_episode_task_skips_non_series`; se il file contiene altro, verificalo e adatta solo i riferimenti a `FetchMediaTask`).
- `tests/architecture/test_architecture.py` `ALLOWED_ENTRY_POINT_IMPORTS`: rimuovi le voci `browser_controller` (3: jinja_manager, media_item_repository, media_repository), `dashboard_controller` (1: jinja_manager), `playback_controller`→`playback_history_repository`. Restano tutte le altre.
- `scripts/check_boundaries.py` `ALLOWED_BELOW`: rimuovi `"http-outside-client:stremio_http_proxy/manager/media_asset_manager.py": [],`.
- `vulture_whitelist.py`: controllare con `vulture stremio_http_proxy vulture_whitelist.py --min-confidence 80` dopo le cancellazioni; le voci attuali (`ctx`, `param` in `worker_command.py`, `Awaitable`/`Callable` in `torrent_download_service.py`) non dipendono dai moduli eliminati, ma se vulture segnala ora come inutile una voce della whitelist, rimuoverla (solo accorciare).

- [ ] **Step 8: Verify**: `pytest -q` → tutta verde; `ruff check .` → pulito; `python3 scripts/check_boundaries.py` → pulito; `pytest tests/architecture -q` → verde (nessuna voce stale).
- [ ] **Step 9: Commit** elencando i file esplicitamente (`git add` dei path modificati/eliminati con `git rm` per i cancellati): `git commit -m "Remove dashboard, browser hub and TMDB stack"`.

---

### Task 6: Docs, env example e baseline

**Files:** `.env.example`, `README.md`, `baseline.md`, `docs/slim-superpowers/plans/2027-01-01-rimozione-ui-api-ridotta.md` (copia di questo piano).

- [ ] **Step 1:** `.env.example`: rimuovi `DASHBOARD_BASIC_AUTH_USER=`, `DASHBOARD_BASIC_AUTH_PASSWORD=` (righe 9–10) e il blocco `# TMDB ...` + `TMDB_API_KEY=` (righe ~59–60). Controlla con `grep -n "DASHBOARD\|TMDB\|MEDIA_DIR\|TEMPLATE_DIR" .env.example` → nessun risultato.
- [ ] **Step 2:** `README.md`: rimuovi la sezione "Web Dashboard (Media Hub)" e la sua voce in indice (riga 11); aggiorna intro/diagramma (righe 3, 50, 75: via "Web Dashboard", "TMDB API", "autenticazione, la dashboard web"); via le righe tabella env `DASHBOARD_BASIC_AUTH_USER`, `DASHBOARD_BASIC_AUTH_PASSWORD`, `TMDB_API_KEY` (righe 127–129); aggiorna le righe 210 ("API key TMDB") e 229 (apertura dashboard). Documenta la superficie HTTP rimasta (rotte Stremio, `/play`, `/health`, `/cache/...`).
- [ ] **Step 3:** `baseline.md`: dopo `make check` (Task 7 Step 1) aggiorna Sola la tabella "Measurements" con i nuovi numeri reali (tests count, lint debt, file più grande, ecc.) e la sezione "Layering debt": forbidden layer imports resta 1; entry point scendono da 13 a 9 (rimuovi browser_controller, dashboard_controller, playback_controller→playback_history_repository); HTTP outside client scende da 3 file a 2 (via `media_asset_manager.py`); nessun'altra riga inventata — copia i conteggi da `pytest -q`, `ruff check .`, `vulture`, e `scripts/check_boundaries.py`. Non alzare soglie in `pyproject.toml`/`scripts/check_size.sh`: se un massimo (es. funzione più lunga in `default_container.py`) cala, abbassa la soglia corrispondente solo se `check_size.sh`/`pyproject.toml` la espone come numero esplicito (lizard CCN/length/params) e riportala in baseline.
- [ ] **Step 4:** copia questo piano in `docs/slim-superpowers/plans/2027-01-01-rimozione-ui-api-ridotta.md` (con la stessa intestazione).
- [ ] **Step 5: Commit** `.env.example README.md baseline.md docs/slim-superpowers/plans/2027-01-01-rimozione-ui-api-ridotta.md docs/slim-superpowers/specs/2027-01-01-rimozione-ui-api-ridotta-design.md docs/slim-superpowers/specs/2027-01-01-roadmap-semplificazione-design.md` — `git commit -m "Update docs and baseline after UI removal"`.

---

### Task 7: Ansible (`~/workspace/capimichi-home`)

**Files:** tutti in `~/workspace/capimichi-home`:
- `roles/stremio_http_proxy/templates/.env.j2`
- `roles/stremio_http_proxy/defaults/main.yml`
- `roles/stremio_http_proxy/tasks/main.yml`
- `inventory/group_vars/stremio_http_proxy/vars.yml`
- `inventory/group_vars/stremio_http_proxy/secrets.yml` (vault)

- [ ] **Step 1:** `.env.j2`: rimuovi le righe 19–20 (`DASHBOARD_BASIC_AUTH_USER=...`, `DASHBOARD_BASIC_AUTH_PASSWORD=...`) e le righe 51–52 (commento TMDB + `TMDB_API_KEY=...`). Controlla `grep -n "DASHBOARD\|TMDB" roles/stremio_http_proxy/templates/.env.j2` → vuoto.
- [ ] **Step 2:** `defaults/main.yml`: via `stremio_http_proxy_dashboard_basic_auth_user: "admin"` (riga 38) e `stremio_http_proxy_tmdb_api_key: ""` (riga 68).
- [ ] **Step 3:** `inventory/group_vars/stremio_http_proxy/vars.yml`: via `stremio_http_proxy_dashboard_basic_auth_user: "admin"` (riga 28).
- [ ] **Step 4:** `inventory/group_vars/stremio_http_proxy/secrets.yml` (vault): niente `sed` dentro `EDITOR` (fragile tra macOS/Linux). Procedura in chiaro: copia il file in `/tmp/secrets_edit.yml`, decripta la copia con `ansible-vault decrypt --output /tmp/secrets_plain.yml --vault-password-file ~/.vault_pass inventory/group_vars/stremio_http_proxy/secrets.yml`; apri `/tmp/secrets_plain.yml`, rimuovi **a mano** (Edit) le due righe intere `stremio_http_proxy_dashboard_basic_auth_password: ...` e `stremio_http_proxy_tmdb_api_key: ...`; mostra il diff (`diff` tra la copia originale decriptata e quella modificata) e verifica che tocchi solo quelle due righe; re-encrypta `ansible-vault encrypt --output inventory/group_vars/stremio_http_proxy/secrets.yml --vault-password-file ~/.vault_pass /tmp/secrets_plain.yml`; cancella i temporanei (`rm -P /tmp/secrets_edit.yml /tmp/secrets_plain.yml`). Verifica: `ansible-vault view --vault-password-file ~/.vault_pass inventory/group_vars/stremio_http_proxy/secrets.yml | grep -c "dashboard_basic_auth_password\|tmdb_api_key"` → 0, e `git diff --stat` su `secrets.yml` mostra solo quel file cambiato; `git diff -- inventory/group_vars/stremio_http_proxy/secrets.yml | grep '^[+-]' | grep -v '^[+-][+-]'` mostra solo la riga `$ANSIBLE_VAULT;1.1;AES256` (contenuto cifrato), quindi la verifica vera è il `grep -c` sul decriptato e il `diff` del passaggio precedente.
- [ ] **Step 5:** `roles/stremio_http_proxy/tasks/main.yml` riga 49: rimuovi la creazione `var/media` (`- { path: "{{ stremio_http_proxy_var_path }}/media", mode: "0777" }`) — la directory serviva solo al mount `/media` rimosso. Non toccare compose/volumi/rete.
- [ ] **Step 6:** grep finale: `grep -rn "dashboard_basic_auth\|DASHBOARD_BASIC\|tmdb_api_key\|TMDB_API" roles/stremio_http_proxy inventory/group_vars/stremio_http_proxy` → nessun risultato (il grep non decripta il vault; basta la verifica Step 4). Controllo sintassi: `ansible-playbook --syntax-check playbooks/services/stremio_http_proxy.yml --vault-password-file ~/.vault_pass`.
- [ ] **Step 7: Commit** solo i 5 file: `git add roles/stremio_http_proxy/templates/.env.j2 roles/stremio_http_proxy/defaults/main.yml roles/stremio_http_proxy/tasks/main.yml inventory/group_vars/stremio_http_proxy/vars.yml inventory/group_vars/stremio_http_proxy/secrets.yml && git commit -m "Drop dashboard auth, TMDB and media dir from stremio_http_proxy role"` (non toccare `SECURITY_PROBLEMS.md`). Non fare push: lo fa il deploy se serve (il playbook clona `master` da GitHub, quindi il push di entrambi i repo precede il deploy).

---

### Task 8: Gate finale, push e deploy di verifica

- [ ] **Step 1:** in `~/workspace/stremio-http-proxy`: `make check` → tutto verde (pre-commit: ruff, scan_secrets, check_boundaries; pre-push: architecture, pytest, check_size). Se `check_size.sh` fallisce per soglie lizard non più allineate, abbassa le soglie in `scripts/check_size.sh`/`pyproject.toml` e aggiorna `baseline.md` (Task 6 Step 3) in un commit separato.
- [ ] **Step 2:** grep di chiusura: `grep -rnE "jinja|template_dir|static/|TMDB|tmdb|MediaMetadata|PlaybackHistory|playback_history|media_item_id|DASHBOARD_BASIC|MEDIA_DIR|TEMPLATE_DIR|download_status|DownloadStatus|basic_auth|BasicAuth" stremio_http_proxy tests README.md .env.example` → devono restare solo: `entity/cache_entry.py` (colonna DB `media_item_id` fino alla Tappa 4), `alembic/versions/003`/`011` (storico/migrazione), e commenti legittimi. Valuta ogni match residuo prima di dichiarare chiuso.
- [ ] **Step 3:** push di `~/workspace/stremio-http-proxy` `master`. Per `capimichi-home`, il playbook clona da GitHub: prima di pushare controlla `git log origin/master..master --oneline` (c'è un commit preesistente ahead 1, oltre a quello di Task 7); ispezionalo, e se non è chiaro che vada pushato chiedi conferma all'utente prima del `git push origin master` (regola dei Global Constraints).
- [ ] **Step 4:** deploy (solo dopo gate verde). Da `~/workspace/capimichi-home`: `ansible-playbook playbooks/services/stremio_http_proxy.yml --vault-password-file ~/.vault_pass`. Il ruolo aggiorna il clone su `home` (`version: master`), rebuilda l'immagine, ricrea webapp/worker/beat; `DbManager.run_migrations()` applica `011_backfill_content_id` al boot. Se `ssh home` non risponde, fermarsi e riportare.
- [ ] **Step 5: Verify prod** (host `home`, 192.168.1.100; dominio pubblico da vars Ansible):
  - `curl -s https://<dominio>/health` → `{"status":"ok"}`.
  - `curl -s https://<dominio>/manifest.json` → payload addon.
  - `curl -s "https://<dominio>/stream/series/tt0149460:1:3.json"` → stream riscritti con `[Cache Locale]` per le entry pronte (se presente in cache).
  - `/play` di un episodio pronto → 307 verso `/cache/<infohash>/<index>?...`, GET successivo → 200 con file; `/play` di un episodio non in cache → 307 verso TorrServer e riga in coda.
  - `/`, `/dashboard`, `/api/hub/*`, `/api/browser/*`, `/static/*`, `/favicon.ico`, `/downloads` → 404.
  - Verifica backfill sul DB prod: entry `READY` hanno `content_id` valorizzato e canonico (query via `docker exec` sul db o `alembic current` → `011_backfill_content_id (head)`): `SELECT COUNT(*) FROM cache_entries WHERE status='ready' AND content_id IS NULL AND media_item_id IS NOT NULL;` → 0; `SELECT COUNT(*) FROM cache_entries WHERE content_id LIKE 'series:%' OR content_id LIKE 'movie:%';` → 0. Controlla che `.env` nel container non contenga più `DASHBOARD_BASIC_AUTH_*`/`TMDB_API_KEY` (`docker exec ... env | grep -E "DASHBOARD|TMDB"` → vuoto).
  - Log worker/api senza errori di import o migration.
- [ ] **Step 6:** riporta esiti (commit, gate, deploy, verifiche) all'utente.
