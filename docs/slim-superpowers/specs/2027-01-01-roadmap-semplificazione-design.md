# Design: Roadmap di semplificazione — stremio-http-proxy

**Data**: 2027-01-01
**Stato**: bozza (roadmap approvata, singole tappe da approfondire)
**Ambito**: `stremio-http-proxy` + `capimichi-home` (ruolo `stremio_http_proxy`, ruolo `metube`)

## Obiettivo

Sfoltire `stremio-http-proxy` in sei tappe indipendenti. Ogni tappa
parte da un brainstorming dedicato (una spec a sé), poi piano e deploy via
Ansible. Questa roadmap fissa ordine, confine e criteri di chiusura; non
contiene dettagli implementativi.

## Ordine

| # | Tappa | Dipende da | Repo |
|---|---|---|---|
| 1 | Rimozione UI e API ridotta | — | `stremio-http-proxy` (+ Ansible: env morte) |
| 2 | CLI di ispezione per l'LLM | — (dopo T1 per non toccare gli stessi file) | `stremio-http-proxy` |
| 3 | Ottimizzazione semplificata (un solo percorso) | — | `stremio-http-proxy` + `capimichi-home` |
| 4 | Pulizia DB | T1 | `stremio-http-proxy` |
| 5 | Downloader HLS → MeTube | — (dopo T1 per non toccare gli stessi file) | `stremio-http-proxy` + `capimichi-home` |
| 6 | Analisi e semplificazione Celery | T5 | `stremio-http-proxy` + `capimichi-home` |

Vincoli trasversali a ogni tappa:

- `AGENTS.md` (env solo in `default_container.py`, DI, niente dataclass,
  `StrEnum` per gli stati di dominio, layer e confini).
- `make check` verde e baseline/ratchet aggiornata verso il basso
  (`baseline.md`: le soglie si abbassano, mai si alzano).
- Una tappa = una spec in `docs/slim-superpowers/specs/` + un piano in
  `docs/slim-superpowers/plans/` + deploy Ansible da `capimichi-home`.
- Nessun taglio di stile fuori perimetro: il debito non toccato dalla tappa
  resta com'è.

---

## Tappa 1 — Rimozione UI e API ridotta

**Obiettivo**: l'interfaccia verso l'esterno del proxy diventa solo
Stremio + `/play` + `/health`; sparisce tutto il resto.

**Da rimuovere** (verificato sul codice il 2027-01-01):

- Controller: `dashboard_controller.py`, `browser_controller.py`,
  `hub_controller.py`; rotte `/`, `/dashboard/*`, `/api/browser/*`,
  `/api/hub/*`, `/downloads`, `/media`.
- Serving: `JinjaManager`, `static/`, `templates/`, mount `/static` e
  `/media`.
