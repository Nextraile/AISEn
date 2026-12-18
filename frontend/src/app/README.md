# Network Layer (`src/app`)

The network layer for AISEn: everything that talks to the backend. **Owned by
the network developer** — UI developers consume `apiClient` and the request-state
hooks and never touch `fetch`, URLs, headers, or error handling.

The API contract is documented in [`backend/docs/API.md`](../../../backend/docs/API.md);
the frontend's wire-format types live in `src/types/`.

## Structure

```
src/app/
├── types.ts         # Base types (RequestOptions, interceptors, config)
├── body.ts          # Body serialization (JSON vs FormData)
├── errors.ts        # ApiError + messages safe to show users
├── state.ts         # Discriminated union state + reducer
├── interceptors.ts  # Built-in interceptors (headers, envelope, logger)
├── client.ts        # Base API client (fetch, timeout, abort, error normalization)
├── config.ts        # Connection settings (VITE_API_BASE_URL, VITE_API_TIMEOUT_MS)
├── index.ts         # ← the public imports live here (`@/app`)
└── README.md
```

Connection settings stay here; UI tuning values (threshold presets, page size,
search debounce) are in `src/config/search.ts`. The request-state hook lives in
`src/hooks/useRequestState.ts`, and the feature hook that uses it is
`src/hooks/useSearchDocuments.ts`.

## How a UI developer uses a hook

```tsx
const { state, refetch, reset } = useSearchDocuments(query);

switch (state.status) {
  case "idle":    return null;
  case "loading": return <Spinner />;
  case "error":   return <p>{state.error.message}</p>; // already clear and safe
  case "success": return <List items={state.data} />;
}
```

- `state.error.message` is **always** safe to show the user.
- `state.error.detail` / `.status` / `.code` are for debugging only.
- `refetch()` backs a "try again" button; `reset()` returns to `idle`.

## How a network developer adds an endpoint

```ts
// 1. Define the contract in src/types/<feature>.ts
export interface ProfileResponse { name: string; }

// 2. Add a consumer in src/services/<feature>Service.ts
import { apiClient } from "@/app";

export const getProfile = () => apiClient.get<ProfileResponse>("/api/v1/profile");
```

`apiClient` already handles: the base URL (`VITE_API_BASE_URL`), JSON headers, a
15-second timeout, query parameters, envelope unwrapping
(`{ data, message, code }`), and normalizing every failure into an `ApiError`
with a clear message.

## Error kinds (`ApiErrorKind`)

| kind | meaning |
|---|---|
| `network` | Could not connect (offline/DNS/CORS) |
| `timeout` | Server did not respond within 15 seconds |
| `abort` | Cancelled (not a failure; hooks ignore it) |
| `unauthorized` / `forbidden` | 401 / 403 |
| `notFound` | 404 |
| `validation` | 400 / 422 (uses the server message when present) |
| `server` | 5xx |
| `client` | Any other 4xx |
| `parse` | Response was not valid JSON |
| `unknown` | Anything else |

## Interceptors

Order: request → `jsonHeaders` → custom; response → `unwrapEnvelope` → custom.

```ts
const log = createLoggingInterceptor();
const api = createApiClient({
  requestInterceptors: [log.request],
  responseInterceptors: [log.response],
  enableEnvelopeUnwrap: true, // turn off if the backend does not use an envelope
});
```
