/**
 * Data contract for the search feature.
 *
 * Source: the backend's `GET /api/v1/journals` JSON:API 1.1 document
 * (`backend/service/schemas.py`). Field names follow the wire format
 * unchanged.
 */

export interface JsonApiVersion {
  version: string;
}

/** The `attributes` object of a `journals` resource. */
export interface JournalAttributes {
  title: string;
  authors: string;
  abstract: string;
  url: string;
  date: string;
}

/** The `meta` object of a `journals` resource. */
export interface JournalResourceMeta {
  /** Dense rank in the whole filtered set, continuing across pages. */
  rank: number;
  /** Similarity score; higher means closer. */
  score: number;
}

export interface JournalResourceLinks {
  self: string;
}

/** One `journals` resource in the `data` array. */
export interface JournalResource {
  type: "journals";
  id: string;
  attributes: JournalAttributes;
  meta: JournalResourceMeta;
  links: JournalResourceLinks;
}

/** The top-level `links` object of the collection document. */
export interface CollectionLinks {
  self: string;
  first: string;
  last: string;
  prev: string | null;
  next: string | null;
}

/** The `page` object inside `meta`. */
export interface PageMeta {
  size: number;
  number: number;
  total: number;
}

export type SearchStatus = "full" | "list_only" | "no_results";

/** The top-level `meta` object of the journals collection. */
export interface JournalsMeta {
  query: string;
  threshold: number;
  status: SearchStatus;
  summary: string | null;
  summary_error: string | null;
  best_score: number | null;
  guidance: string[];
  page: PageMeta;
}

/** `GET /api/v1/journals` 200 response. */
export interface SearchResponse {
  jsonapi: JsonApiVersion;
  links: CollectionLinks;
  meta: JournalsMeta;
  data: JournalResource[];
}

export interface SearchDocumentsParams {
  query: string;
  threshold?: number;
  signal?: AbortSignal;
}