- Servizi: `DashboardService`, `ContentBrowserService`, `MediaAssetManager`,
  la parte UI di `HubService` (ispezione Celery `_inspect_celery_tasks`,
  listing libreria, cancellazione/retry dall'UI).
- Test relativi (controller, servizi, template) e relative voci di
  whitelist in `tests/architecture/test_architecture.py` e
  `scripts/check_boundaries.py` (le voci si restringono, mai si allargano).

**Da tenere**:

- Addon Stremio: `/manifest.json`, `/catalog/{type}/{id}.json`,
  `/meta/{type}/{id}.json`, `/stream/{type}/{id}.json`,
  `/subtitles/{type}/{id}.json`.
- `PlaybackController` (`/play`).
- `HealthController` (`/health`).
- Endpoint di serving `/cache/{infohash}/{index}` se e come usato dalla
  riproduzione (`/play`): da confermare nel brainstorming di tappa chi lo
  chiama; non è tra le API "pubbliche" decise (Stremio + `/play` + `/health`)
  e se risulta non usato viene rimosso con il resto.
- Logica di dominio condivisa con l'addon: `StreamRewriteService`,
  `NextEpisodePrefetchService`, `FileResolverService`,
  `TorrentDownloadService`, `CacheService` (nelle parti non UI).

**Punti aperti per il brainstorming di tappa**:

- Destino di `basic_auth_service` (resta per `/play`?).
- Destino delle tabelle `media`, `media_item`, `playback_history`: la
  rimozione dello schema è della Tappa 4. In coerenza con il minimo deciso,
  la Tappa 1 smette di scrivere storia di riproduzione e di usare
  `media_item_id`; se il brainstorming di tappa vuole tenerle attive, lo
  dichiara esplicitamente e la Tappa 4 non le rimuove.
- Env Ansible divenute inutili in `roles/stremio_http_proxy`.

**Criterio di chiusura**: Stremio riproduce un episodio e un film come
prima; `make check` verde; nessun riferimento residuo a Jinja/static/
template; test di architettura e boundary aggiornati.

---

## Tappa 2 — CLI di ispezione per l'LLM

**Obiettivo**: sostituire l'ispezione via dashboard con comandi da terminale
(`python -m stremio_http_proxy.cli ...`), pensati per essere usati
dall'LLM: output leggibile o `--json`.

**Forma proposta** (da definire nel brainstorming di tappa):

- Sottocomandi con `:` per raggruppare, stile `cache:show <key>`,
  `cache:list [--status ...]`, `qb:list`, `qb:show <hash>`, `optimize:show
  <key>`, `tasks:list`, `storage:du`, `entry:retry <key>`,
  `entry:delete <key>`.
- Flag comuni: `--json`, `--limit`, `--all`.
- Un piccolo insieme di comandi di azione (retry, delete, cancel) equivalente
  a ciò che faceva l'UI, con conferma esplicita dove distruttivo.
- Nessun HTTP: i comandi parlano direttamente con DB, qBittorrent, TorrServer,
  filesystem.

**Punti aperti**: elenco definitivo delle entità e dei comandi; se includere
comandi per i job Celery (che la Tappa 6 potrebbe rimuovere: in tal caso
quei comandi nascono già sul ciclo di riconciliazione, non su Celery);
exit code e formato JSON stabile.

**Criterio di chiusura**: ogni entità ispezionabile dall'UI di oggi ha un
comando corrispondente; test per i comandi principali; documentati in
`README.md` (sezione CLI).

---

## Tappa 3 — Ottimizzazione semplificata (un solo percorso)

**Obiettivo**: un solo comportamento di ottimizzazione, quello attuale di
default (`compatible`), senza modalità configurabili.

**Comportamento deciso**:

1. Ogni file scaricato passa dal remux MKV con indice (`cues`) all'inizio,
   come oggi in modalità `compatible` (stream copy, veloce): è il costo
   accettato anche per file già riproducibili.
2. Se il remux diretto fallisce (codec audio/sottotitoli non supportati da
   MKV): fallback audio AAC con video in copy.
3. Se anche il video non è supportato (es. AVI/DivX vecchi): transcodifica
   con GPU se disponibile sul server, altrimenti CPU (fallback automatico).

**Da rimuovere**: `OptimizeMediaTargetEnum` (`compatible`/
`web_ready_mp4`/`none`) e l'env `OPTIMIZE_MEDIA_TARGET`; il ramo
`_run_web_ready_optimization` e le sue dipendenze; le alias `from_str` non
più necessarie.

**Punti aperti**:

- `OPTIMIZE_MEDIA_ENABLED`, `OPTIMIZE_MEDIA_GPU_ENABLED`,
  `OPTIMIZE_MEDIA_VAAPI_DEVICE`, `OPTIMIZE_MEDIA_PRESET`: quali restano
  come manopole e quali spariscono.
- Rilevamento GPU: quando tentare VAAPI e con quale criterio fare fallback
  a CPU (oggi `_is_vaapi_available` guarda solo la presenza del device).

**Ansible**: `roles/stremio_http_proxy/templates/.env.j2` (via le variabili
ritirate) e `defaults/main.yml`.

**Criterio di chiusura**: un solo percorso di ottimizzazione testato (remux
→ fallback audio → fallback video con GPU/CPU); env ridotte; un MKV/MP4
viene rimuxato con indice all'inizio; un AVI vecchio viene transcodificato
(GPU se c'è, CPU altrimenti).

---

## Tappa 4 — Pulizia DB

**Obiettivo**: tenere nel DB solo ciò che serve al proxy; il resto si legge
da qBittorrent a runtime.

**Da fare**:

- Via le tabelle `media`, `media_item`, `playback_history` e la colonna
  `cache_entries.media_item_id` (dipendono dalla Tappa 1).
- Inventario colonna per colonna di `cache_entries`: riferimento usato nel
  codice (escludendo alembic/entity) vs 0 usi; ogni colonna non usata o
  derivabile da qBittorrent (progresso, velocità, relocation, `tmp_path`,
  campi di coda legacy) si propone per la rimozione e si decide nel
  brainstorming di tappa.
- Migrazione Alembic con `batch_alter_table` (MariaDB), con down_revision
  in testa alla catena.
- Aggiornamento di `CacheManager`, modelli Pydantic, repository, `to_file`.
- Criterio di "autorevole": ciò che qBittorrent già dice (stato, progresso,
  path, dimensione file, priorità) non si duplica nel DB; nel DB restano
  solo i dati di proprietà del proxy (chiave cache, infohash+indice,
  status del proxy, path nel cache, errori, timestamp, mapping qB
  indispensabile al sync, race_group).

**Punti aperti**: quali campi qB-specifici (`qb_rel_path`, `qb_owner`,
`qb_raised_priority`, `source_filename`, `source_video_size`) restano per
non rifare ogni volta `torrents/files`; se serve una tabella di storia
sostitutiva (oggi `playback_history`).

**Criterio di chiusura**: migrazione applicata in prod e test su SQLite;
`cache_entries` contiene solo colonne referenziate; nessun accesso a tabelle
rimosse; test e `make check` verdi.

---

## Tappa 5 — Downloader HLS → MeTube

**Obiettivo**: spostare il download dei flussi HLS fuori dal worker,
come già fatto per i torrent con qBittorrent: invio a MeTube (ruolo già
presente in `capimichi-home`), attesa del completamento e import nel cache
con lo stesso flusso di oggi.

**Da fare**: client per l'API MeTube (add + stato), mappatura del job su
entry di cache (status, file importato), integrazione nel ciclo di sync
attuale (o di quello che diventa dopo le Tappe 6), rimozione del ramo
`_download_hls` da `download_media_task`.

**Ansible**: rete condivisa tra `stremio_http_proxy` e `metube`, volumi
per il download e il hardlink/import nel cache, env del ruolo
`stremio_http_proxy`.

**Punti aperti**: path dei download di MeTube e hardlink verso il cache;
come si riconosce il file prodotto (nome/titolo, playlist residue);
comportamento con flussi HLS protetti da header custom; video con audio
separato.

**Criterio di chiusura**: un flusso HLS viene richiesto da `/play`, MeTube
lo scarica, il file entra nel cache e Stremio lo riproduce; nessun uso di
yt-dlp/ffmpeg nel worker per l'HLS.

---

## Tappa 6 — Analisi e semplificazione Celery

**Obiettivo**: decidere la forma finale dell'esecuzione in background e
attuarla. La catena da garantire: al play → prefetch dell'episodio
successivo; download finito → import nel cache → avvio ottimizzazione.

**Opzioni sul tavolo** (valuate nel documento di analisi):

- **A.** Loop asyncio nel lifespan della webapp (tick ogni ~15-30 s) +
  ffmpeg come subprocess con semaforo; nessun worker, nessun beat, nessun
  broker. È la raccomandata.
- **B.** Stesso loop in un processo container separato
  (`cli worker` senza Celery): isolamento del serving, un container in più.
- **C.** Cron esterno che chiama `cli tick`.
- **D.** Tenere Celery (oggi: worker + beat + broker Redis).

**Considerazioni già emerse**: i task pesanti sono ormai delegati a
qBittorrent/MeTube (e lo saranno del tutto dopo la Tappa 5); il sync qB è
un'osservazione periodica idempotente; lo stato è già nel DB con
transizioni condizionali (`try_mark_*`) e un lease di ottimizzazione
(`processing_expires_at`, `optimizing_lease_seconds`); `beat` manda 1
messaggio ogni 30 s e 1 ogni 30 min; `worker-4` e `beat` costano ~210 MiB;
il result backend non è usato; in prod `CELERY_TASK_TIME_LIMIT` non è
impostato.

**Deliverable**: documento pro/contro (`docs/slim-superpowers/specs/`)
con la decisione, poi piano di rimozione/migrazione: `JobQueueManager`,
`task/*`, `worker.py`, `beat.py`, `worker_command.py`, `beat_command.py`,
`config/celery_config.py`, `task_names.py`, dipendenze Celery/kombu, servizi
`worker`/`beat` in compose e Ansible, variabili `CELERY_*`.

**Criterio di chiusura**: la forma scelta funziona in prod; un riavvio del
processo nel mezzo di un'ottimizzazione la riprende o la marca fallita;
prefetch, sync qB, cleanup e ottimizzazione girano; container/worker/beat
rimossi (se A/B/C); `make check` verde.

---

## Fuori perimetro

- Cambi al downloader torrent/qBittorrent (di recente completato) e alla
  condivisione della selezione file.
- Sostituzione della logica di selezione file o dei servizi TorrServer.
- Rifattorizzazione del debito di stile non toccato dalle tappe (resta
  misurato nella baseline, deciso caso per caso).
