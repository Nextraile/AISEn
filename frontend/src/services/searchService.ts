import { apiClient } from "@/app";
import { searchConfig } from "@/config/search";
import type {
  SearchDocumentsParams,
  SearchRequestBody,
  SearchResponse,
} from "@/types/search";

const SEARCH_PATH = "/search";
const DEFAULT_MAX_THRESHOLD = searchConfig.defaultThreshold;

/** Single HTTP entry point for the search feature. */
export function searchDocuments(
  params: SearchDocumentsParams
): Promise<SearchResponse> {
  const { signal, threshold, query } = params;

  const body: SearchRequestBody = {
    query,
    max_threshold: threshold ?? DEFAULT_MAX_THRESHOLD,
  };

  return apiClient.post<SearchResponse>(SEARCH_PATH, body, { signal });
}
