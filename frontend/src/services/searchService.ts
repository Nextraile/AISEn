import { apiClient } from "@/app";
import { searchConfig } from "@/config/search";
import type { SearchDocumentsParams, SearchResponse } from "@/types/search";

const SEARCH_PATH = "/api/v1/journals";

/**
 * Single HTTP entry point for the search feature: `GET /api/v1/journals`.
 *
 * One request asks for a full page (`SEARCH_N_RESULTS` rows, 100 by default),
 * which is also the backend's cap on the filtered result set. The UI slices
 * that page locally, so paging through results neither re-runs the query nor
 * the LLM summary.
 */
export function searchDocuments({
  query,
  threshold,
  signal,
}: SearchDocumentsParams): Promise<SearchResponse> {
  return apiClient.get<SearchResponse>(SEARCH_PATH, {
    params: {
      "filter[q]": query,
      "filter[threshold]": threshold ?? searchConfig.defaultThreshold,
      "page[size]": searchConfig.resultsFetchSize,
      "page[number]": 1,
    },
    headers: { Accept: "application/vnd.api+json" },
    signal,
  });
}
