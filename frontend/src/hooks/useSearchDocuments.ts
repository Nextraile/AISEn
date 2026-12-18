import { useRequestState } from "@/hooks/useRequestState";
import type { UseRequestStateResult } from "@/hooks/useRequestState";
import { searchDocuments } from "@/services/searchService";
import type { SearchResponse } from "@/types/search";

/**
 * Runs a search for `query` at `threshold`.
 * An empty (trimmed) query is disabled, so the hook stays idle instead of
 * calling the API with nothing.
 */
export function useSearchDocuments(
  query: string,
  threshold?: number
): UseRequestStateResult<SearchResponse> {
  const trimmedQuery = query.trim();

  return useRequestState<SearchResponse>(
    (signal) => searchDocuments({ query: trimmedQuery, threshold, signal }),
    { enabled: trimmedQuery.length > 0, key: [trimmedQuery, threshold] }
  );
}
