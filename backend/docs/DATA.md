# Data Pipeline

How the vector database gets built, and the contract the service depends on.
Everything here happens in the `ingestion/` package, driven by `python -m ingestion`.

> The app reads `./data/vector_db` and refuses to start without it. That
> directory, `data/temp/` (including the `history.json`, `ingest_in_progress.json`
> and `oai_sync_failure.json` written inside it) and `data/backups/` are
> git-ignored, so a fresh clone has no data until you run
> `python -m ingestion --all`.
>
> `data/` itself *is* tracked (an empty directory via `data/.gitkeep`); see
> [root AGENTS.md](../../AGENTS.md#conventions).

## Pipeline overview

Four stages, each writing one artifact under `data/temp/` (stage 4's output is
the Chroma collection itself):

```
OAI-PMH 2.0 (eprints2.undip.ac.id/cgi/oai2)
        │  stage 1: harvest
        ▼
data/temp/harvested.jsonl              55,780 records, raw Dublin Core
        │  stage 2: normalize
        ▼
data/temp/normalized.jsonl             55,780 records + derived fields
data/temp/normalize_manifest.json
        │  stage 3: filter
        ▼
data/temp/filtered.jsonl               one verdict per record
data/temp/refined.json                 48,124 kept records
        │  stage 4: index
        │  embed "{title_normalized}. {description_normalized}"
        ▼
data/vector_db/                        ChromaDB, collection "undip_eprints2"
```

Measured on a full live harvest on 2026-12-08: 55,780 records in, **48,124** kept,
7,656 dropped — `no_abstract` 7,289, `deleted` 273, `placeholder_abstract` 83,
`administrative` 11. The totals drift as records are deposited; the per-reason
breakdown is what has stayed constant. The seeded dump (`.opencode/raw/records.jsonl`)
holds 24 fewer records and yields 48,100 of 55,756 with the same breakdown. The
`superseded` and `missing_identity` reasons are zero on both because a fresh harvest
holds one version per identifier; both become reachable only after a `--sync` records
a second version of an identifier or an identity-less record.

## Stage 1 — Harvest

| Setting | Value |
|---|---|
| Endpoint | `https://eprints2.undip.ac.id/cgi/oai2` |
| Metadata format | `oai_dc` |
| Client | `sickle` |
| Target | 1,000 valid records (default; the shipped build used the full feed) |
| Observed | 55,780 records written to `harvested.jsonl` (full live harvest, 32m25s) |

Stage 1 writes **every** record as received — full Dublin Core, header fields,
set specs, live and deleted — to `data/temp/harvested.jsonl`, one JSON object
per line. It applies no filter and no mapping: no record is dropped for having
no abstract, and an administrative review sheet is still written. That decision
belongs to stage 3, where it is versioned and reported.

The blocking record filter that used to live here — deleted/broken records with
no metadata, a `description` over 50 characters, and the `penilaian sejawat` /
`peer_review` title and URL checks — is **gone from stage 1**. Its rules now run
in stage 3 as the `deleted`, `no_abstract` and `administrative` reasons, applied
to the converged text and reported one reason per record.

### Why most of the feed never reaches the corpus

Most raw OAI records carry no abstract at all. Measured on 2,900 captured raw
records, field presence across the raw records:

| Field | Present |
|---|---|
| `relation` / `type` / `identifier` | 98.8% |
| `format` / `language` / `title` / `creator` | 98.7% |
| `subject` | 95.8% |
| `publisher` | 91.7% |
| `date` | 23.5% |
| `description` | 7.0% |

The `no_abstract` rule removes about 82% of raw records on its own, while the
administrative title check (`penilaian sejawat` / `peer_review`) fires roughly
once per 3,000 records. The corpus is small because most feed records are not
papers with abstracts, not because the harvester fails.

One number is easy to misread: `records_skipped` in `data/temp/history.json` counts
only records the harvester could not parse (the `harvest skipped record`
warnings), **not** records the filter rejected. A run that keeps 5.7% of the
feed and reports `records_skipped=3` is not evidence that the filter is broken;
the two counts measure different things.

The sample behind these figures is a partial capture of 2,900 raw records, so
treat the percentages as representative of the feed's shape, not as exact
census values.

### Page cursor

The harvest cursor is the OAI response's own `<request resumptionToken>`
(`_page_cursor`), **not** `sickle`'s `stream.resumption_token`: that attribute
names the *next* page before the current page's records are yielded, and storing
it silently skipped a page's worth of records on every resume.

### Page fetch retry

A page fetch is the only step retried, and only for a transient network
failure: `ConnectionError`, `Timeout`/`ReadTimeout`, and an `HTTPError` with a
5xx status. The page is the unit of resume, so one stalled read must not discard
the records already committed — it is retried up to 3 attempts
(`HARVEST_PAGE_ATTEMPTS`) with a backoff that starts at 1 s and doubles, each
retry logged as `harvest_page_retry` with the page, attempt, exception type and
token. `sickle` 0.7.0 calls `requests.get` with no `try`/`except`, so these
exceptions reach the retry unwrapped; it also runs its own 5xx loop first, so a
5xx can cost up to its `max_retries` multiplied by 3 requests. An OAI
`<error>` — `NoRecordsMatch` (list exhausted) or `badResumptionToken` (cursor
invalid), or any other code — and a 4xx are answers from the endpoint rather
than stalls, so they are not retried; after the last attempt the run stops with
a message naming the page, the attempt count and the last error, so a stalled
run stops at a page rather than mid-record.

## Stage 2 — Normalize

`python -m ingestion --normalize` reads `data/temp/harvested.jsonl` and
writes `data/temp/normalized.jsonl` plus `data/temp/normalize_manifest.json`.
Nothing is dropped: every harvested record becomes one normalized line in file
order, so `record_count` in the manifest, the lines read and the lines written
are reconciled and a mismatch fails the run.

Each line carries **two texts and their display originals**. `title`,
`description` and `creators` are exactly what the source published — they are
what a citation shows and are never rewritten. `title_normalized` and
`description_normalized` are the converged copies the embedder and the word
counter read, and are never shown. There is no `creators_normalized`: creators
are metadata only and never embedded.

The converged copy is produced by a fixed-point loop (at most 5 iterations):
HTML entities are unescaped repeatedly (so `&amp;lt;` converges), availability
markers are stripped, the keyword block is removed, a byline prefix is stripped
from the title only, whitespace is collapsed, and orphan edge punctuation is
dropped. Loop until the text is unchanged or the cap is hit.

| Field | Meaning |
|---|---|
| `url` | first `http` URL in `dc:identifier`, then `dc:relation`; `""` when none |
| `date` | first `dc:date`; `""` when absent (`UNKNOWN_DATE` is applied in stage 3) |
| `abstract_state` | `present`, `placeholder` or `absent`, on the converged text |
| `abstract_word_count` | `len(text.split())` of the converged text |
| `japanese_detected` | always `false` for now; Japanese word counting is deferred |
| `normalization_log` | the steps that fired, iterations, convergence, `word_delta`, and the keyword-rule audit fields |
| `filter_version` | 16 hex characters over the ladder version, the placeholder set, the administrative predicates and `NORMALIZATION_VERSION` |

**The keyword rule ships disabled.** It would strip from `Kata kunci:` or
`Keywords:` to the next newline or the next `.` on the same line; the
hypothesis is unverified, so `KEYWORD_STRIP_ENABLED` is `False` and no record's
text is stripped. The run still reports how many records carry a keyword block
(`keyword_affected`) and the layout it would act on. Enabling it changes the
embedded text of a large share of the corpus and must bump `NORMALIZATION_VERSION`
so the next `--upsert` re-embeds those records.

`--limit N` caps the records processed for a smoke run. A limited run writes the
truncated `normalized.jsonl` but **no manifest**, so a partial file can never
masquerade as the whole corpus.

`FILTER_VERSION` is computed from code constants with no environment variable
feeding it, so two machines running the same code stamp the same value.

## Stage 3 — Filter

`python -m ingestion --filter` reads `data/temp/normalized.jsonl` and
writes `data/temp/filtered.jsonl` (one verdict per record) and
`data/temp/refined.json` (the kept records, as a JSON array). `--all` runs it
after normalize and before index; `--filter` alone runs just this stage.

**Version resolution runs first.** A first pass builds
`latest = {key: max(receipt_index)}` over every line, tombstones included,
where `key` is the `oai_identifier`, or `url:<url>` when the identifier is empty.
A record whose `receipt_index` is not the latest for its key is a superseded
version. Keying by URL matters: a bare `""` key would put every identifier-less
record in one bucket and wrongly supersede all but the last. A record with
**both** identifier and URL empty has no key, is absent from `latest`, and rule 1
is not evaluated for it; it falls through to `missing_identity`.

The ladder, first match wins, exactly one reason per record:

| # | Condition | Reason |
|---|---|---|
| 1 | `receipt_index != latest[key]` | `superseded` |
| 2 | `deleted` | `deleted` |
| 3 | identifier and URL both empty | `missing_identity` |
| 4 | title contains `penilaian sejawat`, or URL contains `peer_review` | `administrative` |
| 5 | `abstract_state == "absent"` | `no_abstract` |
| 6 | `abstract_state == "placeholder"` | `placeholder_abstract` |

Otherwise the record is **kept**. There is **no word-count floor** and **no
content-duplicate rule**. Measured on the 2026-12-05 enumeration, the duplicate
key `(identifier, url:<url>)` formed zero groups of two or more, and the embedder
does not use a word count, so neither rule could reject a record.

**Write order and crash safety.** Both files are built as `.tmp`, fsynced, then
`refined.json` is renamed **first** and `filtered.jsonl` second. A crash between
the renames leaves a valid `refined.json` and a stale `filtered.jsonl`;
`verify_outputs` refuses that pair (line counts, kept counts and
`filter_version` must agree) so the rerun is forced. The output is a pure
function of `normalized.jsonl` and `FILTER_VERSION`: two runs are
byte-identical.

`--status` prints per-stage counts and hashes without running anything.

## Stage 4 — Embed and index

| Setting | Value |
|---|---|
| Model | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` |
| Vector size | 384 |
| Source | `data/temp/refined.json` — the kept records from stage 3 |
| Text embedded | `"{title_normalized}. {description_normalized}"` |
| Metadata | the **original** `title` and `description`, plus `creators`, `url`, `date`, `oai_identifier`, `oai_datestamp` |
| Encoding | `batch_size=64` |
| Collection | `undip_eprints2` |
| Distance | `{"hnsw:space": "cosine"}` |
| Insert batch | 1,000 (Chroma rejects batches above ~5,461) |
| Document IDs | `record_<sha256>` from the OAI identifier (preferred) or document URL |

The embedder reads the **normalized** pair because that is the text the filter
measured; the metadata keeps the **original** pair because that is the text a
user reads and a citation quotes. The normalized title is never shown. The
separator is `". "`, the same one the pre-filter pipeline used.

### `--upsert`: re-embed, metadata-only, and delete

`--upsert` re-derives the whole corpus decision from `refined.json` and handles
three kinds of row, keyed on the two hashes:

| Change | Action |
|---|---|
| new row (`record_id` not in the collection) | added and embedded |
| `content_hash` changed | the embedded text changed → **re-embedded** |
| `content_hash` unchanged, `record_hash` changed | metadata-only → **updated, no embedding** |

Then it **deletes**: every collection id absent from `refined.json` is removed,
one `collection.delete(ids=...)` per batch. The post-condition is
`collection.count() == len(refined.json)` and it is asserted, not assumed — a
mismatch fails the run.

An add-only upsert would leave the vector of every record that became deleted or
superseded in the collection forever. The **mass-deletion guard** stops the
opposite failure: a truncated or mis-generated `refined.json` would otherwise
delete most of the index in one run. A deletion set larger than **10%** of the
collection is refused before any delete is issued, so a refused run leaves the
collection untouched. The refusal names the deletion count, the collection
count, and the flag. Pass `--allow-mass-delete` only when the drop is intended.

`--upsert` refuses when the collection's stored `filter_version` differs from
`refined.json`'s, or when the collection has none; the second case names
`--index`. The collection also records `embedding_model`, `id_scheme`,
`hnsw:space`, `embed_max_seq_length` and `corpus_hash`, and an upsert refuses a
mismatch of any of them. A legacy collection without `embed_max_seq_length`
refuses too until `--index` rebuilds it, which re-embeds. A recorded
`embed_dtype` that differs from the resolved `EMBED_DTYPE` refuses; an absent
one means unknown and is filled in after the update. An older positional-ID
collection has no stable IDs; run a full `--index` migration before `--upsert`
or `--sync` can update it.

**`--upsert` modifies `data/vector_db` in place.** Two processes on one Chroma
directory are not supported, so stop the API, run the upsert, and start it
again.

### Backing up and swapping the vector DB

The JSON artifacts regenerate in seconds; the vector DB takes a full encode. So
before a full build writes anything, ingestion copies `data/vector_db` to
`data/backups/<utc>/` and verifies the copy (every relative path and size, plus
the totals). A copy that fails verification is deleted and the build is
refused.

It also checks free space first and refuses with a clear message if there is not
enough: a full rebuild holds at once the four pipeline artifacts, the copy of
the existing database, and the in-progress Chroma build. Measured on the shipped
corpus, `data/vector_db` is **1.2 GB** and `harvested.jsonl` is **105 MB**; the
four artifacts together are roughly **800 MB**, so a full rebuild needs on the
order of **3 GB** free (twice the current DB plus the artifacts).

**The directory swap is not automated.** The backend holds the Chroma collection
open for the life of the process, so replacing `data/vector_db` beneath a live
API serves stale results with no error. The procedure is an operator's, a
stop-swap-start:

1. Build into a new directory, so the live one is never written:
   `python -m ingestion --index --db data/vector_db.new`.
2. Stop the API process. It holds handles into `data/vector_db`.
3. `mv data/vector_db data/vector_db.old`
4. `mv data/vector_db.new data/vector_db`
5. Start the API.
6. Delete `data/vector_db.old` only after `/ready` returns healthy.

The search API is unavailable for the duration of steps 3–4 and the restart, on
the order of seconds. If step 5 fails, `data/vector_db.old` is intact and can be
renamed back.

**`ingestion/support/locking.py` takes a single writer lock** and records its progress under
`data/temp/`, so both stages are resumable:

| Stage | State it keeps | What a rerun does |
|---|---|---|
| Harvest | `data/temp/harvested.jsonl` (stage-1 artifact), `data/temp/harvest_state.json` (page cursor, scan counter, target) | Continues from the stored cursor and tops up to `--target` |
| Index | `data/temp/index_state.json` (phase, corpus fingerprint, model), `data/temp/index_vectors.npy` (finished embedding chunks) | Skips rows already in the collection and vectors already on disk; a finished collection records `corpus_hash` alongside `embedding_model` |

A finished collection records the `corpus_hash`, `embedding_model`, weight
`embed_dtype` and requested `embed_max_seq_length` it was built from in its own
metadata. When a rerun's corpus hash, row count, model, dtype and window all
match, it logs `index up to date` and returns without loading the model or
touching the collection, so a completed build is not rebuilt on the next `--all`
when nothing changed. The dtype is compared as the resolved name: the configured
`EMBED_DTYPE` is resolved through `common.device.concrete_dtype_name` against the
recorded `build_device`, so `auto` matches the `float16` collection it built.
After a successful `--upsert`, ingestion refreshes the collection's full-corpus
hash; a following `--index` over that same corpus can therefore use this fast
path instead of re-embedding every record.

`--fresh` is the only flag that deliberately clears this state; without it a
rerun resumes. A harvest also refuses to resume when `data/temp/harvest_state.json`
exists but cannot be read (invalid JSON or a pre-`harvested-v1` schema), and the
refusal says what `--fresh` discards: the journal, the state file, and the corpus
rebuilt from the new harvest alone. When `--fresh` discards a non-empty harvest journal it logs
`harvest artifact discarded` (event `harvest_artifact_discarded`, fields
`scanned=<n>`, `dropped_total=<n>`), so the number of accepted records
thrown away is visible; a fresh run with no journal to drop logs nothing. A
resume is only honoured when the corpus and the model are unchanged. One
exception: when `data/temp/oai_sync_pending.json` exists, the harvest journal
is first rebuilt from `data/temp/harvested.jsonl` before the run resumes, so an
interrupted sync cannot have its withdrawals undone by a stale journal. The OAI
cursor is kept, so the harvest still resumes rather than restarting.
Each Chroma ID is stable for a source record: it is a SHA-256 digest of the OAI
identifier, falling back to the document URL when the OAI identifier is absent.
The ordered corpus fingerprint is a SHA-256 over each stable ID and its
`record_hash`. The `content_hash` covers only the embedded text
(`"{title_normalized}. {description_normalized}"`), while `record_hash` covers
that text plus the record metadata. A change to the normalized text therefore
requires a new embedding; a metadata-only change (for example to the original
`title` or `description`, `creators`, `date` or `url`) changes `record_hash` but
not `content_hash`, so `--upsert` can update Chroma metadata without
re-embedding. A changed corpus fingerprint or model prevents an interrupted
full-index build from resuming against stale rows or vectors.

Stop the API server before a *full* rebuild so it is not querying a collection
that is being replaced. A resumed build rewrites nothing, so the server can keep
serving the partially built collection if you accept that it answers from fewer
documents until the run finishes.

The model truncates at 128 tokens, so a stored vector effectively represents the
title plus the opening of the abstract — not the whole document.

That 128 is the effective window: the loaded model's `max_seq_length`, and what
`encode()` truncates at. It is measured, not taken from the model card: on
2026-12-08 the loaded `SentenceTransformer` reported `max_seq_length == 128` (an
int), and encoding a 632-token text produced the same vector as encoding only its
first 128 tokens (`max_abs_diff` 0.0) — the tail is discarded. On the seeded full
corpus (48,100 refined records) 46,615 (96.9%) exceed 128 tokens, so for almost
every record the tail of the abstract is not embedded and only partly searchable;
the median record is 375 tokens, p90 546, max 2,602.

The encoder's own positional budget is larger: on 2026-12-10
`model[0].auto_model.config.max_position_embeddings` read 512 on this `BertModel`.
That 512 is a *position count*, and it includes the special tokens, so it is not
512 tokens of abstract. The number is easy to misread because it disappears at
load: a fresh `AutoTokenizer(...).model_max_length` reports 512 before the model
is loaded, but once `SentenceTransformer` loads, the model's own tokenizer reports
128; assigning `model.max_seq_length = 512` makes the tokenizer report 512 again,
and `truncated_len_at_setting` is then 512 including special tokens. The ceiling
is therefore read from the transformer config, not from a tokenizer and not from
what the setter accepts — the setter also accepts 4096, so it clamps nothing.

Raising the window is not free. On 2026-12-10 a 482-token text encoded at 128
versus at 512 produced vectors differing by `max_abs_diff` 0.5177 (norms 2.589
versus 3.271), so changing the window would change every stored vector and
require re-embedding the whole corpus. That is recorded here as information, not
as a recommendation.

`EMBED_MAX_SEQ_LENGTH` overrides that window. `0` (the default) keeps the
model's own value. A value above the encoder's positional ceiling is clamped to
the ceiling and the clamped value is what the model runs with and what the
collection records, because the setter itself clamps nothing — it would accept
4096. The requested value is recorded as `embed_max_seq_length` and the clamped
effective one as `model_max_seq_length`.

## Metadata contract

Metadata ownership and the change-together rule: [ARCHITECTURE.md](ARCHITECTURE.md#metadata-shape).

| Chroma metadata key | Source | Returned as | Notes |
|---|---|---|---|
| `title` | `dc:title` | `title` | Missing → `""` |
| `creators` | `dc:creator`, joined with `", "` | `authors` | Always a string, never a list |
| `url` | first `http` identifier | `url` | May be `""`; also the fallback stable identity |
| `description` | `dc:description` | `abstract` | Also part of the embedded text |
| `date` | `dc:date` | `date` | Free text, not parsed as a date |
| `oai_identifier` | OAI-PMH 2.0 header | — | Preferred stable source identity |
| `oai_datestamp` | OAI-PMH 2.0 header | — | Used to anchor the first `--sync` date window |
| `dc_type` | `dc:type`, joined with `", "` | — | Raw Dublin Core, always a string |
| `dc_subject` | `dc:subject`, joined with `", "` | — | Raw Dublin Core, always a string |
| `dc_language` | `dc:language`, joined with `", "` | — | Raw Dublin Core, always a string |
| `dc_publisher` | `dc:publisher`, joined with `", "` | — | Raw Dublin Core, always a string |
| `sets` | OAI-PMH 2.0 header setSpec, joined with `", "` | — | Raw set membership, always a string |
| `content_hash` | SHA-256 of embedded text | — | Determines whether a record needs re-embedding |
| `record_hash` | SHA-256 of embedded text and metadata | — | Detects content and metadata changes |

The collection also carries collection-level metadata: `hnsw:space=cosine`,
`embedding_model`, `id_scheme` (currently `oai-sha256-v1`), `corpus_hash`,
`build_device` (the device that created the collection), `embed_dtype` (the
resolved weight dtype, e.g. `float16`), `embed_max_seq_length` (the requested
window; `0` means the model's own) and the measured pair `model_max_seq_length` /
`model_max_position_embeddings`. `build_device`, `embed_dtype` and the measured
pair are written only by a build that loaded the model; a key whose value is
unknown is omitted rather than stored as null. `--upsert` records `embed_dtype`
but leaves the measured window keys absent. A collection missing these keys
predates them: the fast path and the resume guard treat an absent key as unknown
and rebuild, rather than serving vectors truncated at a window or precision the
run no longer uses. These values let ingestion reject an incompatible
collection and let the API verify that stored vectors match the configured model,
dtype, window and metric.

The service tolerates missing display keys (they become `""`) but not a changed
distance metric: if the collection was not created with `hnsw:space=cosine`,
`score` is not a similarity. `/ready` reports the metric so this is checkable.

## Blocked incremental syncs

A malformed OAI-PMH 2.0 record is not silently skipped during `--sync`: a missing
identifier or datestamp, an invalid datestamp, or a metadata parsing error raises
`OAIRecordError`. The run logs the greppable marker
`OAI SYNC BLOCKED | code=OAI_RECORD_BLOCKED` and does **not** advance the sync
checkpoint. This is intentional: skipping the record and advancing could
permanently miss an update or withdrawal. The same source record will block
subsequent daily attempts until the source is corrected.

The CLI writes the latest blocked-record details to
`data/temp/oai_sync_failure.json`. The API exposes this separately as
`oai_sync_failure` in `GET /ready`; it does not make an otherwise healthy
search index return `503`. A later fully successful `--sync` removes the marker.
Watch alert rules for this marker: [OPERATIONS.md](OPERATIONS.md#monitoring).

The sync checkpoint and pending change journal are shared under `TEMP_DIR`.
For that reason, `--sync` requires the configured `INGEST_JSON_PATH` and
`CHROMA_DB_PATH` and rejects per-run `--json` or `--db` overrides. This prevents
a different corpus or Chroma database from inheriting the production watermark.
Other ingestion commands may still use their normal per-run path overrides. When intentionally configuring another sync target, also give it a separate `TEMP_DIR` so its checkpoint and pending journal cannot collide with this one.

## What `TEMP_DIR` relocates

`TEMP_DIR` (default `data/temp`) is the root for **every file a run writes
except the index itself**. Moving it isolates a run completely:

- Stage artifacts: `harvested.jsonl`, `normalized.jsonl`,
  `normalize_manifest.json`, `filtered.jsonl`, `refined.json`.
- Resume state: `harvest_state.json`, `index_state.json`, `index_vectors.npy`,
  and the single-writer lock `.ingest.lock`.
- Sync bookkeeping: `oai_sync_pending.json`.
- Run bookkeeping: `history.json`, `ingest_in_progress.json`, and
  `oai_sync_failure.json`. Their filenames live in `common/bookkeeping.py`,
  imported by both `ingestion/support/paths.py` and `service/main.py`, so the CLI and
  the serving image (which ships no `ingestion/` package) agree on one
  definition.

It does **not** relocate `CHROMA_DB_PATH`, `INGEST_JSON_PATH`, or `BACKUP_DIR`
(full rebuilds still copy to `data/backups/`). Those are per-command overrides.

Two consequences worth knowing before you point `TEMP_DIR` at a scratch
directory:

1. `GET /ready` reads `history.json` and `oai_sync_failure.json` from
   `TEMP_DIR` too (`service/bookkeeping.py` derives both from `settings.temp_dir`; `service/main.py` calls `bookkeeping.resolve_paths()`), so
   a scratch run's `last_ingest` is only visible to an API started with the
   same `TEMP_DIR`. In Compose both the API and CLI get `TEMP_DIR` from the
   same `.env` and bind-mount the whole of `../data`, so they agree by default.
2. `--sync` refuses `--json`/`--db` overrides but not a different `TEMP_DIR`;
   give a scratch sync its own `TEMP_DIR` for the same reason as above, or its
   checkpoint and history land in the live one.

## Rebuilding from scratch

1. Stop the API server.
2. From `backend/`, run the whole pipeline:

   ```bash
   python -m ingestion --all
   ```

   That harvests `eprints2` into `data/temp/harvested.jsonl`, normalizes and
   filters it into `data/temp/refined.json`, then deletes and recreates the
   Chroma collection only when the corpus or model changed (or `--fresh` is
   given); otherwise it reports `index up to date`. Use
   `--harvest` / `--normalize` / `--filter` / `--index` to run one stage,
   `--target N` to change the harvest record count, and `--query "..."` for a
   similarity check against the fresh index. Add `--fresh` to discard the resume
   state; without it, the same command resumes an interrupted run and tops the
   harvest up to `--target`. One exception is a leftover
   `data/temp/oai_sync_pending.json`: the harvest journal is then rebuilt from
   `data/temp/harvested.jsonl` first, and the run resumes from the stored cursor.
   `--status` prints per-stage counts and hashes without running anything.

   Without Python on the host, the same script ships in the `tools` Compose
   profile (the serving image does not contain it):

   ```bash
   docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --all
   docker compose -f docker/docker-compose.yml --env-file .env --profile tools run --rm tools --query "analisis kualitas air sungai"
   ```

   Every setting has an environment default (see `../.env.example`), so a
   deployment can run the same command with `INGEST_TARGET`, `OAI_ENDPOINT`,
   `INGEST_JSON_PATH`, `CHROMA_DB_PATH` and `CHROMA_COLLECTION` set instead. CLI
   flags still win over the environment for that run.
3. Start the server, then confirm:

   ```bash
   curl http://localhost:8000/ready
   # status == "ok", documents == number of harvested records, metric == "cosine"
   ```

   Every *successful* run appends one entry to `data/temp/history.json`;
   `/ready` reports the last entry as `last_ingest`. A failed run appends
   nothing and is reported by the final `INGEST FAILED | stage=…, error="…"`
   line instead. Entry fields and append-only contract:
   [backend/README.md](../README.md#observability).

4. Re-check the threshold on the new data with `python -m ingestion --query "<phrase>"`
   (see the measured table in the README). If relevant and off-topic scores no
   longer separate, fix retrieval; do not invent a threshold.

`sickle` is part of `requirements.txt` and imported lazily inside `harvest()`,
so `pip install -r requirements.txt` covers harvesting as well as serving and
serving does not need it at import time.

## Reproducibility notes

- The harvested JSON and the vector DB are both git-ignored. Rebuilding requires
  network access to the Undip OAI endpoint, which is outside this repository's
  control.
- Every ingestion module reads `common.config.SETTINGS` through `ingestion/support/settings.py`, and
  `service/main.py` reads the same object, so ingestion and serving cannot drift
  onto a different model, database path, or collection name.
- The collection stores the model it was built with and the corpus hash in its
  metadata (`embedding_model`, `corpus_hash`). Changing `EMBEDDING_MODEL`
  without re-running `python -m ingestion --index` logs a warning at
  startup; the scores would otherwise be meaningless without any error.
- The embedding model is referenced by name, not by revision. An upstream model
  update would silently produce vectors that no longer match queries.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: sickle` | Dependencies not installed | `pip install -r requirements.txt` |
| Harvest logs an exception and stops | OAI endpoint unreachable or rate-limited | Retry later; the run resumes from its cursor. Check the endpoint in a browser |
| `harvest skipped record` warnings | Records whose fields cannot be parsed | Expected in small numbers; the count is in `data/temp/history.json` as `records_skipped` |
| Harvest saved fewer records than `--target` | The OAI stream ended before the target | Read the log; the count is not a filter problem |
| `data/temp/harvested.jsonl` missing after an error | The first page never completed | Re-run `python -m ingestion --harvest`; it resumes from the stored cursor |
| Chroma rejects an insert batch | Batch over the ~5,461 cap | Keep the 1,000-record batching |
| `documents: 0` in `/ready` after ingest | Wrong `CHROMA_DB_PATH` (relative to CWD) | Run `python -m ingestion` and the server from `backend/` |
| Search results look random | Collection not built with `hnsw:space=cosine` | Recreate it with `python -m ingestion --index` |
| Docker sees no data | `./data/vector_db` missing on the host | Build it on the host; compose bind-mounts `./data` |
| Container exits with `attempt to write a readonly database` | The bind-mounted `./data` is owned by your UID, the image runs as a different UID | Build with `APP_UID=$(id -u) docker compose -f docker/docker-compose.yml --env-file .env up -d --build`; a root-owned `./data` (delete-and-recreate without the `.gitkeep`) needs `sudo chown -R "$(id -u):$(id -g)" data` |
| `APP_UID` changed but the container still fails | The `model_cache` volume is owned by the previous UID | Give it to the new user and keep the cached model: `docker run --rm -v aisen_model_cache:/model-cache busybox chown -R <uid>:<uid> /model-cache`. `docker compose -f docker/docker-compose.yml --env-file .env down -v` also works but redownloads ~470 MB |
