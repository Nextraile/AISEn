/**
 * Connection settings for the backend.
 *
 * These two values describe how the frontend reaches the API (base URL and
 * request timeout). UI tuning values (threshold presets, page size, debounce)
 * live in `src/config/search.ts`.
 *
 * Everything is read from `import.meta.env` (`VITE_` prefix) and inlined by
 * Vite at build time: changing a value needs a rebuild. The fallbacks below are
 * the values that applied before configuration moved here.
 */

const FALLBACK = {
  // Dev-server default: the backend runs on :8000, and vite.config.ts has no
  // proxy, so an empty value would send requests to the dev server's own origin
  // (5173) and every search would 404. Docker does not rely on this: the image
  // passes VITE_API_BASE_URL=/api as a build arg so the UI calls its own origin.
  apiBaseUrl: "http://localhost:8000",
  apiTimeoutMs: 15_000,
} as const;

function toNumber(raw: string | undefined, fallback: number): number {
  if (raw === undefined || raw.trim() === "") {
    return fallback;
  }
  const value = Number(raw);
  return Number.isFinite(value) ? value : fallback;
}

function toInteger(raw: string | undefined, fallback: number, minimum: number): number {
  return Math.max(minimum, Math.round(toNumber(raw, fallback)));
}

export const config = {
  apiBaseUrl: (import.meta.env.VITE_API_BASE_URL ?? FALLBACK.apiBaseUrl).trim(),
  apiTimeoutMs: toInteger(import.meta.env.VITE_API_TIMEOUT_MS, FALLBACK.apiTimeoutMs, 1),
} as const;
