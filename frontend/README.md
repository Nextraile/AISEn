# AISEn frontend

Search UI for **AISEn**: type a question in Indonesian or English, adjust the
relevance gate, and read ranked Undip eprints — with a Gemini summary when the
backend is configured for one.

React 19 + TypeScript + Vite 6 + Tailwind 4. One screen, one endpoint
(`GET /api/v1/journals`, JSON:API 1.1).

## Quick start (Docker)

```bash
cd frontend
docker compose up -d --build --wait
```

Open <http://localhost:3000>. The backend must be running (`cd ../backend &&
docker compose up -d`), but start order does not matter: the UI loads either way
and `/api/*` returns 502 until the API is up.

`VITE_*` values are compiled into the bundle, so they are **build args**, not
runtime variables — see [Configuration](#configuration). The one runtime knob is
`API_UPSTREAM`, the address nginx proxies to.

## Quick start (dev server)

```bash
cd frontend
cp .env.example .env    # first time only: .env is not committed
npm ci
npm run dev        # http://localhost:5173
```

The dev server calls the backend cross-origin using `VITE_API_BASE_URL` from
`.env` (default `http://localhost:8000`). The backend allows no cross-origin
requests by default, so set `CORS_ALLOW_ORIGINS=http://localhost:5173` in
`backend/.env` for the dev server to reach it.

`.env` is per-checkout and git-ignored. Without it the app falls back to the
values in `src/app/config.ts` (connection) and `src/config/search.ts` (UI
tuning), which match `.env.example` — including
`VITE_API_BASE_URL`, which falls back to `http://localhost:8000` so the dev
server reaches the backend on :8000 without a proxy. Copy the file anyway: it is
where you point the UI at another host or change the UI tuning values.

> **UNC paths:** npm scripts fail when the checkout is reached through
> `\\wsl.localhost\...`. Run this from inside WSL, or use the Docker path above —
> the container builds with a Linux toolchain and sidesteps the problem.

## Configuration

Vite replaces `import.meta.env.VITE_*` with string literals during `vite build`,
so changing any `VITE_*` value requires a **rebuild**, not a restart. Compose
passes them as build args, and `frontend/.env` is excluded from the build context
by `.dockerignore` — the local `.env` is for the dev server only.

| Variable | Dev default | Docker default | Meaning |
|---|---|---|---|
| `VITE_API_BASE_URL` | `http://localhost:8000` | `/api` | Backend base URL. In Docker the UI calls its own origin and nginx proxies. |
| `VITE_API_TIMEOUT_MS` | `15000` | `15000` | Request timeout. Keep above the backend's `LLM_TIMEOUT_SECONDS` (15 s). |
| `VITE_DEFAULT_THRESHOLD` | `0.60` | `0.60` | Minimum similarity sent when none is chosen. Must match `THRESHOLD_DEFAULT`. |
| `VITE_RESULTS_PER_PAGE` | `10` | `10` | Result cards per page. |
| `VITE_SEARCH_DEBOUNCE_MS` | `350` | `350` | Delay after typing before a request fires. |
| `VITE_RELEVANCE_LOW` | `0.4` | `0.4` | Gentle preset. Must stay inside the backend's `THRESHOLD_MIN..MAX`. |
| `VITE_RELEVANCE_MEDIUM` | `0.5` | `0.5` | Default preset. |
| `VITE_RELEVANCE_HIGH` | `0.6` | `0.6` | Strict preset. |

Runtime only, read by nginx at container start:

| Variable | Default | Meaning |
|---|---|---|
| `API_UPSTREAM` | `http://aisen-api:8000` | Where `/api/*` is proxied. Point it at `http://host.docker.internal:8000` to use a backend outside this Compose project, with no rebuild. |

`import.meta.env` is read in exactly two places: `src/app/config.ts` for the
connection settings and `src/config/search.ts` for the UI tuning values. Both
apply the fallbacks above, and the search config clamps the presets to the
backend's `0.1..0.9` range.

## How the container is built

`Dockerfile` is a two-stage build: `node:22-alpine` runs `npm ci && npm run
build` (`tsc -b && vite build`), then `nginxinc/nginx-unprivileged:1.27-alpine`
serves `dist/` on port 8080 as uid 101 — no root, no privileged port.

`nginx.conf.template` is rendered at start by the image's envsubst step and
provides:

- `/api/*` → `API_UPSTREAM`, stripping the `/api` prefix.
- SPA fallback (`try_files $uri $uri/ /index.html`), so `/search` and future
  routes survive a refresh instead of returning 404.
- Hashed assets cached for a year, `index.html` never cached.
- `GET /healthz` for the compose healthcheck.

The upstream is held in a variable so nginx resolves it per request. A literal
`proxy_pass` would make nginx refuse to boot when the backend is missing.

## Scripts

| Command | Does |
|---|---|
| `npm run dev` | Vite dev server on :5173 with HMR |
| `npm run build` | `tsc -b && vite build` → `dist/` |
| `npm run lint` | ESLint |
| `npm run preview` | Serve the built bundle locally |

## Structure

```
src/app/                        network layer only: fetch client, request state, typed
                                errors, connection config (see its README)
src/animations/                 GSAP (useGSAP) hooks: page entrance, dropdown, result stagger
src/assets/                     static assets bundled by Vite (currently empty)
src/components/feedback/        ApiStatusBanner, EmptyState, ErrorBoundary, ErrorNotice, LoadingState
src/components/search/          SearchBar, OptionsMenu, AiSummary, results, pagination
src/config/search.ts            static search-UI values (threshold presets, page size, debounce)
src/hooks/                      useSearchDocuments, useRequestState, useApiStatus, useDebouncedValue
src/layouts/                    AppLayout (routes + API banner), SearchLayout (page chrome)
src/pages/SearchPage.tsx        the screen: URL query, state and section composition
src/services/searchService.ts   the single HTTP entry point for the search feature
src/styles/                     one CSS file per component; design tokens in base.css
src/types/search.ts             wire-format types for the search feature
src/utils/                      logging, date range, match percentage, citation scrolling
src/index.css                   manifest: Tailwind plus imports of styles/
```

Every module is imported through the `@` alias (`@/components/...`), configured
in both `vite.config.ts` and `tsconfig.app.json`; no file uses `./` or `../`
imports. `src/app/` holds only the backend connection layer.

## Notes

- The UI sends `max_threshold`, the deprecated alias the backend still accepts.
  It is a **minimum similarity**: higher is stricter, and an empty result is a
  valid answer, not an error to work around.
- The relevance presets are clamped to the backend's advertised range
  (`THRESHOLD_MIN`/`MAX`, default `0.1..0.9`) so the UI cannot send a request the
  API will reject.
