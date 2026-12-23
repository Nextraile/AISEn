# API Reference

Complete contract for the Undip Research Semantic Search API. Every field,
status, and error below matches `service/main.py` (app version `0.3.0`).

- Base URL (local): `http://localhost:8000`
- Media type: `application/vnd.api+json` for search responses (JSON:API 1.1); `application/json` for `/health` and `/ready`
- Interactive docs: `/docs` · schema: `/openapi.json`

## Contents

- [Scoring: similarity, not distance](#scoring-similarity-not-distance)
- [`GET /api/v1/journals`](#get-apiv1journals)
- [`GET /health`](#get-health)
- [`GET /ready`](#get-ready)
- [Errors](#errors)
- [CORS](#cors)
- [Limits and timing](#limits-and-timing)
- [Contract changelog](#contract-changelog)

## Scoring: similarity, not distance

ChromaDB returns a **cosine distance**. The API exposes a **similarity**:

```
score = round(1 - cosine_distance, 6)
```

Higher `score` means closer. `threshold` is a **minimum** similarity — the opposite
of the distance semantics used in the first version of this API (and in the
retired ingestion notebook).

| distance | score | passes `threshold: 0.5`? |
|---|---|---|
| 0.10 | 0.90 | yes — very close match |
| 0.50 | 0.50 | yes — exactly on the boundary |
| 0.90 | 0.10 | no — filtered out |

The comparison uses the rounded value, so a distance of `0.5` passes at
`threshold: 0.5` rather than failing on floating-point noise.

**Field names are English**, matching the wire contract. Values stay Indonesian,
matching the product language. They are quoted verbatim throughout this document:

| Key | Meaning |
|---|---|
| `rank` | rank (dense, 1-based, after threshold filtering) |
| `score` | similarity score |
| `title` | title |
| `authors` | authors |
| `abstract` | abstract / description |
| `summary` | AI summary |
| `summary_error` | reason the summary is missing |
| `guidance` | guidance for the user |
| `best_score` | highest similarity found (even if below threshold) |

---

## `GET /api/v1/journals`

A JSON:API 1.1 collection endpoint. The response `Content-Type` is always
`application/vnd.api+json`. The query travels in `filter[q]`, the threshold in
`filter[threshold]`, and pagination in `page[size]` / `page[number]`.

### Query parameters

| Parameter | Type | Required | Constraints | Notes |
|---|---|---|---|---|
| `filter[q]` | string | yes | at least 1 character **after** trimming | Leading/trailing whitespace is stripped, so `"   "` is rejected. Maximum length 512 characters. Indonesian and English both work. |
| `filter[threshold]` | number | no | `0.1 ≤ threshold ≤ 0.9` by default | Default `0.60`. Minimum similarity; higher is stricter. The accepted range and default are deployment settings: `THRESHOLD_MIN` / `THRESHOLD_MAX` / `THRESHOLD_DEFAULT` (see [Configuration](../README.md#configuration)). The default is measured on the shipped corpus; see [Why the default is 0.60](../README.md#why-the-default-is-060). |
| `page[size]` | integer | no | `1 ≤ size ≤ 100`, default `10` | Upper bound is `SEARCH_N_RESULTS` (100). |
| `page[number]` | integer | no | `≥ 1`, default `1` | 1-based page index into the filtered set. |

A missing or whitespace-only `filter[q]` is a `422`. The default page size is 10.

```bash
curl -G http://localhost:8000/api/v1/journals \
  -H "Accept: application/vnd.api+json" \
  --data-urlencode "filter[q]=faktor risiko stunting balita" \
  --data-urlencode "filter[threshold]=0.60" \
  --data-urlencode "page[size]=10" \
  --data-urlencode "page[number]=1"
```

### Response document

Always `200 OK` for a valid request — LLM failures do not produce error
statuses. `data` and `errors` never coexist in the same document.

| Member | Type | Meaning |
|---|---|---|
| `jsonapi` | object | `{"version": "1.1"}` |
| `links` | object | `self`, `first`, `last`, `prev`, `next`. `prev`/`next` are `null` at the boundaries. |
| `meta.query` | string | Echo of the trimmed request query |
| `meta.threshold` | number | Echo of the applied threshold |
| `meta.status` | enum | `full`, `list_only`, or `no_results` |
| `meta.summary` | string \| null | AI summary with `[n]` citations; `null` unless `status` is `full`. Built once over the whole filtered set, so identical on every page. |
| `meta.summary_error` | string \| null | User-facing reason the summary is missing; `null` unless `status` is `list_only` |
| `meta.best_score` | number \| null | Best similarity found when nothing passed the threshold; `null` otherwise (and `null` when the collection is empty) |
| `meta.guidance` | array of string | For `no_results`: the threshold applied, the best similarity found, and generic suggestions. It never tells the user to lower the threshold. |
| `meta.page` | object | `{size, number, total}` |
| `data` | array | The page's resources, best first; may be empty |

Every member is always present. `null` and `[]` are meaningful — see the status
matrix.

### Pagination and `meta.page.total`

`meta.page.total` is the size of the **filtered fetched set**, capped at
`SEARCH_N_RESULTS` (100). The service always asks Chroma for the top 100 nearest
neighbours, so a query with more than 100 matches reports `total: 100`, not the
true corpus-wide count. `links.last` is derived from that same capped total, so
`total` and `last` always agree. Both are deliberately capped: there is no way
to page past the 100th match.

### `data[]` resource

| Member | Type | Meaning |
|---|---|---|
| `type` | string | Always `"journals"` |
| `id` | string | Identity, resolved in order: `oai:eprints2.undip.ac.id:<digits>` → the digits; otherwise a non-empty `oai_identifier` unchanged; otherwise a non-empty `url` |
| `attributes.title` | string | Paper title |
| `attributes.authors` | string | Authors, comma-separated as stored during ingestion |
| `attributes.abstract` | string | Abstract |
| `attributes.url` | string | Paper URL; may be `""` if metadata lacked one |
| `attributes.date` | string | Publication date as stored (free text, e.g. `2023-06-01`) |
| `meta.rank` | integer | Dense rank in the **whole filtered set**: `1..total`, no gaps, continuing across pages. **Citation numbers in `meta.summary` refer to this value.** |
| `meta.score` | number | Similarity, rounded to 6 decimals. Descending across the set. |
| `links.self` | string | Link to the single resource |

A row with no `oai_identifier` and no `url` has no identity; the response is a
`500` with code `missing_identity` (see [Errors](#errors)) rather than skipping
the row. Missing metadata otherwise never raises an error: absent attribute
fields are returned as `""`.

### Status matrix

| `meta.status` | `data` | `meta.summary` | `meta.summary_error` | `meta.best_score` | `meta.guidance` |
|---|---|---|---|---|---|
| `full` | ≥ 1 | summary text | `null` | `null` | `[]` |
| `list_only` | ≥ 1 | `null` | error reason | `null` | `[]` |
| `no_results` (nothing passed) | `[]` | `null` | `null` | best score | threshold + best score + generic hints |
| `no_results` (empty DB) | `[]` | `null` | `null` | `null` | "nothing indexed" hints |

`no_results` is a legitimate outcome, not a failure: the corpus has nothing above
the relevance bar the client asked for. Do not treat it as an error and do not
lower the threshold just to fill the list.

`list_only` is a graceful degradation, not an error: the search succeeded, the
summary did not.

### Example: `full`

```json
{
  "jsonapi": {"version": "1.1"},
  "links": {
    "self": "http://localhost:8000/api/v1/journals?filter[q]=faktor+risiko+stunting+balita&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "first": "http://localhost:8000/api/v1/journals?filter[q]=faktor+risiko+stunting+balita&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "last": "http://localhost:8000/api/v1/journals?filter[q]=faktor+risiko+stunting+balita&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "prev": null,
    "next": null
  },
  "meta": {
    "query": "faktor risiko stunting balita",
    "threshold": 0.6,
    "status": "full",
    "summary": "Stunting dipengaruhi oleh pengetahuan ibu dan asupan gizi [1]. Studi lain menyebut peran posyandu [2].",
    "summary_error": null,
    "best_score": null,
    "guidance": [],
    "page": {"size": 10, "number": 1, "total": 2}
  },
  "data": [
    {
      "type": "journals",
      "id": "12345",
      "attributes": {
        "title": "Analisis Faktor Risiko Stunting pada Balita di Kabupaten Semarang",
        "authors": "Rina Kusuma, Bambang Setiawan",
        "abstract": "Stunting masih menjadi masalah gizi utama di Indonesia. Penelitian ini menganalisis faktor risiko kejadian stunting pada balita usia 24-59 bulan.",
        "url": "https://eprints2.undip.ac.id/id/eprint/12345/",
        "date": "2023-06-01"
      },
      "meta": {"rank": 1, "score": 0.82},
      "links": {"self": "http://localhost:8000/api/v1/journals/12345"}
    },
    {
      "type": "journals",
      "id": "12346",
      "attributes": {
        "title": "Hubungan Tingkat Pengetahuan Ibu dengan Status Gizi Balita",
        "authors": "Dewi Lestari",
        "abstract": "Pengetahuan ibu berperan penting dalam pemenuhan gizi balita. Studi cross-sectional ini melibatkan 120 responden di Puskesmas Tembalang.",
        "url": "https://eprints2.undip.ac.id/id/eprint/12346/",
        "date": "2022-11-15"
      },
      "meta": {"rank": 2, "score": 0.69},
      "links": {"self": "http://localhost:8000/api/v1/journals/12346"}
    }
  ]
}
```

`[1]` and `[2]` refer to `meta.rank` 1 and 2. Only the top `SUMMARY_TOP_K = 5`
results are sent to the LLM, so valid citation numbers are always
`1..min(total, 5)`. Any `[n]` outside that range is stripped from the summary
before it is returned.

### Example: `list_only` (LLM failed)

```json
{
  "jsonapi": {"version": "1.1"},
  "links": {
    "self": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "first": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "last": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "prev": null,
    "next": null
  },
  "meta": {
    "query": "stunting",
    "threshold": 0.6,
    "status": "list_only",
    "summary": null,
    "summary_error": "Kuota atau batas permintaan LLM tercapai. Coba lagi sebentar lagi.",
    "best_score": null,
    "guidance": [],
    "page": {"size": 10, "number": 1, "total": 2}
  },
  "data": [
    {"type": "journals", "id": "12345", "attributes": {"title": "Analisis Faktor Risiko Stunting pada Balita di Kabupaten Semarang", "authors": "Rina Kusuma, Bambang Setiawan", "abstract": "Stunting masih menjadi masalah gizi utama di Indonesia. Penelitian ini menganalisis faktor risiko kejadian stunting pada balita usia 24-59 bulan.", "url": "https://eprints2.undip.ac.id/id/eprint/12345/", "date": "2023-06-01"}, "meta": {"rank": 1, "score": 0.82}, "links": {"self": "http://localhost:8000/api/v1/journals/12345"}},
    {"type": "journals", "id": "12346", "attributes": {"title": "Hubungan Tingkat Pengetahuan Ibu dengan Status Gizi Balita", "authors": "Dewi Lestari", "abstract": "Pengetahuan ibu berperan penting dalam pemenuhan gizi balita. Studi cross-sectional ini melibatkan 120 responden di Puskesmas Tembalang.", "url": "https://eprints2.undip.ac.id/id/eprint/12346/", "date": "2022-11-15"}, "meta": {"rank": 2, "score": 0.69}, "links": {"self": "http://localhost:8000/api/v1/journals/12346"}}
  ]
}
```

Possible `meta.summary_error` values (user-facing, Indonesian):

| Message | Cause |
|---|---|
| `Ringkasan AI belum dikonfigurasi.` | `GEMINI_API_KEY` or `GEMINI_MODEL` missing |
| `Kuota atau batas permintaan LLM tercapai. Coba lagi sebentar lagi.` | HTTP 429 |
| `Model LLM '<name>' tidak ditemukan. Periksa nilai GEMINI_MODEL.` | HTTP 404 — usually a retired/wrong model name |
| `Layanan LLM mengembalikan error (<code>). Coba lagi.` | Any other Gemini API error |
| `LLM tidak menghasilkan ringkasan. Coba lagi.` | Empty completion |
| `LLM tidak merespons tepat waktu. Coba lagi.` | Exceeded `LLM_TIMEOUT_SECONDS` (15 s) |
| `Ringkasan gagal dibuat. Coba lagi.` | Unexpected exception; details stay in the server log |

There is no automatic retry. The client decides whether to retry.

### Example: `no_results` (nothing above the threshold)

```json
{
  "jsonapi": {"version": "1.1"},
  "links": {
    "self": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "first": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "last": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "prev": null,
    "next": null
  },
  "meta": {
    "query": "stunting",
    "threshold": 0.6,
    "status": "no_results",
    "summary": null,
    "summary_error": null,
    "best_score": 0.4716,
    "guidance": [
      "Tidak ada jurnal yang mencapai ambang kemiripan 0.60.",
      "Kemiripan tertinggi yang ditemukan: 0.47.",
      "Coba kata kunci yang lebih spesifik.",
      "Perluas topik pencarian."
    ],
    "page": {"size": 10, "number": 1, "total": 0}
  },
  "data": []
}
```

`meta.best_score` lets a client explain the miss without a second request. The
guidance is diagnostic: it reports why the list is empty and how far the best
candidate was. It deliberately does not tell the user to lower the threshold,
because the threshold is the relevance guarantee — an empty answer is correct
when the corpus has nothing relevant.

### Example: `no_results` (empty collection)

```json
{
  "jsonapi": {"version": "1.1"},
  "links": {
    "self": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "first": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "last": "http://localhost:8000/api/v1/journals?filter[q]=stunting&filter[threshold]=0.6&page[size]=10&page[number]=1",
    "prev": null,
    "next": null
  },
  "meta": {
    "query": "stunting",
    "threshold": 0.6,
    "status": "no_results",
    "summary": null,
    "summary_error": null,
    "best_score": null,
    "guidance": [
      "Belum ada dokumen terindeks di basis data."
    ],
    "page": {"size": 10, "number": 1, "total": 0}
  },
  "data": []
}
```

### Errors

Errors use the JSON:API error document, also with
`Content-Type: application/vnd.api+json`. `data` and `errors` never coexist.

```json
{
  "jsonapi": {"version": "1.1"},
  "errors": [
    {
      "status": "422",
      "code": "invalid_query_parameter",
      "title": "Unprocessable Entity",
      "detail": "String should have at least 1 character",
      "source": {"pointer": "/filter/q"},
      "meta": {"request_id": "..."}
    }
  ]
}
```

| Status | `code` | Cause |
|---|---|---|
| `415` | `unsupported_media_type` | Request `Content-Type` is `application/vnd.api+json` but carries a parameter other than `ext` or `profile` |
| `406` | `not_acceptable` | No usable media type in `Accept` (`application/vnd.api+json`, `application/json`, `*/*` are all usable) |
| `422` | `invalid_query_parameter` | A query parameter failed validation (missing/blank `filter[q]`, threshold or page out of bounds) |
| `429` | `rate_limited` | Per client IP request budget (`RATE_LIMIT_PER_MINUTE`, default 60) exceeded; carries `Retry-After` header |
| `500` | `missing_identity` | A matching row had neither an `oai_identifier` nor a `url` to form an id |

`422` is returned before any embedding, search, or LLM call. `missing_identity`
is the only 500 raised by the route; other infrastructure faults (the ChromaDB
collection disappearing after startup) also return `500`. Missing metadata and
every LLM failure are handled and do **not** produce a 500.

`application/json`, `*/*` and an absent `Accept` are all accepted (`200`).

### Behaviour notes

- **Candidate pool.** The service always asks Chroma for `N_RESULTS = 100`
  nearest neighbours, then filters in Python by `score >= threshold`.
  Pagination walks only that filtered set, so `meta.page.total` and `links.last`
  never exceed the top 100.
- **Ordering.** Chroma returns ascending distance; the service preserves that
  order, so `data` is descending by `meta.score`. Ties keep Chroma's order.
- **LLM input.** Query text plus title and abstract of the top 5 results. The
  prompt instructs the model to answer only from those sources and to cite each
  claim as `[n]`.
- **Logging.** `X-Request-ID` is accepted from the caller or generated and
  always echoed in the response. The log lines are in
  [README.md](../README.md#observability).
- **Concurrency.** Endpoint is `async`; encoding and the Chroma query run in a
  threadpool, so a slow query does not block the event loop.

---

## `GET /health`

Liveness only; no database work, so it is safe to poll every 30 s (the Compose
healthcheck does). Always `200` while the process serves HTTP.

| Field | Type | Meaning |
|---|---|---|
| `status` | string | Always `"ok"` |
| `version` | string | Application version |
| `uptime_s` | number \| null | Seconds since startup |

```json
{ "status": "ok", "version": "0.3.0", "uptime_s": 142.7 }
```

---

## `GET /ready`

Readiness: can this process actually answer searches? Returns `200` when every
check passes and `503` with a `problems` list otherwise. The checks run against
the live collection, so this is the endpoint to load before a demo.

| Field | Type | Meaning |
|---|---|---|
| `status` | string | `"ok"` or `"not_ready"` |
| `documents` | integer | Number of vectors in the collection |
| `metric` | string \| null | `hnsw:space`; must be `"cosine"` |
| `model` | string | Current `EMBEDDING_MODEL` |
| `max_seq_length` | integer \| null | The window `encode()` truncates at |
| `max_position_embeddings` | integer \| null | The encoder's positional budget, from the model config |
| `embed_dtype` | string \| null | Configured `EMBED_DTYPE`, as written — may be `auto`, not a resolved name |
| `embed_max_seq_length` | integer \| null | Configured `EMBED_MAX_SEQ_LENGTH`; `0` keeps the model's own window |
| `collection_embed_dtype` | string \| null | Resolved weight dtype recorded when the collection was built, or `null` |
| `collection_embed_max_seq_length` | integer \| null | Token window recorded when the collection was built, or `null` |
| `version` | string | Application version |
| `uptime_s` | number \| null | Seconds since startup |
| `llm_configured` | boolean | Whether both Gemini env vars are set (does **not** validate the key or model name) |
| `last_ingest` | object \| null | The most recent entry of `data/temp/history.json` (append-only JSONL, one line per successful run), or `null` if no run is recorded |
| `oai_sync_failure` | object \| null | Latest malformed OAI record that blocked `--sync`; informational and does not fail readiness |
| `problems` | array | Human-readable reasons the service is not ready; empty when `ok` |

```json
{
  "status": "ok",
  "documents": 47993,
  "metric": "cosine",
  "model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
  "max_seq_length": 128,
  "max_position_embeddings": 512,
  "embed_dtype": "float16",
  "embed_max_seq_length": 128,
  "collection_embed_dtype": "float16",
  "collection_embed_max_seq_length": 128,
  "version": "0.3.0",
  "uptime_s": 142.7,
  "llm_configured": true,
  "last_ingest": {
    "status": "ok",
    "stage": "harvest",
    "records_harvested": 47993,
    "records_skipped": 3,
    "documents_indexed": null,
    "documents_added": null,
    "resume_from": { "records": 200, "scanned": 3811 }
  },
  "oai_sync_failure": null,
  "problems": []
}
```

`last_ingest.documents_added` is the number of rows that run inserted into the
collection, next to `documents_indexed`, which is the resulting collection size.
It is `null` for `harvest` and `query`, which insert none, so an incremental
append is distinguishable from a rebuild that lands on the same total.

`max_seq_length` and `max_position_embeddings` are informational only. Both are
`null` when the loaded model does not expose them, and neither affects the
status code.

The `503` cases, all reported in `problems`:

- `documents: 0` → ingestion never ran; every search will be `no_results`.
- `metric` not `"cosine"` → stored vectors were built with a different distance
  function; `score` is not a similarity and the 0.1–0.9 threshold is meaningless.
- collection model differs from `EMBEDDING_MODEL` → re-run `python -m ingestion --index`.
- collection was built with another weight dtype →
  `collection built embed_dtype '<recorded>' but EMBED_DTYPE resolves '<resolved>': re-run 'python -m ingestion --index'`
- collection was built with another token window →
  `collection built window <recorded> but EMBED_MAX_SEQ_LENGTH <configured>: re-run 'python -m ingestion --index'`

`embed_dtype`, `embed_max_seq_length`, `collection_embed_dtype` and
`collection_embed_max_seq_length` are informational. A collection built before
those keys existed reports `null` for the `collection_*` pair: unknown, not
wrong, so it is not a `503` reason on its own. The dtype check compares the
recorded resolved name against the configured value resolved the same way, so
`EMBED_DTYPE=auto` does not mismatch a collection it built.

A failed ingest does **not** by itself fail search readiness: `data/temp/history.json`
only ever gains an entry for a successful run, so `last_ingest` always describes
a corpus that exists. A malformed OAI record is reported in `oai_sync_failure`
and does not fail readiness; marker, logging and clear-on-success rules are in
[DATA.md](DATA.md#blocked-incremental-syncs).

`llm_configured: false` does not fail readiness: searches work, summaries never
appear. Use `GET /api/v1/journals` to prove the LLM actually responds.

---

## Errors

An unexpected server error returns `500` with the JSON:API error envelope,
carrying the request id, so a user can quote one string that matches the logs:

```json
{
  "jsonapi": {"version": "1.1"},
  "errors": [
    {
      "status": "500",
      "code": "internal_error",
      "title": "Internal Server Error",
      "detail": "Terjadi kesalahan internal. Coba lagi.",
      "meta": {"request_id": "9f2c…"}
    }
  ]
}
```

The same value is in the `X-Request-ID` response header.

---

## CORS

Prototype configuration: no allowed origins by default (`CORS_ALLOW_ORIGINS` unset or
empty), all methods, all headers, credentials disabled. No `access-control-allow-origin`
header is sent until an origin is configured.

This is deliberate — the API sets no cookies and uses no credentials, and the
frontend runs on the same origin behind the nginx proxy. For a cross-origin client
(the Vite dev server, or a deployed frontend on another host), set
`CORS_ALLOW_ORIGINS` to the real frontend origin(s), comma-separated, e.g.
`CORS_ALLOW_ORIGINS=https://aisen.example.com`. `CORS_ALLOW_ORIGINS=*` allows every origin.

Every response also carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, and `Content-Security-Policy` header (`service/middleware.py`). docs paths `/docs`, `/redoc`, and `/openapi.json` receive relaxed CSP so Swagger UI and ReDoc can load CDN assets.

---

## Limits and timing

| Limit | Value | Source |
|---|---|---|
| Candidates fetched per query | 100 | `SEARCH_N_RESULTS` |
| `meta.page.total` cap | 100 | `SEARCH_N_RESULTS` |
| `page[size]` range | 1 - 100, default 10 | `JournalParams` |
| Results sent to the LLM | 5 | `SUMMARY_TOP_K` |
| LLM wait before fallback | 15 s | `LLM_TIMEOUT_SECONDS` |
| `filter[q]` minimum length | 1–512 characters after trim | `JournalParams` |
| `filter[threshold]` range | 0.1 - 0.9, default 0.60 | `THRESHOLD_MIN/MAX/DEFAULT` |
| Requests per minute per IP | 60 | `RATE_LIMIT_PER_MINUTE` |
| LLM summary calls per minute per IP | 10 | `RATE_LIMIT_LLM_PER_MINUTE` |
| Cold start (first boot) | minutes | embedding-model download |
| Warm start | seconds | model + DB load |
| Typical search latency | dominated by the LLM; retrieval is tens of ms | — |

---

## Contract changelog

Useful for frontend clients written against an earlier build.

| Change | Before | After |
|---|---|---|
| Search endpoint | a `POST` search with a JSON body | `GET /api/v1/journals` with `filter[q]` / `filter[threshold]` / `page[size]` / `page[number]` |
| Search response | flat `{query, threshold, count, results, status, summary, …}` | JSON:API 1.1 document `{jsonapi, links, meta, data}` |
| Search response media type | `application/json` | `application/vnd.api+json` |
| Search errors | FastAPI `{"detail": [...]}` | JSON:API `{"jsonapi", "errors": [...]}`; `415`/`406` for media types |
| Pagination | none | `page[size]` (1-100, default 10), `page[number]`, `links` |
| Result keys | flat `rank`, `score`, `title`, … | `type`/`id`/`attributes`/`meta`/`links`; rank and score under `meta` |
| Score semantics | `skor` = distance, lower = better | `skor` = similarity, higher = better |
| AI summary | none | optional, `status` reflects whether it was produced |
| Summary prompt | terse; no length or structure limit | capped at 3 paragraphs / 180 words, forbids invented facts and repeated titles |
| Citations | `[1, 2, 3]` left as-is | split into `[1] [2] [3]`; invalid numbers removed |
| `/health` | `{status, documents}` | `{status, version, uptime_s}`; the data facts moved to `/ready` |
| Readiness | — | `/ready` returns `503` with `problems` when the index is empty, non-cosine, or built with a mismatched model |
| Ingestion failures | recorded as a failed last run, which failed readiness | `INGEST FAILED` log line only; `history.json` gains an entry only for successful runs |
| Metadata handling | direct indexing, `KeyError` possible | missing fields become `""` |
| LLM timeout | 20 s → 8 s | 15 s (measured: real calls run 1–7 s with a tail past 8 s) |
| Default threshold | `0.5` (a guess) | `0.53`, then `0.60` once measured on the full 47,993-record corpus (noise ≤ 0.559, relevant phrases ≥ 0.74) |
| `no_results` guidance | "Kemiripan tertinggi …; turunkan threshold di bawah nilai itu." | reports the threshold and best score, no instruction to lower it — an empty result is valid |
| Ingestion | notebook run by hand | `python -m ingestion --all` (same harvest, JSON, and Chroma build), resumable per stage |

See [OPERATIONS.md](OPERATIONS.md) for the operational checklist and [DATA.md](DATA.md) for
how the collection must be built for these scores to mean anything.
