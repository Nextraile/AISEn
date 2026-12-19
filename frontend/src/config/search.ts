/**
 * Static search-UI configuration.
 *
 * Values come from `import.meta.env` (`VITE_` prefix), inlined by Vite at
 * build time, so changing one needs a rebuild. Connection settings (API base
 * URL, timeout) stay in `src/app/config.ts`.
 *
 * The backend has its own threshold bounds (`THRESHOLD_MIN`/`THRESHOLD_MAX`,
 * default 0.1-0.9). The presets below are clamped to the same range so the UI
 * never sends a value that is certain to be rejected with 422.
 */

const FALLBACK = {
  defaultThreshold: 0.60,
  resultsPerPage: 10,
  resultsFetchSize: 100,
  searchDebounceMs: 350,
  relevanceLow: 0.4,
  relevanceMedium: 0.5,
  relevanceHigh: 0.6,
} as const;

const THRESHOLD_FLOOR = 0.1;
const THRESHOLD_CEILING = 0.9;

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

function toThreshold(raw: string | undefined, fallback: number, name: string): number {
  const value = toNumber(raw, fallback);

  if (value < THRESHOLD_FLOOR || value > THRESHOLD_CEILING) {
    const clamped = Math.min(THRESHOLD_CEILING, Math.max(THRESHOLD_FLOOR, value));
    console.warn(
      `[config] ${name}=${value} di luar ${THRESHOLD_FLOOR}-${THRESHOLD_CEILING}; memakai ${clamped}.`
    );
    return clamped;
  }

  return value;
}

function relevancePresets() {
  const low = toThreshold(import.meta.env.VITE_RELEVANCE_LOW, FALLBACK.relevanceLow, "VITE_RELEVANCE_LOW");
  const medium = toThreshold(
    import.meta.env.VITE_RELEVANCE_MEDIUM,
    FALLBACK.relevanceMedium,
    "VITE_RELEVANCE_MEDIUM"
  );
  const high = toThreshold(import.meta.env.VITE_RELEVANCE_HIGH, FALLBACK.relevanceHigh, "VITE_RELEVANCE_HIGH");

  if (low > medium || medium > high) {
    console.warn(
      `[config] Preset relevansi harus naik (low <= medium <= high); ` +
        `ditemukan ${low}/${medium}/${high}, memakai nilai bawaan.`
    );
    return {
      low: FALLBACK.relevanceLow,
      medium: FALLBACK.relevanceMedium,
      high: FALLBACK.relevanceHigh,
    };
  }

  return { low, medium, high };
}

export const searchConfig = {
  defaultThreshold: toThreshold(
    import.meta.env.VITE_DEFAULT_THRESHOLD,
    FALLBACK.defaultThreshold,
    "VITE_DEFAULT_THRESHOLD"
  ),
  resultsPerPage: toInteger(import.meta.env.VITE_RESULTS_PER_PAGE, FALLBACK.resultsPerPage, 1),
  /**
   * Rows one request asks for (`page[size]`). The backend caps this at
   * `SEARCH_N_RESULTS` (100 by default) and caps the filtered result set at
   * the same number, so one request brings every match and the UI paginates
   * locally.
   */
  resultsFetchSize: FALLBACK.resultsFetchSize,
  searchDebounceMs: toInteger(
    import.meta.env.VITE_SEARCH_DEBOUNCE_MS,
    FALLBACK.searchDebounceMs,
    0
  ),
  relevancePresets: relevancePresets(),
} as const;

/** The three relevance buttons, in display order. */
export const RELEVANCE_OPTIONS = [
  { key: "low", label: "Lemah", value: searchConfig.relevancePresets.low },
  { key: "medium", label: "Sedang", value: searchConfig.relevancePresets.medium },
  { key: "high", label: "Tinggi", value: searchConfig.relevancePresets.high },
] as const;

/** How many top results the AI overview is allowed to claim it cites. */
export const SUMMARY_SOURCE_LIMIT = 5;
