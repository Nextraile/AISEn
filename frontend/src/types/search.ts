/**
 * Data contract for the search feature.
 *
 * Source: the backend's documented `POST /search` response (FastAPI +
 * ChromaDB). Field names follow the wire format (snake_case) unchanged.
 */

export interface SearchResult {
  /** Position of the document in the search result (1-based). */
  peringkat: number;
  /** Relevance score against the query. */
  skor: number;
  judul: string;
  penulis: string;
  deskripsi: string;
  /** Link to the source document. */
  url: string;
  /** Publication date (the backend owns the format). */
  date: string;
}

/** `POST /search` request body. */
export interface SearchRequestBody {
  query: string;
  max_threshold: number;
}

export type SearchStatus = "full" | "list_only" | "no_results";

/** `POST /search` 200 response. */
export interface SearchResponse {
  query: string;
  max_threshold: number;
  count: number;
  results: SearchResult[];
  status: SearchStatus;
  ringkasan: string | null;
  ringkasan_error: string | null;
  arahan: string[];
}

export interface SearchDocumentsParams {
  query: string;
  threshold?: number;
  signal?: AbortSignal;
}
